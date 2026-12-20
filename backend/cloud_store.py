"""Cloud persistence stores for job state (DynamoDB) and artifacts (S3)."""

import hashlib
import json
import time
from pathlib import Path

from botocore.exceptions import ClientError

from backend.cues import resolve_cue_files

MAX_BYTES = 150 * 1024 * 1024
DEFAULT_RETENTION_DAYS = 7
CHECKPOINT_FILES = ("aws-config.json", "transcribe.json", "transcript.json", "pack.json")


class UploadConflict(Exception):
    """An upload idempotency key was reused for different media bytes."""


class PilotUploadLimit(Exception):
    """Configured upload ceiling has been reached."""


class InvalidUpload(Exception):
    """Staged upload object is missing or violates size/type constraints."""


def _join_key(prefix: str, *parts: str) -> str:
    clean = [part.strip("/") for part in (prefix, *parts) if part and part.strip("/")]
    return "/".join(clean)


class DynamoJobStore:
    """Job metadata and atomic idempotency store backed by Amazon DynamoDB."""

    def __init__(self, client, table_name: str, *, max_uploads: int | None = None,
                 retention_days: int = DEFAULT_RETENTION_DAYS):
        self.client = client
        self.table_name = table_name
        self.max_uploads = max_uploads
        self.retention_days = retention_days

    @staticmethod
    def _job_pk(job_id: str) -> str:
        return f"JOB#{job_id}"

    @staticmethod
    def _idemp_pk(upload_key: str, owner: str) -> str:
        scoped = f"{owner}:{upload_key}" if owner else upload_key
        return f"IDEMP#{scoped}"

    def _find_idempotency(self, upload_key: str, owner: str) -> dict | None:
        resp = self.client.get_item(
            TableName=self.table_name,
            Key={"pk": {"S": self._idemp_pk(upload_key, owner)}},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        if not item:
            return None
        return {"digest": item["digest"]["S"], "job_id": item["job_id"]["S"]}

    def create(self, job_id: str, mode: str, *, owner: str = "", upload_key: str | None = None,
               digest: str | None = None) -> tuple[str, bool]:
        """Persist a queued job atomically with optional idempotency & upload cap checks.

        Returns (effective_job_id, created_new).
        """
        if upload_key is not None and digest is not None:
            existing = self._find_idempotency(upload_key, owner)
            if existing is not None:
                if existing["digest"] != digest:
                    raise UploadConflict()
                return existing["job_id"], False

        now = int(time.time())
        expires = now + self.retention_days * 86400
        job_item = {
            "pk": {"S": self._job_pk(job_id)},
            "id": {"S": job_id},
            "mode": {"S": mode},
            "status": {"S": "queued"},
            "owner": {"S": owner},
            "created_at": {"N": str(now)},
            "updated_at": {"N": str(now)},
            "expires_at": {"N": str(expires)},
        }
        actions: list[dict] = [{
            "Put": {
                "TableName": self.table_name,
                "Item": job_item,
                "ConditionExpression": "attribute_not_exists(pk)",
            }
        }]
        idemp_index = None
        if upload_key is not None and digest is not None:
            idemp_index = len(actions)
            actions.append({
                "Put": {
                    "TableName": self.table_name,
                    "Item": {
                        "pk": {"S": self._idemp_pk(upload_key, owner)},
                        "digest": {"S": digest},
                        "job_id": {"S": job_id},
                        "expires_at": {"N": str(expires)},
                    },
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            })
        counter_index = None
        if mode == "upload" and self.max_uploads is not None:
            counter_index = len(actions)
            actions.append({
                "Update": {
                    "TableName": self.table_name,
                    "Key": {"pk": {"S": "META#UPLOAD_COUNT"}},
                    "UpdateExpression": "SET total = if_not_exists(total, :zero) + :one",
                    "ConditionExpression": "attribute_not_exists(total) OR total < :limit",
                    "ExpressionAttributeValues": {
                        ":zero": {"N": "0"},
                        ":one": {"N": "1"},
                        ":limit": {"N": str(self.max_uploads)},
                    },
                }
            })

        try:
            self.client.transact_write_items(TransactItems=actions)
            return job_id, True
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            reasons = error.response.get("CancellationReasons", [])
            if idemp_index is not None and idemp_index < len(reasons):
                if reasons[idemp_index].get("Code") == "ConditionalCheckFailed":
                    existing = self._find_idempotency(upload_key, owner)
                    if existing is not None:
                        if existing["digest"] != digest:
                            raise UploadConflict() from error
                        return existing["job_id"], False
            if counter_index is not None and counter_index < len(reasons):
                if reasons[counter_index].get("Code") == "ConditionalCheckFailed":
                    raise PilotUploadLimit() from error
            if upload_key is not None and digest is not None:
                existing = self._find_idempotency(upload_key, owner)
                if existing is not None:
                    if existing["digest"] != digest:
                        raise UploadConflict() from error
                    return existing["job_id"], False
            raise

    def get(self, job_id: str, *, owner: str = "") -> dict | None:
        resp = self.client.get_item(
            TableName=self.table_name,
            Key={"pk": {"S": self._job_pk(job_id)}},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        if not item or item.get("owner", {}).get("S", "") != owner:
            return None
        return {
            "id": item["id"]["S"],
            "mode": item["mode"]["S"],
            "status": item["status"]["S"],
            "error": item["error"]["S"] if "error" in item else None,
        }

    def set_state(self, job_id: str, status: str, error: str | None = None) -> None:
        now = int(time.time())
        if error is None:
            self.client.update_item(
                TableName=self.table_name,
                Key={"pk": {"S": self._job_pk(job_id)}},
                UpdateExpression="SET #s = :status, updated_at = :now REMOVE #e",
                ExpressionAttributeNames={"#s": "status", "#e": "error"},
                ExpressionAttributeValues={":status": {"S": status}, ":now": {"N": str(now)}},
            )
        else:
            self.client.update_item(
                TableName=self.table_name,
                Key={"pk": {"S": self._job_pk(job_id)}},
                UpdateExpression="SET #s = :status, #e = :err, updated_at = :now",
                ExpressionAttributeNames={"#s": "status", "#e": "error"},
                ExpressionAttributeValues={
                    ":status": {"S": status},
                    ":err": {"S": error},
                    ":now": {"N": str(now)},
                },
            )


class S3ArtifactStore:
    """Private S3 storage for video uploads, job checkpoints, recipes, and cue images."""

    def __init__(self, client, bucket: str, prefix: str):
        self.client = client
        self.bucket = bucket
        self.prefix = (prefix or "").strip("/")

    def key(self, *parts: str) -> str:
        return _join_key(self.prefix, *parts)

    def create_presigned_upload(self, upload_id: str, size: int, content_type: str = "video/mp4",
                                expires_in: int = 300) -> str:
        if content_type != "video/mp4" or not 0 < size <= MAX_BYTES:
            raise InvalidUpload("invalid_upload_parameters")
        return self.client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": self.bucket,
                "Key": self.key("uploads", upload_id, "source.mp4"),
                "ContentType": content_type,
                "ContentLength": size,
            },
            ExpiresIn=expires_in,
            HttpMethod="PUT",
        )

    def verify_staged_upload(self, upload_id: str) -> tuple[str, int, str]:
        """Validate staged S3 upload size/content-type and return (key, size, digest_token)."""
        staging_key = self.key("uploads", upload_id, "source.mp4")
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=staging_key)
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code in {"404", "NoSuchKey", "NotFound"}:
                raise InvalidUpload("incomplete_upload") from error
            raise
        size = int(head.get("ContentLength", 0))
        ctype = (head.get("ContentType") or "").split(";")[0].strip().lower()
        if not 0 < size <= MAX_BYTES:
            raise InvalidUpload("upload_size_limit")
        if ctype and ctype != "video/mp4":
            raise InvalidUpload("expected_mp4")
        etag = (head.get("ETag") or "").strip('"')
        fingerprint = hashlib.sha256(f"{upload_id}:{size}:{etag}".encode()).hexdigest()
        return staging_key, size, fingerprint

    def promote_upload(self, staging_key: str, job_id: str) -> str:
        """Copy verified upload to the immutable job directory."""
        dest_key = self.key(job_id, "source.mp4")
        self.client.copy_object(
            Bucket=self.bucket,
            Key=dest_key,
            CopySource={"Bucket": self.bucket, "Key": staging_key},
            ContentType="video/mp4",
            MetadataDirective="REPLACE",
        )
        return dest_key

    def put_bytes(self, key: str, payload: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=payload, ContentType=content_type)

    def read_json(self, key: str) -> dict | None:
        try:
            body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
        with body:
            return json.load(body)

    def download_file(self, key: str, destination: Path) -> bool:
        try:
            body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise
        destination.parent.mkdir(parents=True, exist_ok=True)
        with body, destination.open("wb") as target:
            while chunk := body.read(65536):
                target.write(chunk)
        return True

    def hydrate_checkpoints(self, job_id: str, folder: Path) -> None:
        """Restore any saved stage artifacts from S3 so retries reuse completed calls."""
        job_prefix = self.key(job_id) + "/"
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=job_prefix):
            for obj in page.get("Contents", []):
                rel = obj["Key"][len(job_prefix):]
                if rel in CHECKPOINT_FILES or rel.endswith("-response.json"):
                    self.download_file(obj["Key"], folder / rel)

    def publish_artifacts(self, job_id: str, folder: Path, mode: str) -> None:
        """Upload worker outputs, cue JPEGs, and cue manifest to S3."""
        artifact_root = folder / "fixture" if mode == "fixture" else folder
        if mode == "fixture":
            media_path = artifact_root / "fixture.mp4"
            if media_path.is_file():
                self.client.put_object(
                    Bucket=self.bucket,
                    Key=self.key(job_id, "fixture", "fixture.mp4"),
                    Body=media_path.read_bytes(),
                    ContentType="video/mp4",
                )
        for path in sorted(artifact_root.iterdir()):
            if path.is_file() and path.suffix == ".json":
                self.put_bytes(self.key(job_id, path.name), path.read_bytes(), "application/json")

        reviewed = artifact_root / "relook.json"
        snapshot_path = reviewed if reviewed.exists() else artifact_root / "upstream.json"
        if snapshot_path.exists():
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            cues = resolve_cue_files(artifact_root, mode, snapshot["prediction"])
            cue_timestamps: list[int] = []
            for timestamp, cue_path in sorted(cues.items()):
                self.put_bytes(self.key(job_id, "cues", f"{timestamp}.jpg"), cue_path.read_bytes(), "image/jpeg")
                cue_timestamps.append(timestamp)
            self.put_bytes(
                self.key(job_id, "cue_manifest.json"),
                json.dumps({"cue_timestamps": cue_timestamps}).encode(),
                "application/json",
            )

    def presigned_get(self, key: str, *, content_type: str, expires_in: int = 900,
                      cache_control: str | None = None) -> str:
        params: dict[str, object] = {
            "Bucket": self.bucket,
            "Key": key,
            "ResponseContentType": content_type,
        }
        if cache_control:
            params["ResponseCacheControl"] = cache_control
        return self.client.generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=expires_in,
            HttpMethod="GET",
        )

    def build_recipe_response(self, job_id: str, mode: str, *, expires_in: int = 900) -> dict | None:
        snapshot = self.read_json(self.key(job_id, "relook.json"))
        if snapshot is None:
            snapshot = self.read_json(self.key(job_id, "upstream.json"))
        if snapshot is None:
            return None
        manifest = self.read_json(self.key(job_id, "cue_manifest.json")) or {}
        available_cues = set(manifest.get("cue_timestamps", []))
        recipe = snapshot["prediction"]
        for step in recipe["steps"]:
            timestamp = step["cue_ms"]
            if timestamp in available_cues:
                step["cue_image_url"] = self.presigned_get(
                    self.key(job_id, "cues", f"{timestamp}.jpg"),
                    content_type="image/jpeg",
                    cache_control="no-store",
                    expires_in=expires_in,
                )
            else:
                step["cue_image_url"] = None
        media_key = (
            self.key(job_id, "fixture", "fixture.mp4")
            if mode == "fixture"
            else self.key(job_id, "source.mp4")
        )
        return {
            "mode": mode,
            "media_url": self.presigned_get(media_key, content_type="video/mp4", expires_in=expires_in),
            "recipe": recipe,
            "alignment": snapshot["alignment"],
        }

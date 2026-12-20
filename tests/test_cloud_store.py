import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from backend.cloud_store import (
    MAX_BYTES,
    DynamoJobStore,
    InvalidUpload,
    PilotUploadLimit,
    S3ArtifactStore,
    UploadConflict,
)
from evaluation.run_alignment_fixture import run as run_fixture


def _client_error(code: str, **extra) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}, **extra}, "TestOp")


class CloudStoreTests(unittest.TestCase):
    def test_dynamo_job_store_create_idempotency_conflict_and_owner_isolation(self):
        items = {}
        ddb = Mock()

        def get_item(TableName, Key, ConsistentRead=True):
            item = items.get(Key["pk"]["S"])
            return {"Item": item} if item else {}

        def transact_write_items(TransactItems):
            reasons = []
            failed = False
            pending_puts = []
            pending_updates = []
            for entry in TransactItems:
                if "Put" in entry:
                    put = entry["Put"]
                    pk = put["Item"]["pk"]["S"]
                    if put.get("ConditionExpression") == "attribute_not_exists(pk)" and pk in items:
                        reasons.append({"Code": "ConditionalCheckFailed"})
                        failed = True
                    else:
                        reasons.append({"Code": "None"})
                        pending_puts.append((pk, put["Item"]))
                elif "Update" in entry:
                    upd = entry["Update"]
                    pk = upd["Key"]["pk"]["S"]
                    limit = int(upd["ExpressionAttributeValues"][":limit"]["N"])
                    current = int(items.get(pk, {}).get("total", {"N": "0"})["N"])
                    if current >= limit:
                        reasons.append({"Code": "ConditionalCheckFailed"})
                        failed = True
                    else:
                        reasons.append({"Code": "None"})
                        pending_updates.append((pk, {"pk": {"S": pk}, "total": {"N": str(current + 1)}}))
            if failed:
                raise _client_error("TransactionCanceledException", CancellationReasons=reasons)
            for pk, item in pending_puts:
                items[pk] = item
            for pk, item in pending_updates:
                items[pk] = item

        def update_item(TableName, Key, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues):
            item = items[Key["pk"]["S"]]
            item["status"] = ExpressionAttributeValues[":status"]
            if ":err" in ExpressionAttributeValues:
                item["error"] = ExpressionAttributeValues[":err"]
            else:
                item.pop("error", None)

        ddb.get_item.side_effect = get_item
        ddb.transact_write_items.side_effect = transact_write_items
        ddb.update_item.side_effect = update_item

        store = DynamoJobStore(ddb, "andaaz-jobs", max_uploads=1)
        first, created = store.create("a" * 32, "upload", owner="user-1", upload_key="k1", digest="d1")
        self.assertEqual((first, created), ("a" * 32, True))

        replay, created_replay = store.create("b" * 32, "upload", owner="user-1", upload_key="k1", digest="d1")
        self.assertEqual((replay, created_replay), ("a" * 32, False))

        with self.assertRaises(UploadConflict):
            store.create("b" * 32, "upload", owner="user-1", upload_key="k1", digest="other-digest")

        with self.assertRaises(PilotUploadLimit):
            store.create("c" * 32, "upload", owner="user-2", upload_key="k1", digest="d1")

        self.assertIsNotNone(store.get("a" * 32, owner="user-1"))
        self.assertIsNone(store.get("a" * 32, owner="user-2"))

        store.set_state("a" * 32, "failed", "invalid_media")
        self.assertEqual(store.get("a" * 32, owner="user-1")["error"], "invalid_media")
        store.set_state("a" * 32, "ready")
        self.assertIsNone(store.get("a" * 32, owner="user-1")["error"])

    def test_s3_presigned_urls_validation_and_publish_recipe(self):
        s3_real = boto3.client(
            "s3",
            region_name="ap-south-1",
            endpoint_url="https://s3.ap-south-1.amazonaws.com",
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
            aws_access_key_id="offline",
            aws_secret_access_key="offline",
        )
        objects: dict[str, tuple[bytes, str]] = {}
        s3 = Mock()
        s3.generate_presigned_url.side_effect = s3_real.generate_presigned_url

        def put_object(Bucket, Key, Body, ContentType="application/octet-stream"):
            data = Body.read() if hasattr(Body, "read") else Body
            objects[Key] = (data, ContentType)

        def get_object(Bucket, Key):
            if Key not in objects:
                raise _client_error("NoSuchKey")
            return {"Body": io.BytesIO(objects[Key][0])}

        def head_object(Bucket, Key):
            if Key not in objects:
                raise _client_error("NoSuchKey")
            data, ctype = objects[Key]
            return {"ContentLength": len(data), "ContentType": ctype, "ETag": '"abc123"'}

        def copy_object(Bucket, Key, CopySource, ContentType, MetadataDirective):
            objects[Key] = (objects[CopySource["Key"]][0], ContentType)

        s3.put_object.side_effect = put_object
        s3.get_object.side_effect = get_object
        s3.head_object.side_effect = head_object
        s3.copy_object.side_effect = copy_object

        store = S3ArtifactStore(s3, "andaaz-private", "jobs")
        with self.assertRaises(InvalidUpload):
            store.create_presigned_upload("a" * 32, MAX_BYTES + 1)
        with self.assertRaises(InvalidUpload):
            store.create_presigned_upload("a" * 32, 100, "video/webm")

        put_url = store.create_presigned_upload("1" * 32, 1024, "video/mp4")
        self.assertTrue(put_url.startswith("https://andaaz-private.s3.ap-south-1.amazonaws.com/jobs/uploads/"))
        self.assertIn("content-length%3Bcontent-type%3Bhost", put_url)

        with self.assertRaises(InvalidUpload):
            store.verify_staged_upload("1" * 32)

        objects["jobs/uploads/" + "1" * 32 + "/source.mp4"] = (b"mp4bytes", "video/mp4")
        staging_key, size, fingerprint = store.verify_staged_upload("1" * 32)
        self.assertEqual((size, len(fingerprint)), (8, 64))
        dest_key = store.promote_upload(staging_key, "2" * 32)
        self.assertEqual(dest_key, "jobs/" + "2" * 32 + "/source.mp4")

        with tempfile.TemporaryDirectory() as directory:
            job_dir = Path(directory) / "fixture-job"
            job_dir.mkdir()
            fixture_dir = job_dir / "fixture"
            run_fixture(fixture_dir)
            (fixture_dir / "cue-500.jpg").write_bytes(b"\xff\xd8\xffdemo-cue")
            store.publish_artifacts("3" * 32, job_dir, "fixture")

        recipe = store.build_recipe_response("3" * 32, "fixture")
        self.assertIsNotNone(recipe)
        self.assertIn("andaaz-private.s3.ap-south-1.amazonaws.com/jobs/" + "3" * 32 + "/fixture/fixture.mp4",
                      recipe["media_url"])
        cue_step = next(s for s in recipe["recipe"]["steps"] if s["cue_ms"] == 500)
        self.assertIn("cues/500.jpg", cue_step["cue_image_url"])
        missing_cue_step = next(s for s in recipe["recipe"]["steps"] if s["cue_ms"] is None)
        self.assertIsNone(missing_cue_step["cue_image_url"])

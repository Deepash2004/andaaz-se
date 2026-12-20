"""Stateless cloud HTTP API backed by S3, SQS, DynamoDB, and optional Cognito JWT auth."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import re
import uuid

import boto3
from botocore.config import Config
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from backend.auth import AuthError, CognitoAuth, DisabledAuth
from backend.cloud_store import (
    DEFAULT_RETENTION_DAYS,
    MAX_BYTES,
    DynamoJobStore,
    InvalidUpload,
    PilotUploadLimit,
    S3ArtifactStore,
    UploadConflict,
)
from backend.logging_config import configure_logging, log_event

LOGGER = logging.getLogger("andaaz.api")
JOB_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
IDEMPOTENCY_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,128}")


@dataclass
class CloudSettings:
    region: str
    bucket: str
    prefix: str
    queue_url: str
    table_name: str
    allowed_origins: list[str]
    auth_mode: str = "cognito"
    cognito_user_pool_id: str = ""
    cognito_client_id: str = ""
    max_uploads: int | None = None
    retention_days: int = DEFAULT_RETENTION_DAYS

    @classmethod
    def from_env(cls) -> "CloudSettings":
        origins = [
            item.strip()
            for item in os.environ.get("ANDAAZ_ALLOWED_ORIGINS", "").split(",")
            if item.strip()
        ]
        max_uploads_raw = os.environ.get("ANDAAZ_MAX_UPLOADS", "").strip()
        retention_raw = os.environ.get("ANDAAZ_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS)).strip()
        return cls(
            region=os.environ.get("ANDAAZ_AWS_REGION", os.environ.get("AWS_REGION", "ap-south-1")),
            bucket=os.environ["ANDAAZ_S3_BUCKET"],
            prefix=os.environ.get("ANDAAZ_S3_PREFIX", "jobs"),
            queue_url=os.environ["ANDAAZ_SQS_QUEUE_URL"],
            table_name=os.environ["ANDAAZ_DYNAMODB_TABLE"],
            allowed_origins=origins,
            auth_mode=os.environ.get("ANDAAZ_AUTH_MODE", "cognito").lower(),
            cognito_user_pool_id=os.environ.get("ANDAAZ_COGNITO_USER_POOL_ID", ""),
            cognito_client_id=os.environ.get("ANDAAZ_COGNITO_CLIENT_ID", ""),
            max_uploads=int(max_uploads_raw) if max_uploads_raw else None,
            retention_days=int(retention_raw),
        )


def _error(status_code: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status_code, headers={"Cache-Control": "no-store"})


def _build_runtime(settings: CloudSettings):
    s3_client = boto3.client(
        "s3",
        region_name=settings.region,
        endpoint_url=f"https://s3.{settings.region}.amazonaws.com",
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )
    ddb_client = boto3.client("dynamodb", region_name=settings.region)
    sqs_client = boto3.client("sqs", region_name=settings.region)
    if settings.auth_mode == "disabled":
        auth = DisabledAuth()
    else:
        if not settings.cognito_user_pool_id or not settings.cognito_client_id:
            raise ValueError("Cognito auth requires ANDAAZ_COGNITO_USER_POOL_ID and ANDAAZ_COGNITO_CLIENT_ID")
        auth = CognitoAuth(settings.region, settings.cognito_user_pool_id, settings.cognito_client_id)
    job_store = DynamoJobStore(
        ddb_client,
        settings.table_name,
        max_uploads=settings.max_uploads,
        retention_days=settings.retention_days,
    )
    artifact_store = S3ArtifactStore(s3_client, settings.bucket, settings.prefix)
    return job_store, artifact_store, sqs_client, auth


def create_app(
    settings: CloudSettings | None = None,
    *,
    job_store=None,
    artifact_store=None,
    sqs_client=None,
    auth=None,
    queue_url: str | None = None,
) -> Starlette:
    """Create the Starlette ASGI app with optional injected test doubles."""

    def ensure_runtime(app_instance: Starlette):
        if getattr(app_instance.state, "ready", False):
            return
        if (job_store is not None and artifact_store is not None
                and sqs_client is not None and auth is not None):
            app_instance.state.job_store = job_store
            app_instance.state.artifact_store = artifact_store
            app_instance.state.sqs_client = sqs_client
            app_instance.state.queue_url = queue_url or (settings.queue_url if settings else "https://sqs.local/queue")
            app_instance.state.auth = auth
        else:
            resolved_settings = settings or CloudSettings.from_env()
            js, art, sqs, verifier = _build_runtime(resolved_settings)
            app_instance.state.job_store = job_store or js
            app_instance.state.artifact_store = artifact_store or art
            app_instance.state.sqs_client = sqs_client or sqs
            app_instance.state.queue_url = queue_url or resolved_settings.queue_url
            app_instance.state.auth = auth or verifier
        app_instance.state.ready = True

    @asynccontextmanager
    async def lifespan(app_instance: Starlette):
        configure_logging("api")
        if settings is not None or (job_store is not None and artifact_store is not None):
            ensure_runtime(app_instance)
        elif os.environ.get("ANDAAZ_S3_BUCKET"):
            ensure_runtime(app_instance)
        yield

    def _authenticate(request: Request) -> str:
        ensure_runtime(request.app)
        return request.app.state.auth.authenticate(request.headers.get("authorization"))

    def _enqueue(request: Request, job_id: str, mode: str, owner: str) -> None:
        request.app.state.sqs_client.send_message(
            QueueUrl=request.app.state.queue_url,
            MessageBody=json.dumps({"job_id": job_id, "mode": mode, "owner": owner}),
        )

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})

    async def create_upload(request: Request) -> JSONResponse:
        try:
            owner = _authenticate(request)
        except AuthError:
            return _error(401, "sign_in_required")
        try:
            payload = await request.json()
        except Exception:
            return _error(400, "invalid_request")
        size = payload.get("size") if isinstance(payload, dict) else None
        content_type = payload.get("content_type", "video/mp4") if isinstance(payload, dict) else ""
        if content_type != "video/mp4":
            return _error(415, "expected_mp4")
        if type(size) is not int or size <= 0:
            return _error(400, "invalid_upload_parameters")
        if size > MAX_BYTES:
            return _error(413, "upload_size_limit")

        upload_id = uuid.uuid4().hex
        upload_url = request.app.state.artifact_store.create_presigned_upload(upload_id, size, content_type)
        log_event(LOGGER, "upload_presigned", upload_id=upload_id, size_bytes=size)
        return JSONResponse(
            {"upload_id": upload_id, "upload_url": upload_url, "expires_in": 300},
            headers={"Cache-Control": "no-store"},
        )

    async def create_fixture(request: Request) -> JSONResponse:
        try:
            owner = _authenticate(request)
        except AuthError:
            return _error(401, "sign_in_required")
        job_id = uuid.uuid4().hex
        request.app.state.job_store.create(job_id, "fixture", owner=owner)
        try:
            _enqueue(request, job_id, "fixture", owner)
        except Exception as error:
            request.app.state.job_store.set_state(job_id, "failed", "queue_unavailable")
            log_event(LOGGER, "enqueue_failed", job_id=job_id, error=type(error).__name__)
            return _error(503, "queue_unavailable")
        log_event(LOGGER, "job_queued", job_id=job_id, mode="fixture")
        return JSONResponse(
            {"id": job_id, "status_url": f"/api/jobs/{job_id}"},
            status_code=202,
            headers={"Cache-Control": "no-store"},
        )

    async def create_job(request: Request) -> JSONResponse:
        try:
            owner = _authenticate(request)
        except AuthError:
            return _error(401, "sign_in_required")

        key = request.headers.get("idempotency-key")
        if key is not None and not IDEMPOTENCY_PATTERN.fullmatch(key):
            return _error(400, "invalid_idempotency_key")

        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        job_id = uuid.uuid4().hex
        artifact_store_inst = request.app.state.artifact_store
        job_store_inst = request.app.state.job_store

        if content_type == "application/json":
            try:
                body = await request.json()
            except Exception:
                return _error(400, "invalid_request")
            upload_id = body.get("upload_id") if isinstance(body, dict) else None
            if not isinstance(upload_id, str) or not JOB_ID_PATTERN.fullmatch(upload_id):
                return _error(400, "invalid_upload_id")
            try:
                staging_key, _size, fingerprint = artifact_store_inst.verify_staged_upload(upload_id)
            except InvalidUpload as error:
                code = str(error)
                status = 413 if code == "upload_size_limit" else 415 if code == "expected_mp4" else 400
                return _error(status, code)

            try:
                effective_id, created_new = job_store_inst.create(
                    job_id,
                    "upload",
                    owner=owner,
                    upload_key=key,
                    digest=fingerprint if key is not None else None,
                )
            except UploadConflict:
                return _error(409, "idempotency_key_conflict")
            except PilotUploadLimit:
                return _error(429, "pilot_upload_limit")

            if not created_new:
                return JSONResponse(
                    {"id": effective_id, "status_url": f"/api/jobs/{effective_id}"},
                    status_code=202,
                    headers={"Cache-Control": "no-store"},
                )
            try:
                artifact_store_inst.promote_upload(staging_key, effective_id)
                _enqueue(request, effective_id, "upload", owner)
            except Exception as error:
                job_store_inst.set_state(effective_id, "failed", "queue_unavailable")
                log_event(LOGGER, "promote_or_enqueue_failed", job_id=effective_id, error=type(error).__name__)
                return _error(503, "queue_unavailable")

        elif content_type == "video/mp4":
            chunks = []
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_BYTES:
                    return _error(413, "upload_size_limit")
                chunks.append(chunk)
            if total == 0:
                return _error(400, "incomplete_upload")
            payload = b"".join(chunks)
            digest = hashlib.sha256(payload).hexdigest() if key is not None else None
            try:
                effective_id, created_new = job_store_inst.create(
                    job_id, "upload", owner=owner, upload_key=key, digest=digest
                )
            except UploadConflict:
                return _error(409, "idempotency_key_conflict")
            except PilotUploadLimit:
                return _error(429, "pilot_upload_limit")
            if not created_new:
                return JSONResponse(
                    {"id": effective_id, "status_url": f"/api/jobs/{effective_id}"},
                    status_code=202,
                    headers={"Cache-Control": "no-store"},
                )
            try:
                artifact_store_inst.put_bytes(artifact_store_inst.key(effective_id, "source.mp4"), payload, "video/mp4")
                _enqueue(request, effective_id, "upload", owner)
            except Exception as error:
                job_store_inst.set_state(effective_id, "failed", "queue_unavailable")
                log_event(LOGGER, "raw_upload_enqueue_failed", job_id=effective_id, error=type(error).__name__)
                return _error(503, "queue_unavailable")
        else:
            return _error(415, "expected_mp4")

        log_event(LOGGER, "job_queued", job_id=effective_id, mode="upload")
        return JSONResponse(
            {"id": effective_id, "status_url": f"/api/jobs/{effective_id}"},
            status_code=202,
            headers={"Cache-Control": "no-store"},
        )

    async def get_job(request: Request) -> JSONResponse:
        try:
            owner = _authenticate(request)
        except AuthError:
            return _error(401, "sign_in_required")
        job_id = request.path_params["job_id"]
        if not JOB_ID_PATTERN.fullmatch(job_id):
            return _error(404, "not_found")
        row = request.app.state.job_store.get(job_id, owner=owner)
        if row is None:
            return _error(404, "not_found")
        return JSONResponse(row, headers={"Cache-Control": "no-store"})

    async def get_recipe(request: Request) -> JSONResponse:
        try:
            owner = _authenticate(request)
        except AuthError:
            return _error(401, "sign_in_required")
        job_id = request.path_params["job_id"]
        if not JOB_ID_PATTERN.fullmatch(job_id):
            return _error(404, "not_found")
        row = request.app.state.job_store.get(job_id, owner=owner)
        if row is None:
            return _error(404, "not_found")
        if row["status"] != "ready":
            return _error(409, "recipe_unavailable")
        recipe_payload = request.app.state.artifact_store.build_recipe_response(job_id, row["mode"])
        if recipe_payload is None:
            return _error(404, "not_found")
        return JSONResponse(recipe_payload, headers={"Cache-Control": "no-store"})

    routes = [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/uploads", create_upload, methods=["POST"]),
        Route("/api/fixtures", create_fixture, methods=["POST"]),
        Route("/api/jobs", create_job, methods=["POST"]),
        Route("/api/jobs/{job_id}", get_job, methods=["GET"]),
        Route("/api/jobs/{job_id}/recipe", get_recipe, methods=["GET"]),
    ]

    app_instance = Starlette(routes=routes, lifespan=lifespan)
    origins = settings.allowed_origins if settings is not None else [
        item.strip() for item in os.environ.get("ANDAAZ_ALLOWED_ORIGINS", "").split(",") if item.strip()
    ]
    if origins:
        app_instance.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
        )
    return app_instance


app = create_app()

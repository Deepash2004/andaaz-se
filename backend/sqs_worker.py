"""SQS worker service running FFmpeg, Amazon Transcribe, Bedrock, and S3 artifact sync."""

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time

import boto3
from botocore.config import Config
from strands.models import BedrockModel

from backend.aws_adapter import AWSAdapter, ProcessingError
from backend.cloud_store import DynamoJobStore, S3ArtifactStore
from backend.logging_config import configure_logging, log_event
from evaluation.annotations import source_metadata
from evaluation.protocol import read
from evaluation.run_alignment_fixture import run as run_fixture

LOGGER = logging.getLogger("andaaz.worker")
JOB_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
MAX_DURATION_MS = 300_000
PERMANENT_ERRORS = {
    "duration_limit",
    "invalid_media",
    "no_speech_detected",
    "no_cooking_evidence",
    "invalid_extraction",
    "invalid_visual_reference",
    "transcription_failed",
    "transcription_input_mismatch",
    "aws_config_changed",
    "fixture_failed",
}


@dataclass
class WorkerSettings:
    region: str
    bucket: str
    prefix: str
    queue_url: str
    table_name: str
    model: str
    max_calls: int = 2
    evaluate: bool = False
    workdir: Path = Path("/tmp/andaaz-jobs")
    visibility_timeout: int = 180
    heartbeat_seconds: int = 45
    max_receive_count: int = 3

    @classmethod
    def from_env(cls) -> "WorkerSettings":
        return cls(
            region=os.environ.get("ANDAAZ_AWS_REGION", os.environ.get("AWS_REGION", "ap-south-1")),
            bucket=os.environ["ANDAAZ_S3_BUCKET"],
            prefix=os.environ.get("ANDAAZ_S3_PREFIX", "jobs"),
            queue_url=os.environ["ANDAAZ_SQS_QUEUE_URL"],
            table_name=os.environ["ANDAAZ_DYNAMODB_TABLE"],
            model=os.environ.get("ANDAAZ_AWS_MODEL", "qwen.qwen3-vl-235b-a22b"),
            max_calls=int(os.environ.get("ANDAAZ_AWS_MAX_CALLS", "2")),
            evaluate=os.environ.get("ANDAAZ_AWS_EVALUATE", "false").lower() == "true",
            workdir=Path(os.environ.get("ANDAAZ_WORKDIR", "/tmp/andaaz-jobs")),
            visibility_timeout=int(os.environ.get("ANDAAZ_SQS_VISIBILITY_SECONDS", "180")),
            heartbeat_seconds=int(os.environ.get("ANDAAZ_SQS_HEARTBEAT_SECONDS", "45")),
            max_receive_count=int(os.environ.get("ANDAAZ_SQS_MAX_RECEIVE_COUNT", "3")),
        )


def _build_fixture_cues(output: Path) -> None:
    prediction = read(output / "upstream.json")["prediction"]
    for timestamp in {step["cue_ms"] for step in prediction["steps"]} - {None}:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-ss", str(timestamp / 1000),
             "-i", str(output / "fixture.mp4"), "-frames:v", "1",
             str(output / f"cue-{timestamp}.jpg")],
            check=True, capture_output=True, timeout=15,
        )


class SQSWorker:
    """Poll SQS for jobs, run Transcribe + Bedrock + FFmpeg, and publish to S3/DynamoDB."""

    def __init__(self, settings: WorkerSettings, *, sqs_client, job_store: DynamoJobStore,
                 artifact_store: S3ArtifactStore, adapter: AWSAdapter):
        self.settings = settings
        self.sqs = sqs_client
        self.job_store = job_store
        self.artifact_store = artifact_store
        self.adapter = adapter
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def _delete_message(self, receipt_handle: str) -> None:
        self.sqs.delete_message(QueueUrl=self.settings.queue_url, ReceiptHandle=receipt_handle)

    def _start_heartbeat(self, receipt_handle: str, job_id: str) -> tuple[threading.Event, threading.Thread]:
        done = threading.Event()

        def beat():
            while not done.wait(self.settings.heartbeat_seconds):
                try:
                    self.sqs.change_message_visibility(
                        QueueUrl=self.settings.queue_url,
                        ReceiptHandle=receipt_handle,
                        VisibilityTimeout=self.settings.visibility_timeout,
                    )
                except Exception as error:
                    log_event(LOGGER, "visibility_heartbeat_failed", level=logging.WARNING,
                              job_id=job_id, error=type(error).__name__)

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        return done, thread

    def process_message(self, message: dict) -> None:
        receipt = message["ReceiptHandle"]
        attrs = message.get("Attributes") or {}
        receive_count = int(attrs.get("ApproximateReceiveCount", 1))
        try:
            body = json.loads(message["Body"])
            job_id = body["job_id"]
            mode = body["mode"]
            if not isinstance(job_id, str) or not JOB_ID_PATTERN.fullmatch(job_id) or mode not in {"fixture", "upload"}:
                raise ValueError("invalid_message_payload")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            log_event(LOGGER, "invalid_sqs_message", level=logging.WARNING, error=str(error))
            self._delete_message(receipt)
            return

        started = time.monotonic()
        folder = self.settings.workdir / job_id
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True, exist_ok=True)
        heartbeat_done, heartbeat_thread = self._start_heartbeat(receipt, job_id)
        log_event(LOGGER, "job_started", job_id=job_id, mode=mode, stage="worker", receive_count=receive_count)

        try:
            self.job_store.set_state(job_id, "processing")
            if mode == "fixture":
                output = folder / "fixture"
                run_fixture(output)
                _build_fixture_cues(output)
            else:
                self.artifact_store.hydrate_checkpoints(job_id, folder)
                source = folder / "source.mp4"
                if not self.artifact_store.download_file(self.artifact_store.key(job_id, "source.mp4"), source):
                    raise ProcessingError("invalid_media")
                metadata = source_metadata(source)
                if metadata["duration_ms"] > MAX_DURATION_MS:
                    raise ProcessingError("duration_limit")
                self.adapter.process(job_id, folder, metadata)

            self.artifact_store.publish_artifacts(job_id, folder, mode)
            self.job_store.set_state(job_id, "ready")
            self._delete_message(receipt)
            log_event(LOGGER, "job_ready", job_id=job_id, mode=mode, stage="ready",
                      elapsed_ms=round((time.monotonic() - started) * 1000))
        except ProcessingError as error:
            code = str(error)
            final_attempt = code in PERMANENT_ERRORS or receive_count >= self.settings.max_receive_count
            if final_attempt:
                self.job_store.set_state(job_id, "failed", code)
                self._delete_message(receipt)
            log_event(LOGGER, "job_failed", level=logging.ERROR, job_id=job_id, mode=mode,
                      stage="failed", error=code, retryable=not final_attempt,
                      elapsed_ms=round((time.monotonic() - started) * 1000))
        except (ValueError, OSError, subprocess.SubprocessError, ArithmeticError, KeyError) as error:
            code = "fixture_failed" if mode == "fixture" else "invalid_media"
            self.job_store.set_state(job_id, "failed", code)
            self._delete_message(receipt)
            log_event(LOGGER, "job_failed", level=logging.ERROR, job_id=job_id, mode=mode,
                      stage="failed", error=code, detail=type(error).__name__,
                      elapsed_ms=round((time.monotonic() - started) * 1000))
        except Exception as error:
            if receive_count >= self.settings.max_receive_count:
                self.job_store.set_state(job_id, "failed", "processing_failed")
            log_event(LOGGER, "job_unexpected_error", level=logging.ERROR, job_id=job_id, mode=mode,
                      stage="failed", error=type(error).__name__, receive_count=receive_count,
                      elapsed_ms=round((time.monotonic() - started) * 1000))
        finally:
            heartbeat_done.set()
            heartbeat_thread.join(timeout=2)
            shutil.rmtree(folder, ignore_errors=True)

    def run_once(self) -> int:
        response = self.sqs.receive_message(
            QueueUrl=self.settings.queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=20,
            AttributeNames=["ApproximateReceiveCount"],
        )
        messages = response.get("Messages", [])
        for message in messages:
            self.process_message(message)
        return len(messages)

    def run_forever(self) -> None:
        log_event(LOGGER, "worker_started", stage="startup", model=self.settings.model,
                  max_calls=self.settings.max_calls, evaluate=self.settings.evaluate)
        while not self._stop:
            self.run_once()
        log_event(LOGGER, "worker_stopped", stage="shutdown")


def build_worker(settings: WorkerSettings | None = None) -> SQSWorker:
    resolved = settings or WorkerSettings.from_env()
    session = boto3.Session(region_name=resolved.region)
    limits = Config(connect_timeout=5, read_timeout=60, retries={"total_max_attempts": 1})
    s3_client = session.client("s3", config=limits)
    transcribe_client = session.client("transcribe", config=limits)
    bedrock_client = session.client("bedrock-runtime", config=limits)
    sqs_client = session.client("sqs")
    ddb_client = session.client("dynamodb")

    relook_model = None
    if resolved.evaluate:
        relook_model = BedrockModel(
            boto_session=session,
            model_id=resolved.model,
            streaming=False,
            max_tokens=400,
            use_native_token_count=False,
            boto_client_config=Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 1}),
        )

    adapter = AWSAdapter(
        s3_client,
        transcribe_client,
        bedrock_client,
        resolved.bucket,
        resolved.prefix,
        resolved.region,
        resolved.model,
        resolved.max_calls,
        relook_model=relook_model,
        baseline=resolved.evaluate,
        whisper=None,
        source_in_s3=True,
    )
    job_store = DynamoJobStore(ddb_client, resolved.table_name)
    artifact_store = S3ArtifactStore(s3_client, resolved.bucket, resolved.prefix)
    return SQSWorker(resolved, sqs_client=sqs_client, job_store=job_store,
                     artifact_store=artifact_store, adapter=adapter)


def main() -> None:
    configure_logging("worker")
    worker = build_worker()

    def handle_signal(_signum, _frame):
        worker.stop()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    worker.run_forever()


if __name__ == "__main__":
    main()

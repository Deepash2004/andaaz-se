import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from botocore.exceptions import ClientError

from backend.aws_adapter import AWSAdapter
from backend.cloud_store import S3ArtifactStore
from backend.logging_config import JsonFormatter
from backend.sqs_worker import SQSWorker, WorkerSettings


def _no_such_key():
    return ClientError({"Error": {"Code": "NoSuchKey", "Message": "Not Found"}}, "GetObject")


class SQSWorkerTests(unittest.TestCase):
    def _memory_s3(self):
        objects: dict[str, bytes] = {}
        s3 = Mock()

        def put_object(Bucket, Key, Body, ContentType="application/octet-stream"):
            objects[Key] = Body.read() if hasattr(Body, "read") else Body

        def get_object(Bucket, Key):
            if Key not in objects:
                raise _no_such_key()
            return {"Body": io.BytesIO(objects[Key])}

        def paginate(Bucket, Prefix):
            matched = [{"Key": key} for key in sorted(objects) if key.startswith(Prefix)]
            return [{"Contents": matched}]

        s3.put_object.side_effect = put_object
        s3.get_object.side_effect = get_object
        s3.get_paginator.return_value = Mock(paginate=paginate)
        return s3, objects

    def test_worker_processes_fixture_and_upload_jobs_and_cleans_workdir(self):
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory) / "work"
            s3, objects = self._memory_s3()
            sqs = Mock()
            job_store = Mock()
            artifact_store = S3ArtifactStore(s3, "bucket", "jobs")

            settings = WorkerSettings(
                region="ap-south-1",
                bucket="bucket",
                prefix="jobs",
                queue_url="https://sqs.ap-south-1.amazonaws.com/123/jobs",
                table_name="andaaz-jobs",
                model="qwen.qwen3-vl-235b-a22b",
                workdir=workdir,
                heartbeat_seconds=10,
            )

            # 1. Fixture job via SQS
            fixture_id = "1" * 32
            sqs.receive_message.return_value = {
                "Messages": [{"ReceiptHandle": "rh-fix", "Body": json.dumps({"job_id": fixture_id, "mode": "fixture"})}]
            }
            worker = SQSWorker(
                settings,
                sqs_client=sqs,
                job_store=job_store,
                artifact_store=artifact_store,
                adapter=Mock(),
            )
            self.assertEqual(worker.run_once(), 1)
            job_store.set_state.assert_any_call(fixture_id, "processing")
            job_store.set_state.assert_any_call(fixture_id, "ready")
            sqs.delete_message.assert_called_once_with(QueueUrl=settings.queue_url, ReceiptHandle="rh-fix")
            self.assertIn(f"jobs/{fixture_id}/fixture/fixture.mp4", objects)
            self.assertIn(f"jobs/{fixture_id}/cues/500.jpg", objects)
            self.assertFalse((workdir / fixture_id).exists())

            # 2. Real upload job with FFmpeg, Transcribe, and Bedrock mocks (no redundant S3 upload)
            source_file = Path(directory) / "clip.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=48x48:r=10:d=1",
                 "-f", "lavfi", "-i", "color=white:s=48x48:r=10:d=1",
                 "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                 "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                 "-map", "[v]", "-map", "2:a", "-t", "2",
                 "-c:v", "mpeg4", "-c:a", "aac", str(source_file)],
                check=True,
            )
            upload_id = "2" * 32
            objects[f"jobs/{upload_id}/source.mp4"] = source_file.read_bytes()
            objects[f"jobs/{upload_id}/transcribe.json"] = json.dumps({
                "results": {"items": [
                    {"type": "pronunciation", "start_time": "0", "end_time": "0.1",
                     "alternatives": [{"content": "milk"}]}
                ]}
            }).encode()

            transcribe = Mock()
            bedrock = Mock()

            def converse(**kwargs):
                content = kwargs["messages"][0]["content"]
                rows = (
                    [{"id": "utterance", "segment_id": "s1", "quote": "milk",
                      "interval": {"start_ms": 0, "end_ms": 100}, "action": "add", "ingredient": "milk"}]
                    if len(content) == 2 else
                    [{"id": "addition", "frame_id": "frame-001", "description": "Add milk",
                      "interval": {"start_ms": 0, "end_ms": 0}, "action": "add", "ingredient": "milk"}]
                )
                return {
                    "stopReason": "end_turn",
                    "output": {"message": {"content": [{"text": json.dumps(rows)}]}},
                    "usage": {"inputTokens": 10, "outputTokens": 5},
                }

            bedrock.converse.side_effect = converse
            adapter = AWSAdapter(
                s3, transcribe, bedrock, "bucket", "jobs", "ap-south-1",
                "qwen.qwen3-vl-235b-a22b", 2, poll_seconds=0, source_in_s3=True,
            )
            sqs.reset_mock()
            job_store.reset_mock()
            sqs.receive_message.return_value = {
                "Messages": [{"ReceiptHandle": "rh-up", "Body": json.dumps({"job_id": upload_id, "mode": "upload"})}]
            }
            upload_worker = SQSWorker(
                settings,
                sqs_client=sqs,
                job_store=job_store,
                artifact_store=artifact_store,
                adapter=adapter,
            )
            self.assertEqual(upload_worker.run_once(), 1)
            job_store.set_state.assert_any_call(upload_id, "ready")
            sqs.delete_message.assert_called_once_with(QueueUrl=settings.queue_url, ReceiptHandle="rh-up")
            transcribe.start_transcription_job.assert_not_called()  # Hydrated from S3 checkpoint!
            self.assertIn(f"jobs/{upload_id}/upstream.json", objects)
            self.assertIn(f"jobs/{upload_id}/cue_manifest.json", objects)
            self.assertFalse((workdir / upload_id).exists())

            # 3. Upload job without pre-seeded transcribe.json invokes Amazon Transcribe without re-uploading source.mp4
            fresh_id = "4" * 32
            objects[f"jobs/{fresh_id}/source.mp4"] = source_file.read_bytes()
            transcribe_out = json.dumps({
                "results": {"items": [
                    {"type": "pronunciation", "start_time": "0", "end_time": "0.1",
                     "alternatives": [{"content": "milk"}]}
                ]}
            }).encode()
            completed = {"TranscriptionJobStatus": "COMPLETED", "Media": {}}
            transcribe.start_transcription_job.side_effect = (
                lambda **kwargs: (
                    completed.update(Media=kwargs["Media"]),
                    objects.__setitem__(kwargs["OutputKey"], transcribe_out),
                )
            )
            transcribe.get_transcription_job.return_value = {"TranscriptionJob": completed}
            sqs.reset_mock()
            job_store.reset_mock()
            s3.put_object.reset_mock()
            sqs.receive_message.return_value = {
                "Messages": [{"ReceiptHandle": "rh-fresh", "Body": json.dumps({"job_id": fresh_id, "mode": "upload"})}]
            }
            self.assertEqual(upload_worker.run_once(), 1)
            transcribe.start_transcription_job.assert_called_once()
            self.assertEqual(transcribe.start_transcription_job.call_args.kwargs["LanguageCode"], "hi-IN")
            uploaded_keys = [call.kwargs["Key"] for call in s3.put_object.call_args_list]
            self.assertNotIn(f"jobs/{fresh_id}/source.mp4", uploaded_keys)
            self.assertIn(f"jobs/{fresh_id}/upstream.json", objects)

    def test_retryable_vs_permanent_errors_and_json_logging(self):
        with tempfile.TemporaryDirectory() as directory:
            s3, objects = self._memory_s3()
            sqs = Mock()
            job_store = Mock()
            artifact_store = S3ArtifactStore(s3, "bucket", "jobs")
            settings = WorkerSettings(
                region="ap-south-1",
                bucket="bucket",
                prefix="jobs",
                queue_url="https://sqs.ap-south-1.amazonaws.com/123/jobs",
                table_name="andaaz-jobs",
                model="qwen.qwen3-vl-235b-a22b",
                workdir=Path(directory),
                max_receive_count=3,
            )
            worker = SQSWorker(
                settings,
                sqs_client=sqs,
                job_store=job_store,
                artifact_store=artifact_store,
                adapter=Mock(),
            )
            # Missing source.mp4 -> permanent invalid_media -> failed & deleted
            job_id = "3" * 32
            worker.process_message({
                "ReceiptHandle": "rh-perm",
                "Body": json.dumps({"job_id": job_id, "mode": "upload"}),
                "Attributes": {"ApproximateReceiveCount": "1"},
            })
            job_store.set_state.assert_any_call(job_id, "failed", "invalid_media")
            sqs.delete_message.assert_called_once()

            # Transient aws_service_error on attempt 1 -> stays retryable (message NOT deleted)
            clip = Path(directory) / "ok.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=10",
                 "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "1",
                 "-c:v", "mpeg4", "-c:a", "aac", str(clip)],
                check=True,
            )
            objects[f"jobs/{job_id}/source.mp4"] = clip.read_bytes()
            from backend.aws_adapter import ProcessingError

            adapter = Mock()
            adapter.process.side_effect = ProcessingError("aws_service_error")
            worker.adapter = adapter
            sqs.reset_mock()
            job_store.reset_mock()
            worker.process_message({
                "ReceiptHandle": "rh-retry",
                "Body": json.dumps({"job_id": job_id, "mode": "upload"}),
                "Attributes": {"ApproximateReceiveCount": "1"},
            })
            sqs.delete_message.assert_not_called()

            # On attempt 3 -> marked failed and deleted
            worker.process_message({
                "ReceiptHandle": "rh-final",
                "Body": json.dumps({"job_id": job_id, "mode": "upload"}),
                "Attributes": {"ApproximateReceiveCount": "3"},
            })
            job_store.set_state.assert_any_call(job_id, "failed", "aws_service_error")
            sqs.delete_message.assert_called_once()

        # Verify JSON log formatter produces valid single-line JSON
        formatter = JsonFormatter("worker")
        import logging
        rec = logging.LogRecord("andaaz.worker", logging.INFO, __file__, 1, "job_ready", (), None)
        rec.fields = {"event": "job_ready", "job_id": "3" * 32, "elapsed_ms": 123}
        parsed = json.loads(formatter.format(rec))
        self.assertEqual((parsed["service"], parsed["event"], parsed["elapsed_ms"]), ("worker", "job_ready", 123))

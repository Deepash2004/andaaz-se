import io
import json
import subprocess
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock

from backend.aws_adapter import AWSAdapter
from backend.aws_smoke import main


class SmokeCommandTests(unittest.TestCase):
    def test_command_runs_real_worker_with_mocked_aws(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=48x48:r=10",
                            "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "1",
                            "-c:v", "mpeg4", "-c:a", "aac", "clip.mp4"], check=True)
            s3, asr, model = Mock(), Mock(), Mock()
            model.meta.region_name = "ap-south-1"
            model.meta.config.retries = {"total_max_attempts": 1}
            raw = {"results": {"items": [{"type": "pronunciation", "start_time": "0", "end_time": "0.1",
                                          "alternatives": [{"content": "milk"}]}]}}
            s3.get_object.side_effect = lambda **_: {"Body": io.BytesIO(json.dumps(raw).encode())}
            state = {"TranscriptionJobStatus": "COMPLETED"}
            asr.start_transcription_job.side_effect = lambda **kw: state.update(Media=kw["Media"])
            asr.get_transcription_job.return_value = {"TranscriptionJob": state}

            def converse(**kwargs):
                blocks = kwargs["messages"][0]["content"]
                if "video" in blocks[0]:
                    result = {"title": "fixture", "steps": [], "ingredients": [], "links": [], "uncertainties": []}
                elif len(blocks) == 2:
                    result = [{"id": "utterance", "segment_id": "s1", "quote": "milk",
                               "interval": {"start_ms": 0, "end_ms": 100}, "action": "add", "ingredient": "milk"}]
                else:
                    result = [{"id": "addition", "frame_id": "frame-001", "description": "Add milk",
                               "interval": {"start_ms": 0, "end_ms": 0}, "action": "add", "ingredient": "milk"}]
                return {"stopReason": "end_turn", "output": {"message": {"content": [{"text": json.dumps(result)}]}}}

            model.converse.side_effect = converse
            relook_model = Mock()  # A uniquely matched clip never invokes Strands.
            factory = Mock(return_value=AWSAdapter(s3, asr, model, "bucket", "private", "ap-south-1", "profile",
                                                   2, baseline=True, relook_model=relook_model))
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(["clip.mp4"], adapter_factory=factory)
            factory.assert_not_called()
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["clip.mp4", "--confirm-live-aws"], adapter_factory=factory), 0)
            summary = json.loads(output.getvalue())
            self.assertEqual(summary["baseline_model_calls"], 1)
            self.assertEqual(summary["inspection_model_calls"], 0)
            self.assertEqual(summary["extraction_model_calls"], 2)
            self.assertNotIn("milk", output.getvalue())
            self.assertTrue((Path(summary["artifacts"]) / "relook.json").is_file())
            self.assertEqual(model.converse.call_count, 3)
            with redirect_stderr(io.StringIO()) as error:
                self.assertEqual(main(["clip.mp4", "--confirm-live-aws", "--require-inspection"],
                                      adapter_factory=factory), 1)
            self.assertEqual(json.loads(error.getvalue())["error"], "inspection_not_exercised")

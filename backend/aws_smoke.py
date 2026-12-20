"""Run one approved short recording through the AWS worker and verify its artifacts."""
import argparse
import json
import subprocess
import tempfile
from pathlib import Path
import sys

from botocore.exceptions import BotoCoreError, ClientError

from backend.aws_adapter import add_aws_arguments, configured_adapter
from backend.local_api import Jobs, MAX_BYTES
from evaluation.annotations import source_metadata
from evaluation.arms import capture_no_agent, read_relook
from evaluation.comparison import baseline_output
from evaluation.protocol import BaselineCapture, Prediction, read, verify_pack


def verify_run(folder, metadata, *, evaluate=True):
    pack = read(folder / "pack.json")
    protocol, fingerprint = verify_pack(pack)
    if any(protocol[key] != value for key, value in metadata.items()):
        raise ValueError("source metadata differs from the frozen pack")
    transcript = read(folder / "transcript.json")
    events = read(folder / "events.json")
    upstream = (folder / "upstream.json").read_bytes()
    capture = capture_no_agent(pack, upstream)
    if capture != read(folder / "no-agent.json"):
        raise ValueError("no-agent capture differs from upstream")
    recipe = Prediction.model_validate(capture["prediction"])
    if not transcript or not events["visual"] or not recipe.steps:
        raise ValueError("smoke clip needs timestamped speech, a visible action and a recipe step")
    summary = {"protocol_sha256": fingerprint, "source_sha256": metadata["source_sha256"],
               "duration_ms": metadata["duration_ms"], "transcript_segments": len(transcript),
               "visual_events": len(events["visual"]), "recipe_steps": len(recipe.steps),
               "extraction_model_calls": capture["usage"]["model_calls"], "baseline_model_calls": 0,
               "relook_model_calls": 0, "inspection_model_calls": 0, "relook_outcomes": {}}
    if not evaluate:
        return summary
    baseline_path = folder / "baseline.json"
    if not baseline_path.exists():
        raise ValueError("no baseline response captured")
    baseline = BaselineCapture.model_validate(read(baseline_path))
    if baseline.protocol_sha256 != fingerprint:
        raise ValueError("baseline differs from the frozen pack")
    Prediction.model_validate(baseline_output(baseline.response))
    relook = read(folder / "relook.json")
    _, usage, outcomes = read_relook(pack, json.loads(upstream), relook, events)
    summary.update(baseline_model_calls=1, relook_model_calls=usage.model_calls,
                   inspection_model_calls=relook.get("inspection_model_calls", 0), relook_outcomes=outcomes)
    return summary


def main(argv=None, *, adapter_factory=configured_adapter):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording", type=Path)
    parser.add_argument("--confirm-live-aws", action="store_true",
                        help="Confirm consent, approved region/profile and budget for this run")
    parser.add_argument("--require-inspection", action="store_true",
                        help="Fail unless the re-look tool sends frames for inspection")
    add_aws_arguments(parser)
    parser.set_defaults(aws_evaluate=None, aws_max_calls=2)
    args = parser.parse_args(argv)
    if not args.confirm_live_aws:
        parser.error("--confirm-live-aws is required before sending media to AWS")
    if args.aws_evaluate is None:
        args.aws_evaluate = args.whisper_model is None
    if args.require_inspection and not args.aws_evaluate:
        parser.error("--require-inspection requires --aws-evaluate")

    job = None
    try:
        size = args.recording.stat().st_size
        if args.recording.suffix.lower() != ".mp4" or not 0 < size <= MAX_BYTES:
            raise ValueError("expected a nonempty MP4 within the upload size limit")
        metadata = source_metadata(args.recording)
        if not 0 < metadata["duration_ms"] <= 60_000:
            raise ValueError("use a consented excerpt of at most 60 seconds")
        adapter = adapter_factory(args, required=True)
        output = Path("private/aws-smoke")
        output.mkdir(parents=True, mode=0o700, exist_ok=True)
        jobs = Jobs(Path(tempfile.mkdtemp(prefix="run-", dir=output)), adapter)
        try:
            with args.recording.open("rb") as source:
                job = jobs.create("upload", source, size)
        finally:
            jobs.pool.shutdown()
        folder = jobs.root / job
        status = jobs.get(job)
        if status["status"] != "ready":
            print(json.dumps({"status": "failed", "job_id": job, "error": status["error"],
                              "artifacts": str(folder)}), file=sys.stderr)
            return 1
        summary = verify_run(folder, metadata, evaluate=args.aws_evaluate)
        result = {"status": "passed", "job_id": job, "artifacts": str(folder), **summary}
        if args.require_inspection and not summary["inspection_model_calls"]:
            result.update(status="failed", error="inspection_not_exercised")
            print(json.dumps(result), file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2))
        return 0
    except (ValueError, OSError, KeyError, TypeError, BotoCoreError, ClientError):
        print(json.dumps({"status": "failed", "job_id": job,
                          "error": "artifact_verification_failed" if job else "invalid_input_or_aws_configuration",
                          **({"artifacts": str(jobs.root / job)} if job else {})}), file=sys.stderr)
        return 1
    except (ArithmeticError, EOFError, subprocess.SubprocessError):
        print(json.dumps({"status": "failed", "job_id": job, "error": "invalid_media_or_artifact"}),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

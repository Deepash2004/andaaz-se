"""Adapters at the model-response and pre-relook boundaries of the evaluation."""
import hashlib
import json
import time
from typing import Literal

from evaluation.annotations import Record, Text

from evaluation.protocol import BaselineCapture, Digest, Ms, NoAgentCheckpoint, Prediction, Usage, digest, verify_pack


def capture_baseline(pack, client):
    """Call an injected Bedrock client once. An offline test injects a stub client."""
    protocol, fingerprint = verify_pack(pack)
    if "video" not in pack["request"]["messages"][0]["content"][0]:
        raise ValueError("baseline requires a frozen video input")
    if client.meta.region_name != protocol["region"]:
        raise ValueError("client region differs from the frozen region")
    retries = client.meta.config.retries or {}
    if retries.get("total_max_attempts") != 1:
        raise ValueError("baseline requires a client configured for one total attempt")
    start = time.monotonic_ns()
    response = client.converse(**pack["request"])
    elapsed = (time.monotonic_ns() - start) // 1_000_000
    return BaselineCapture(protocol_sha256=fingerprint, arm="baseline", elapsed_ms=elapsed,
                           response=response).model_dump()


def capture_no_agent(pack, upstream: bytes):
    """Read the frozen pipeline output at the branch before any agent work."""
    _, fingerprint = verify_pack(pack)
    stage = json.loads(upstream)
    if stage["stage"] != "validated_pre_relook" or stage["protocol_sha256"] != fingerprint:
        raise ValueError("expected the matching validated pre-relook stage")
    return NoAgentCheckpoint.model_validate({
        "arm": "no_agent", "protocol_sha256": fingerprint,
        "pipeline_revision": stage["pipeline_revision"], "relook_enabled": stage["relook_enabled"],
        "relook_calls": stage["relook_calls"], "usage": stage["usage"], "prediction": stage["prediction"],
        "upstream_sha256": hashlib.sha256(upstream).hexdigest(),
    }).model_dump()


class ReLookReview(Record):
    speech_id: Text
    visual_id: Text | None
    outcome: Literal["resolved", "abstained"]
    reason: Text
    needs_review: bool
    model_calls: Ms
    tool_calls: Ms
    elapsed_ms: Ms
    trace: list[dict]


def read_relook(pack, upstream, snapshot, events):
    """Validate the paired branch and return its prediction and added work."""
    _, fingerprint = verify_pack(pack)
    if (snapshot["stage"] != "relook_reviewed" or snapshot["relook_enabled"] is not True
            or snapshot["protocol_sha256"] != fingerprint
            or snapshot["pre_relook_sha256"] != digest(upstream)):
        raise ValueError("re-look did not branch from this no-agent artifact")
    for key in ("pipeline_revision", "extraction_sha256", "alignment_settings", "usage"):
        if snapshot[key] != upstream[key]:
            raise ValueError(f"re-look changed shared upstream field: {key}")

    reviews = [ReLookReview.model_validate(row) for row in snapshot["relook_reviews"]]
    from backend.no_agent import _project_snapshot, build_snapshot

    if build_snapshot(pack, events) != upstream:
        raise ValueError("events do not reproduce the frozen no-agent snapshot")
    previous = upstream["alignment"]
    by_speech = {row["speech_id"]: row for row in previous if row["speech_id"] is not None}
    eligible = {key for key, row in by_speech.items()
                if row["match_type"] == "uncertain_match" and len(row["candidates"]) >= 2}
    seen, resolved = set(), {}
    for review in reviews:
        if review.speech_id not in eligible or review.speech_id in seen:
            raise ValueError("re-look review must target a distinct eligible case")
        seen.add(review.speech_id)
        if review.outcome == "abstained":
            if review.visual_id is not None or not review.needs_review:
                raise ValueError("abstention must remain unresolved")
            continue
        if (review.needs_review or review.reason != "validated_inspection" or review.visual_id not in
                {c["visual_id"] for c in by_speech[review.speech_id]["candidates"]}):
            raise ValueError("invalid resolved review")
        resolved[review.speech_id] = review.visual_id

    expected = _project_snapshot(pack, events, resolved) if resolved else upstream
    if snapshot["alignment"] != expected["alignment"] or snapshot["prediction"] != expected["prediction"]:
        raise ValueError("re-look output differs from its recorded resolutions")

    calls = sum(row.model_calls for row in reviews)
    if (snapshot["relook_calls"] != len(reviews) or snapshot["relook_model_calls"] != calls
            or snapshot["uninspected_cases"] != len(eligible - seen)):
        raise ValueError("inconsistent re-look counters")
    prediction = Prediction.model_validate(snapshot["prediction"]).model_dump()
    inspection_calls = snapshot.get("inspection_model_calls", 0)
    if type(inspection_calls) is not int or not 0 <= inspection_calls <= sum(row.tool_calls for row in reviews):
        raise ValueError("invalid inspection model call count")
    delta = Usage(elapsed_ms=snapshot["relook_elapsed_ms"], model_calls=calls + inspection_calls,
                  input_tokens=None, output_tokens=None)
    return prediction, delta, {"reviewed": len(reviews), "resolved": len(resolved),
                               "abstained": len(reviews) - len(resolved),
                               "uninspected": len(eligible - seen),
                               "tool_calls": sum(row.tool_calls for row in reviews)}

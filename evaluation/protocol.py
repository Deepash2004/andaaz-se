"""Frozen input and output contracts shared by the evaluation arms."""
import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import Field

from evaluation.annotations import Interval, Record, Text, source_metadata

Ms = Annotated[int, Field(ge=0)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
PROMPT = Path(__file__).resolve().parents[1] / "prompts/baseline/v1.txt"


class Segment(Record):
    id: Text
    interval: Interval
    text: Text


class Ingredient(Record):
    name: Text
    original_phrase: Text | None
    quantity_status: Literal["stated", "relative_estimate", "unspecified"]
    quantity_text: Text | None
    relative_reference: Text | None
    before_ms: Ms | None
    after_ms: Ms | None
    speech_ms: Ms | None
    visual_ms: Ms | None


class Step(Record):
    instruction: Text
    speech_ms: Ms | None
    action_ms: Ms | None
    cue_ms: Ms | None
    cue_description: Text | None


class Association(Record):
    speech_ms: Ms
    action_ms: Ms | None


class Prediction(Record):
    title: Text
    ingredients: list[Ingredient]
    steps: list[Step]
    links: list[Association]
    uncertainties: list[Text]


class Usage(Record):
    elapsed_ms: Ms | None
    model_calls: Ms
    input_tokens: Ms | None
    output_tokens: Ms | None


class BaselineCapture(Record):
    protocol_sha256: Digest
    arm: Literal["baseline"]
    elapsed_ms: Ms | None
    # First raw Bedrock Converse response, including stopReason and usage.
    response: dict


class NoAgentCheckpoint(Record):
    protocol_sha256: Digest
    arm: Literal["no_agent"]
    relook_enabled: Literal[False]
    relook_calls: Literal[0]
    pipeline_revision: Text
    # Fingerprint of the persisted extraction/alignment artifact feeding this recipe.
    upstream_sha256: Digest
    usage: Usage
    # Preserve the original, unedited, pre-relook projection even if invalid.
    prediction: dict


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def prepare(args):
    media = source_metadata(args.media)
    content = []
    if args.s3_uri is not None:
        uri = urlparse(args.s3_uri)
        if uri.scheme != "s3" or not uri.netloc or not uri.path.strip("/") or uri.query or uri.fragment:
            raise ValueError("supply an S3 object URI for the exact local recording")
        content.append({"video": {"format": "mp4", "source": {"s3Location": {"uri": args.s3_uri}}}})
    if args.media.suffix.lower() != ".mp4":
        raise ValueError("this protocol supports a complete MP4 recording")
    raw = read(args.transcript)
    if not isinstance(raw, list) or not raw:
        raise ValueError("expected a nonempty timestamped transcript array")
    segments = [Segment.model_validate(item) for item in raw]
    if len({s.id for s in segments}) != len(segments) or any(
        s.interval.end_ms > media["duration_ms"] for s in segments
    ):
        raise ValueError("transcript has duplicate IDs or extends outside the recording")
    if args.tolerance_ms < 0:
        raise ValueError("tolerance must be nonnegative")
    prompt = PROMPT.read_text(encoding="utf-8")
    schema = Prediction.model_json_schema()
    content.append({"text": json.dumps({"transcript": raw, "output_schema": schema}, ensure_ascii=False)})
    request = {"modelId": args.model, "system": [{"text": prompt}],
               "messages": [{"role": "user", "content": content}],
               "inferenceConfig": {"temperature": 0, "maxTokens": 8192}}
    protocol = {"version": 1, "origin": args.origin, **media, "region": args.region,
                "model_id": args.model, "transcript_sha256": digest(raw), "prompt_sha256": digest(prompt),
                "schema_sha256": digest(schema), "request_sha256": digest(request),
                "tolerance_ms": args.tolerance_ms, "split": args.split}
    return {"protocol": protocol, "protocol_sha256": digest(protocol), "request": request}


def occurrence(ms, observations, tolerance):
    if ms is None or not observations:
        return None
    distances = [(max(o.interval.start_ms - ms, ms - o.interval.end_ms, 0), o.id)
                 for o in observations]
    closest = min(distance for distance, _ in distances)
    ids = [i for distance, i in distances if distance == closest]
    return ids[0] if closest <= tolerance and len(ids) == 1 else None


def ratio(n, d):
    return {"numerator": n, "denominator": d, "value": n / d if d else None}


def verify_pack(pack):
    p = pack["protocol"]
    fingerprint = digest(p)
    if (fingerprint != pack["protocol_sha256"] or digest(pack["request"]) != p["request_sha256"]
            or p["version"] != 1 or p["schema_sha256"] != digest(Prediction.model_json_schema())):
        raise ValueError("invalid or incompatible frozen protocol")
    return p, fingerprint

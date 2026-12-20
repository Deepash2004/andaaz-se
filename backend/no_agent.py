"""Deterministic alignment and recipe projection from typed extraction artifacts."""

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError

from evaluation.annotations import Interval, Record, Text
from evaluation.protocol import Digest, Ms, Prediction, Segment, Usage, digest, read, verify_pack

ALIASES = {
    "pour": "add", "doodh": "milk", "दूध": "milk", "gajar": "carrot",
    "carrots": "carrot", "गाजर": "carrot", "mix": "stir",
}


def canonical(text):
    if text is None:
        return None
    normalized = " ".join(text.casefold().split())
    return ALIASES.get(normalized, normalized)


class Speech(Record):
    id: Text
    segment_id: Text
    interval: Interval
    quote: Text
    action: Text
    ingredient: Text | None = None
    intent: Literal["affirmed", "conditional", "negated"] = "affirmed"
    timing: Literal["unspecified", "future", "retrospective"] = "unspecified"


class Frame(Record):
    id: Text
    timestamp_ms: Ms
    shot: Text


class Visual(Record):
    id: Text
    interval: Interval
    action: Text
    ingredient: Text | None = None
    description: Text
    frame_id: Text
    cue_frame_id: Text | None = None
    cue_description: Text | None = None


class Settings(Record):
    before_ms: Ms = 5_000
    after_ms: Ms = 25_000
    min_score: int = Field(default=75, ge=0, le=100)
    min_margin: int = Field(default=15, ge=1, le=100)


class Extracted(Record):
    protocol_sha256: Digest
    pipeline_revision: Text
    usage: Usage
    speech: list[Speech]
    visual: list[Visual]
    frames: list[Frame]
    settings: Settings = Field(default_factory=Settings)


def index(items):
    result = {item.id: item for item in items}
    if len(result) != len(items):
        raise ValueError("duplicate extraction ID")
    return result


def relation_to(speech, visual, settings):
    before = speech.interval.start_ms - visual.interval.end_ms
    after = visual.interval.start_ms - speech.interval.end_ms
    if before > 0:
        if before <= settings.before_ms and speech.timing != "future":
            return "action_before_instruction", before, settings.before_ms
    elif after > 0:
        if after <= settings.after_ms and speech.timing != "retrospective":
            return "instruction_before_action", after, settings.after_ms
    else:
        return "action_confirmed", 0, 1
    return None


def align(speech, visuals, settings):
    candidates = []
    if speech.intent == "affirmed":
        for visual in visuals:
            if canonical(speech.action) != canonical(visual.action):
                continue
            spoken, seen = canonical(speech.ingredient), canonical(visual.ingredient)
            if spoken and seen and spoken != seen:
                continue
            timing = relation_to(speech, visual, settings)
            if timing is None:
                continue
            relation, gap, window = timing
            ingredient_score = 30 if spoken and seen else 15
            score = 40 + ingredient_score + (30 * (window - gap)) // window
            candidates.append({"visual_id": visual.id, "relation": relation, "score": score})
    candidates.sort(key=lambda row: (-row["score"], row["visual_id"]))
    best = candidates[0] if candidates else None
    if best and best["score"] >= settings.min_score and (
        len(candidates) == 1 or best["score"] - candidates[1]["score"] >= settings.min_margin
    ):
        return {"speech_id": speech.id, "visual_id": best["visual_id"],
                "match_type": best["relation"], "candidates": candidates}
    return {"speech_id": speech.id, "visual_id": None, "candidates": candidates,
            "match_type": "uncertain_match" if candidates or speech.intent != "affirmed" else "audio_only"}


def grounded_speech(event, segment, duration):
    return bool(segment and segment.interval.start_ms <= event.interval.start_ms <=
                event.interval.end_ms <= segment.interval.end_ms <= duration and event.quote in segment.text)


def validate_inputs(extraction, pack, protocol):
    raw_segments = json.loads(pack["request"]["messages"][0]["content"][-1]["text"])["transcript"]
    if digest(raw_segments) != protocol["transcript_sha256"]:
        raise ValueError("transcript differs from the frozen source")
    segments = index([Segment.model_validate(row) for row in raw_segments])
    index(extraction.speech)
    visuals = index(extraction.visual)
    frames = index(extraction.frames)
    duration = protocol["duration_ms"]
    for event in extraction.speech:
        if not grounded_speech(event, segments.get(event.segment_id), duration):
            raise ValueError(f"speech evidence does not ground {event.id}")
    if any(frame.timestamp_ms > duration for frame in frames.values()):
        raise ValueError("frame outside source duration")
    for event in visuals.values():
        frame = frames.get(event.frame_id)
        if (not frame or not event.interval.start_ms <= frame.timestamp_ms <= event.interval.end_ms <= duration):
            raise ValueError(f"visual event lacks in-interval frame evidence: {event.id}")
        if event.cue_frame_id is not None and event.cue_frame_id not in frames:
            raise ValueError(f"unknown cue frame for {event.id}")
    return visuals, frames


def build_snapshot(pack, extracted):
    return _project_snapshot(pack, extracted, {})


def _project_snapshot(pack, extracted, reviewed_matches):
    protocol, fingerprint = verify_pack(pack)
    extraction = Extracted.model_validate(extracted)
    if extraction.protocol_sha256 != fingerprint:
        raise ValueError("extraction and request refer to different protocols")
    visuals, frames = validate_inputs(extraction, pack, protocol)
    speech = sorted(extraction.speech, key=lambda item: (item.interval.start_ms, item.id))
    associated = defaultdict(list)
    decisions, links, uncertainties, steps, ingredients = [], [], [], [], []
    for item in speech:
        decision = align(item, visuals.values(), extraction.settings)
        decisions.append(decision)
        if decision["match_type"] == "uncertain_match" and item.id in reviewed_matches:
            accepted = next(row for row in decision["candidates"]
                            if row["visual_id"] == reviewed_matches[item.id])
            decision.update(visual_id=accepted["visual_id"], match_type=accepted["relation"],
                            resolved_by="relook")
        visual_id = decision["visual_id"]
        if item.intent == "affirmed":
            links.append({"speech_ms": item.interval.start_ms,
                          "action_ms": visuals[visual_id].interval.start_ms if visual_id else None})
        if visual_id:
            associated[visual_id].append(item)
        elif decision["match_type"] == "audio_only":
            steps.append({"instruction": item.quote, "speech_ms": item.interval.start_ms, "action_ms": None,
                          "cue_ms": None, "cue_description": None})
            uncertainties.append(f"Unconfirmed spoken instruction ({item.id}).")
        else:
            uncertainties.append(f"Unresolved spoken evidence ({item.id}).")
    for visual in sorted(visuals.values(), key=lambda item: (item.interval.start_ms, item.id)):
        action_frame = frames[visual.frame_id]
        cue = frames.get(visual.cue_frame_id)
        if (cue and (cue.shot != action_frame.shot or cue.timestamp_ms >= visual.interval.start_ms
                     or not visual.cue_description)):
            cue = None
        related = associated[visual.id]
        speech_ms = related[0].interval.start_ms if related else None
        if not related:
            decisions.append({"speech_id": None, "visual_id": visual.id,
                              "match_type": "visual_only", "candidates": []})
        steps.append({"instruction": visual.description, "speech_ms": speech_ms,
                      "action_ms": visual.interval.start_ms, "cue_ms": cue.timestamp_ms if cue else None,
                      "cue_description": visual.cue_description if cue else None})
        if visual.ingredient and canonical(visual.action) == "add":
            ingredients.append({"name": canonical(visual.ingredient), "original_phrase": related[0].quote if related else None,
                                "quantity_status": "unspecified", "quantity_text": None, "relative_reference": None,
                                "before_ms": None, "after_ms": None, "speech_ms": speech_ms,
                                "visual_ms": visual.interval.start_ms})
    steps.sort(key=lambda row: row["action_ms"] if row["action_ms"] is not None else row["speech_ms"])
    prediction = Prediction.model_validate({"title": "Cooking demonstration", "ingredients": ingredients,
                                            "steps": steps, "links": links, "uncertainties": uncertainties})
    return {"stage": "validated_pre_relook", "protocol_sha256": fingerprint,
            "pipeline_revision": extraction.pipeline_revision, "relook_enabled": False, "relook_calls": 0,
            "usage": extraction.usage.model_dump(), "prediction": prediction.model_dump(),
            "extraction_sha256": digest(extracted), "alignment": decisions,
            "alignment_settings": extraction.settings.model_dump()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("pack", "events", "output"):
        parser.add_argument(argument, type=Path)
    args = parser.parse_args()
    try:
        snapshot = build_snapshot(read(args.pack), read(args.events))
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(snapshot, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    except ValidationError as error:
        parser.exit(1, f"Invalid event artifact ({error.error_count()} schema errors).\n")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Snapshot failed: {error}\n")


if __name__ == "__main__":
    main()

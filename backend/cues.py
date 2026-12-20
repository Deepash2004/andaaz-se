"""Conservative pre-action frame selection on the source clock."""
from bisect import bisect_right
import json
import re
import subprocess


PTS = re.compile(r"\bn:\s*\d+\s+pts:\s*-?\d+\s+pts_time:([\d.eE+-]+)")
CUE_LOOKBACK_MS = 2_000


def detect_cuts(source):
    """Return timestamps of the first frames detected after hard cuts."""
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-i", str(source), "-map", "0:v:0",
         "-vf", r"scale=320:-2,select=gt(scene\,0.25),showinfo", "-an", "-f", "null", "-"],
        capture_output=True, text=True, check=True, timeout=90,
    )
    return sorted({round(float(timestamp) * 1000) for timestamp in PTS.findall(result.stderr)})


def batch_frames(samples, cuts):
    return {key: {"id": key, "timestamp_ms": ms, "shot": f"shot-{bisect_right(cuts, ms)}"}
            for key, ms, _ in samples}


def cue_allowed(action, candidate):
    if candidate is None or action["shot"] != candidate["shot"]:
        return False
    gap = action["timestamp_ms"] - candidate["timestamp_ms"]
    return 0 < gap <= CUE_LOOKBACK_MS


def resolve_cue_files(folder, mode, recipe):
    """Return existing cue JPEG paths keyed by step cue_ms for a ready job."""
    steps = [step for step in recipe["steps"] if step["cue_ms"] is not None]
    if not steps:
        return {}
    if mode == "fixture":
        candidates = {step["cue_ms"]: folder / f"cue-{step['cue_ms']}.jpg" for step in steps}
    else:
        events = json.loads((folder / "events.json").read_text(encoding="utf-8"))
        frames = {frame["id"]: frame for frame in events["frames"]}
        by_action = {}
        for event in events["visual"]:
            key = event["cue_frame_id"]
            if key and re.fullmatch(r"frame-[0-9]{3}", key) and key in frames:
                pair = (event["interval"]["start_ms"], frames[key]["timestamp_ms"])
                by_action.setdefault(pair, set()).add(key)
        by_timestamp = {}
        for step in steps:
            timestamp = step["cue_ms"]
            keys = by_action.get((step["action_ms"], timestamp), set())
            by_timestamp.setdefault(timestamp, set()).update(keys)
        candidates = {timestamp: folder / f"{next(iter(keys))}.jpg"
                      for timestamp, keys in by_timestamp.items() if len(keys) == 1}
    return {timestamp: path for timestamp, path in candidates.items() if path.is_file()}

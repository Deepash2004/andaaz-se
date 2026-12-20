"""Run a local multilingual Whisper model on the video's playback timeline."""

import json
import re
import subprocess
import tempfile
from pathlib import Path

from evaluation.protocol import file_hash, read

FIRST_AUDIO_PTS = re.compile(r"ashowinfo[^\n]*?\bn:0\s+pts:\S+\s+pts_time:(\S+)")


class WhisperError(Exception):
    pass


class WhisperTranscriber:
    def __init__(self, executable: str, model: Path):
        self.executable = executable
        self.model = model.resolve()
        self.model_sha256 = file_hash(self.model)

    def capture(self, source: Path, destination: Path):
        with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
            audio = Path(directory) / "audio.wav"
            output = Path(directory) / "whisper"
            try:
                extracted = subprocess.run(
                    ["ffmpeg", "-nostdin", "-nostats", "-v", "info", "-i", str(source), "-map", "0:a:0",
                     "-af", "aresample=async=1,ashowinfo", "-ac", "1", "-ar", "16000",
                     "-c:a", "pcm_s16le", str(audio)],
                    capture_output=True, text=True, check=True, timeout=60,
                )
                first_frame = FIRST_AUDIO_PTS.search(extracted.stderr)
                if first_frame is None:
                    raise WhisperError("no_speech_detected")
                origin_ms = round(float(first_frame[1]) * 1000)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                raise WhisperError("audio_extraction_failed") from error
            try:
                subprocess.run(
                    [self.executable, "-m", str(self.model), "-f", str(audio), "-l", "hi",
                     "-ng", "-t", "2", "-oj", "-of", str(output)],
                    capture_output=True, check=True, timeout=300,
                )
                raw_path = output.with_suffix(".json")
                read(raw_path)
                # The WAV starts at the first decoded audio frame. Commit that offset before the raw capture.
                timing = Path(directory) / "timing.json"
                timing.write_text(json.dumps({"audio_start_ms": origin_ms}), encoding="utf-8")
                timing.replace(destination.with_suffix(".timing.json"))
                raw_path.replace(destination)
            except subprocess.TimeoutExpired as error:
                raise WhisperError("transcription_timeout") from error
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
                raise WhisperError("whisper_failed") from error


def whisper_segments(raw, duration_ms, audio_start_ms):
    segments = []
    for item in raw["transcription"]:
        text = item["text"].strip()
        start = item["offsets"]["from"]
        end = item["offsets"]["to"]
        if type(start) is not int or type(end) is not int or not 0 <= start < end:
            raise ValueError("invalid Whisper timestamps")
        start = max(0, start + audio_start_ms)
        end = min(end + audio_start_ms, duration_ms)
        if text and start < end:
            segments.append({"id": f"s{len(segments) + 1}",
                             "interval": {"start_ms": start, "end_ms": end},
                             "text": text})
    if not segments:
        raise WhisperError("no_speech_detected")
    return segments

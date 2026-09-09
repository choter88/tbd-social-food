"""Stage 2: WAV -> transcript via local whisper.cpp.

Local-only on purpose: the Anthropic API doesn't accept audio, so it can't
serve as the fallback, and a cloud fallback would mean a second API account
for a path that rarely runs. If whisper fails on a reel it's recorded as
transcribe_failed, and the next batch run retries it (only status-ok posts
are skipped).
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

# Under this many characters the reel is probably music-only. We save the
# transcript anyway and flag it — that flag is how music-only reels get found.
LOW_CONTENT_CHARS = 50


def model_path() -> Path:
    return Path(os.environ.get("WHISPER_MODEL", "models/ggml-large-v3-turbo.bin"))


def is_low_content(transcript: str) -> bool:
    return len(transcript.strip()) < LOW_CONTENT_CHARS


def transcribe(wav: Path) -> tuple[str, str]:
    """Returns (transcript, engine). Raises with a fix-it message on failure;
    the caller records that message in the post's error column."""
    if not shutil.which("whisper-cli"):
        raise RuntimeError("whisper-cli not found — run: brew install whisper-cpp")
    if not model_path().exists():
        raise RuntimeError(
            f"whisper model missing at {model_path()} — see README for the download step")
    # -np: print nothing except the transcription; -nt: no timestamps
    proc = subprocess.run(
        ["whisper-cli", "-m", str(model_path()), "-f", str(wav), "-np", "-nt"],
        capture_output=True, text=True, timeout=600,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr[-500:])
    return proc.stdout.strip(), "whisper_local"


def to_wav(video: Path, dest: Path) -> Path | None:
    """16 kHz mono WAV for whisper, or None when the video has no audio.

    The WAVs fetch.py used to leave behind were pruned long ago, so the
    frames pass makes its own in a temp directory and deletes it.
    """
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", str(video), "-ar", "16000", "-ac", "1",
         "-c:a", "pcm_s16le", str(dest)],
        capture_output=True, timeout=300,
    )
    if proc.returncode != 0 or not dest.exists() or not dest.stat().st_size:
        dest.unlink(missing_ok=True)
        return None
    return dest


def parse_whisper_json(doc: dict) -> list[list]:
    """whisper-cli -oj output -> [[from_seconds, to_seconds, text], ...].

    Offsets are milliseconds. Empty segments are dropped: whisper emits them
    for music and silence, and they only pad the prompt.
    """
    out = []
    for seg in (doc or {}).get("transcription") or []:
        off = seg.get("offsets") or {}
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        out.append([off.get("from", 0) / 1000.0, off.get("to", 0) / 1000.0, text])
    return out


def segments(wav: Path) -> list[list]:
    """Transcribe with timestamps. Same binary and model as transcribe(),
    asking for JSON instead of plain text so the offsets survive."""
    if not shutil.which("whisper-cli"):
        raise RuntimeError("whisper-cli not found -- run: brew install whisper-cpp")
    if not model_path().exists():
        raise RuntimeError(
            f"whisper model missing at {model_path()} -- see README for the download step")
    base = wav.with_suffix("")
    proc = subprocess.run(
        ["whisper-cli", "-m", str(model_path()), "-f", str(wav), "-np", "-oj",
         "-of", str(base)],
        capture_output=True, text=True, timeout=900,
    )
    out = base.with_suffix(".json")
    try:
        if proc.returncode != 0 or not out.exists():
            raise RuntimeError(proc.stderr[-500:] or "whisper produced no JSON")
        return parse_whisper_json(json.loads(out.read_text()))
    finally:
        out.unlink(missing_ok=True)

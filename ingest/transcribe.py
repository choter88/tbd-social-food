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


def transcribe(wav: Path) -> tuple[str, str, list[list], str | None]:
    """Returns (transcript, engine, segments, language). Raises with a fix-it
    message on failure; the caller records that message in the post's error
    column. language is whisper's ISO 639-1 code for what it heard ("en",
    "ja"), or None when it did not say.

    One whisper run, not two. This used to ask for plain text (-nt) and the
    frames pass later re-extracted the wav and ran whisper AGAIN for the
    timestamps -- same binary, same model, same audio, twice per reel, on the
    heaviest local step in the pipeline. Ask for JSON once and derive the
    plain text from it; the segments are stored at ingest and the frames
    pass finds them already there.
    """
    segs, language = _run(wav)
    return text_of(segs), "whisper_local", segs, language


def text_of(segs: list[list]) -> str:
    """Plain transcript from timestamped segments -- what -nt used to print."""
    return " ".join(t for _, _, t in segs).strip()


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


def whisper_language(doc: dict) -> str | None:
    """The language whisper detected, from -oj output's result block."""
    return ((doc or {}).get("result") or {}).get("language") or None


def whisper_args(wav: Path, base: Path) -> list[str]:
    """The whisper-cli command line. -l auto: left out, whisper-cli assumes
    English and TRANSLATES anything else -- a Japanese song came back as
    English "lyrics" and was stored as if the creator had said them
    (2026-10-01). WHISPER_LANGUAGE pins one language for a test."""
    return ["whisper-cli", "-m", str(model_path()), "-f", str(wav), "-np", "-oj",
            "-l", os.environ.get("WHISPER_LANGUAGE", "auto"), "-of", str(base)]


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
    return _run(wav)[0]


def _run(wav: Path) -> tuple[list[list], str | None]:
    """One whisper-cli run: (segments, detected language)."""
    if not shutil.which("whisper-cli"):
        raise RuntimeError("whisper-cli not found -- run: brew install whisper-cpp")
    if not model_path().exists():
        raise RuntimeError(
            f"whisper model missing at {model_path()} -- see README for the download step")
    base = wav.with_suffix("")
    out = base.with_suffix(".json")
    # whisper.cpp writes tokens, not characters, and a character can be
    # split across two: Thai reels came back with a segment ending two bytes
    # into a three-byte letter and the third byte gone, and a Korean
    # "르르르..." loop was cut off mid-letter. Strict decoding (stdout first,
    # then the JSON) failed the whole reel over one letter -- 18 reels by
    # 2026-10-11, left with no transcript and their .wav and .json behind.
    # The lost byte cannot be recovered; the letter becomes U+FFFD.
    try:
        proc = subprocess.run(whisper_args(wav, base), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=900)
        if proc.returncode != 0 or not out.exists():
            raise RuntimeError(proc.stderr[-500:] or "whisper produced no JSON")
        doc = json.loads(out.read_text(encoding="utf-8", errors="replace"))
        return parse_whisper_json(doc), whisper_language(doc)
    finally:
        out.unlink(missing_ok=True)

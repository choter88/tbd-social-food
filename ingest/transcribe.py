"""Stage 2: WAV -> transcript via local whisper.cpp.

Local-only on purpose: the Anthropic API doesn't accept audio, so it can't
serve as the fallback, and a cloud fallback would mean a second API account
for a path that rarely runs. If whisper fails on a reel it's recorded as
transcribe_failed, and the next batch run retries it (only status-ok posts
are skipped).
"""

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

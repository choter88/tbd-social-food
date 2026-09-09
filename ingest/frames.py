"""Stage 4: the last read of a stored video.

One pass produces everything we would otherwise need the video for again:

  video -> 1 fps strip (the archive)        media/strips/<shortcode>/<sss>.jpg
        -> transcript with timestamps       posts.segments
        -> a frame per dish + hero + venue  media/frames/<shortcode>/<slug>.jpg

The dish frames are what the site shows beside each dish. The strip is what
makes deleting the videos safe: any future frame need is served from it,
which is why it is stored at the video's own resolution rather than the
downscaled size the model reads.

Keys are derived from the DISH NAME, not the item id. Item ids differ
between machines and are re-minted by `ingest reextract`; the site's dish
arrays are keyed by name, so the name is the only identifier both ends
already agree on.
"""

import base64
import json
import math
import os
import re
import subprocess
from pathlib import Path

import anthropic

DEFAULT_MODEL = "claude-haiku-4-5"

# Where the two kinds of output live. Both are overridable so the three-model
# comparison can give each run its own frames directory while sharing one
# strip directory (the strip does not depend on the model).
STRIP_DIR = Path(os.environ.get("STRIP_DIR", "media/strips"))
FRAMES_DIR = Path(os.environ.get("FRAMES_DIR", "media/frames"))

# ponytail: two thresholds, deliberately different. STORE_MIN decides whether
# a JPEG is written at all (cheap to keep, impossible to recover once the
# videos are gone, so it is generous). FRAME_MIN in the site repo's
# export_db.py decides whether a stored frame is PUBLISHED, and that one is
# tuned by republishing, never by re-running this pass.
STORE_MIN = 0.4

# The model reads a downscaled strip: 400px tall is ~120 vision tokens a
# frame and still readable for "which dish is this". The stored frame is cut
# from the full-size strip instead, so nothing the page shows is downscaled.
MODEL_FRAME_HEIGHT = 400
MAX_MODEL_FRAMES = 60


def model_times(duration: float) -> list[int]:
    """Whole seconds to show the model, at most MAX_MODEL_FRAMES of them.

    Whole seconds on purpose: the archive strip is 1 fps, so every timestamp
    the model can name is already a file on disk and the stored frame is a
    copy rather than a second decode of the video.
    """
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 1:
        return [0]
    last = max(int(duration - 0.5), 0)
    stride = max(2, math.ceil(duration / MAX_MODEL_FRAMES))
    return list(range(0, last + 1, stride))


def slug(name: str) -> str:
    """A dish name as a filename-safe key, stable across machines."""
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:40]
    return s.strip("-") or "dish"


def segment_lines(segments) -> str:
    """Timestamped transcript, one line per whisper segment, for the prompt."""
    out = []
    for seg in segments or []:
        try:
            a, b, text = seg[0], seg[1], seg[2]
        except (IndexError, TypeError):
            continue
        text = (text or "").strip()
        if text:
            out.append(f"[{float(a):.1f}-{float(b):.1f}] {text}")
    return "\n".join(out)


def _clamp(value) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _snap(t, times: list[int]):
    """The sampled second nearest t, or None if t is not a number."""
    if not times:
        return None
    try:
        t = float(t)
    except (TypeError, ValueError):
        return None
    return min(times, key=lambda x: abs(x - t))


def normalize(data: dict, dish_names: list[str], times: list[int]) -> dict:
    """Belt and braces on top of the prompt, enforced in code so a model slip
    can't reach the DB: a pick for a dish we did not ask about is dropped, a
    timestamp is snapped to a second that exists on the strip, confidence is
    clamped, and a dish the model skipped still gets a row recording that we
    looked and found nothing."""
    data = data if isinstance(data, dict) else {}
    seen: dict[str, dict] = {}
    for p in (data.get("picks") or []):
        if not isinstance(p, dict):
            continue
        name = p.get("dish")
        if name not in dish_names or name in seen:
            continue
        t = _snap(p.get("t"), times)
        shown = bool(p.get("shown")) and t is not None
        seen[name] = {
            "dish": name,
            "t": t if shown else None,
            "confidence": _clamp(p.get("confidence")) if shown else 0.0,
            "shown": shown,
            "why": str(p.get("why") or "")[:300],
        }
    picks = [seen.get(n, {"dish": n, "t": None, "confidence": 0.0,
                          "shown": False, "why": ""}) for n in dish_names]

    def one(key: str) -> dict:
        f = data.get(key)
        f = f if isinstance(f, dict) else {}
        t = _snap(f.get("t"), times)
        shown = t is not None and bool(f.get("shown", True))
        return {"t": t if shown else None,
                "confidence": _clamp(f.get("confidence")) if shown else 0.0}

    return {"picks": picks, "hero": one("hero"), "venue": one("venue")}


def strip_dir_for(shortcode: str) -> Path:
    return STRIP_DIR / shortcode


def strip_frame(shortcode: str, t) -> Path | None:
    """The archived frame for a whole second, if it exists."""
    if t is None:
        return None
    p = strip_dir_for(shortcode) / f"{int(t):03d}.jpg"
    return p if p.exists() else None


def strip_is_complete(shortcode: str, duration: float) -> bool:
    """One file per whole second, allowing one for the tail's rounding.

    This is the predicate `prune --videos` trusts before deleting a video,
    so it is deliberately about files on disk rather than a database flag.
    """
    d = strip_dir_for(shortcode)
    if not d.is_dir():
        return False
    try:
        want = max(int(float(duration or 0)) - 1, 1)
    except (TypeError, ValueError):
        return False
    return sum(1 for _ in d.glob("*.jpg")) >= want


def build_strip(video: Path, shortcode: str) -> int:
    """One frame per second at the video's own size. Returns the file count.

    This is the archive that replaces the video, so it is written at full
    resolution: measured at ~27 KB a frame, ~2.4 MB for an 88s reel, against
    19 MB of mp4 for the same one. About a quarter of the disk, and unlike
    the video it is what every later feature actually reads.
    """
    d = strip_dir_for(shortcode)
    d.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", str(video), "-vf", "fps=1", "-q:v", "5",
         "-start_number", "0", str(d / "%03d.jpg")],
        capture_output=True, timeout=600,
    )
    n = sum(1 for _ in d.glob("*.jpg"))
    if proc.returncode != 0 and not n:
        raise RuntimeError((proc.stderr or b"")[-500:].decode("utf-8", "replace"))
    return n


def model_frames(video: Path, times: list[int]) -> list[tuple[int, bytes]]:
    """Downscaled JPEG bytes for each timestamp the model will see.

    Cut from the video in one pass rather than read back from the strip and
    re-encoded: the strip is the archive and is never modified here.
    """
    if not times:
        return []
    stride = times[1] - times[0] if len(times) > 1 else 1
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video),
         "-vf", f"fps=1/{max(stride, 1)},scale=-2:{MODEL_FRAME_HEIGHT}",
         "-q:v", "6", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
        capture_output=True, timeout=600,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    # image2pipe concatenates JPEGs; split on the SOI/EOI markers.
    blobs, data = [], proc.stdout
    start = data.find(b"\xff\xd8")
    while start != -1:
        end = data.find(b"\xff\xd9", start)
        if end == -1:
            break
        blobs.append(data[start:end + 2])
        start = data.find(b"\xff\xd8", end)
    return list(zip(times, blobs))

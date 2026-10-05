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

from . import usage

# Sonnet 5, chosen for cost after the ten-reel comparison (test_runs/).
# On the current prompt it publishes the same number of frames as Opus 5 at
# FRAME_MIN and its median confidence is a shade higher. Judged by eye over
# eight disagreements it lost five, won two and tied one: it is comparable on
# ordinary dishes and wanders on the hard ones, where it drifts back to the
# wide "prep" shots the prompt was tuned away from. About $63 for the corpus
# against $168.
#
# This is not a one-way door. The frames pass rebuilds the model's input from
# the 1 fps archive strip (see strip_model_frames), so a rerun on a different
# model works even after `prune --videos` has deleted every original.
DEFAULT_MODEL = "claude-sonnet-5"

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


def _downscale(src: Path) -> bytes | None:
    """One archived frame at the size the model reads."""
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(src), "-vf",
         f"scale=-2:{MODEL_FRAME_HEIGHT}", "-q:v", "6",
         "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
        capture_output=True, timeout=60)
    return proc.stdout if proc.returncode == 0 and proc.stdout else None


def strip_model_frames(shortcode: str, times: list[int]) -> list[tuple[int, bytes]]:
    """The model's frames rebuilt from the archive strip.

    This is what makes the frames pass repeatable after `prune --videos`.
    The strip holds every second at the video's own resolution, so a rerun
    on a different model reads exactly what the first run read -- without it
    the choice of model would be frozen the moment the videos are deleted.
    """
    out = []
    for t in times:
        src = strip_frame(shortcode, t)
        if src is None:
            continue
        blob = _downscale(src)
        if blob:
            out.append((t, blob))
    return out


def model_frames(video: Path | None, times: list[int],
                 shortcode: str | None = None) -> list[tuple[int, bytes]]:
    """Downscaled JPEG bytes for each timestamp the model will see.

    Cut from the video in one pass when there is a video, because one ffmpeg
    call beats sixty. Falls back to the archive strip when the video is gone,
    which is the state every reel ends up in.
    """
    if not times:
        return []
    if video is None or not video.exists():
        return strip_model_frames(shortcode, times) if shortcode else []
    stride = times[1] - times[0] if len(times) > 1 else 1
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video),
         "-vf", f"fps=1/{max(stride, 1)},scale=-2:{MODEL_FRAME_HEIGHT}",
         "-q:v", "6", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
        capture_output=True, timeout=600,
    )
    if proc.returncode != 0 or not proc.stdout:
        return strip_model_frames(shortcode, times) if shortcode else []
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


REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "picks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "dish": {"type": "string"},
                    "t": {"type": "integer"},
                    "confidence": {"type": "number"},
                    "shown": {"type": "boolean"},
                    "why": {"type": "string"},
                },
                "required": ["dish", "t", "confidence", "shown", "why"],
                "additionalProperties": False,
            },
        },
        "hero": {
            "type": "object",
            "properties": {"t": {"type": "integer"},
                           "confidence": {"type": "number"}},
            "required": ["t", "confidence"],
            "additionalProperties": False,
        },
        "venue": {
            "type": "object",
            "properties": {"t": {"type": "integer"},
                           "confidence": {"type": "number"},
                           "shown": {"type": "boolean"}},
            "required": ["t", "confidence", "shown"],
            "additionalProperties": False,
        },
    },
    "required": ["picks", "hero", "venue"],
    "additionalProperties": False,
}

SYSTEM = """You pick the single best still frame for each dish in a food
reel. You get the caption, a transcript with timestamps, the list of dishes
already extracted from this reel, and frames sampled across it. Each frame
is labelled with its timestamp in seconds ("t=12s") in the text immediately
before it.

These frames become the photo a hungry person sees next to a dish name in an
app. Judge them the way that person would: the best frame is the one that
makes them want to eat this, and that still lets them tell what the dish is.
It is NOT a product-catalogue photo. This is social food video, and the life
in it is most of the appeal.

For each dish in the list, return the timestamp of the frame that best sells
THAT dish.

- The dish must be a MAIN SUBJECT of the frame. This photo is shown at
  thumbnail size beside the dish's name, so if someone squinting at a
  postage stamp could not tell what they are looking at, it is the wrong
  frame. Prefer a closer frame of the dish over a wider one that merely
  contains it.
- People are good, when they are PRESENTING the dish: holding it up to
  camera, biting into it, lifting a spoonful, pulling it apart, being handed
  it. That reads as appetite and it makes the dish bigger in frame, not
  smaller. Prefer it over the same dish sitting alone on a table.
- A person merely being in shot is NOT a reason to pick a frame. If the
  dish has shrunk to something incidental at the edge of a wide table or
  restaurant scene, that frame is worse than a plain close-up of the dish,
  however lively it looks. Presenting good, present neutral.
- Other food in the frame is fine, and often better -- a full table says the
  place has range. What matters is that the dish you were asked about is
  still the thing the eye lands on, not that it is the only thing there.
- On-screen text is part of this medium. A frame with the creator's caption
  or the restaurant name across it is fine, and sometimes better. Reject it
  only when the text actually covers the food.
- Reject a frame only for real faults: the dish is not visible or not
  identifiable, or the frame is a smear of motion blur, or it is a
  transition, a black frame, or a shot of the storefront rather than food.
- A storefront, a sign or an empty dining room is NEVER a dish frame. If the
  only frames showing this dish are like that, say shown: false instead.
- Set shown to false when the dish never actually appears on screen -- it was
  only spoken about or listed in the caption. That is a common and correct
  answer. Never guess a frame for a dish you cannot see; a wrong picture is
  worse than none.
- When two dishes in the reel look alike, use the transcript timing to tell
  them apart: the creator usually names or describes a dish within a few
  seconds of showing it. The frame does not have to be at the exact moment
  they say the name.
- confidence is 0 to 1: how sure you are that the frame you picked shows
  this specific dish and not a different one, clearly enough to recognise
  small. Be strict about identity. Do not lower it because people or other
  dishes are in shot -- that is not a fault.
- why is one short line saying what is in the frame you picked.

Also return two whole-reel frames:

- hero: the single frame that best sells the food in this reel -- the one you
  would put at the top of the page, whichever dish it is.
- venue: the frame that best shows the place itself -- a storefront, a sign,
  the dining room, the counter. Set shown to false when the reel never shows
  the place, which is common for a reel shot entirely at the table.

Every timestamp you return must be one of the labelled timestamps you were
shown. Return one picks entry per dish in the list, in the order given."""


def model_id(override: str | None = None) -> str:
    return override or os.environ.get("FRAMES_MODEL") or DEFAULT_MODEL


def build_content(caption, segments, dishes, frames_bytes) -> list[dict]:
    """The user-turn content: context first, then label/image pairs.

    The label goes in its own text block immediately before its image, which
    is how the model can name a timestamp back to us at all.
    """
    dish_lines = "\n".join(
        f"- {d['name']}" + (f' -- creator said: "{d["quote"]}"' if d.get("quote") else "")
        for d in dishes)
    content = [{"type": "text", "text": (
        f"CAPTION:\n{caption or '(no caption)'}\n\n"
        f"TRANSCRIPT (seconds):\n{segment_lines(segments) or '(no transcript)'}\n\n"
        f"DISHES TO FIND:\n{dish_lines or '(none)'}"
    )}]
    for t, jpg in frames_bytes:
        content.append({"type": "text", "text": f"t={int(t)}s"})
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/jpeg",
            "data": base64.standard_b64encode(jpg).decode()}})
    return content


def pick_params(caption, segments, dishes, frames_bytes, model: str | None = None) -> dict:
    """The request for one reel -- shared by pick() and the Batch API path
    (cli.cmd_frames --batch), so both ask exactly the same thing.

    No thinking parameter on purpose: omitting it runs adaptive thinking on
    Sonnet 5 and Opus 5 and none on Haiku 4.5, so one code path serves all
    three models in the comparison.
    """
    return dict(
        model=model_id(model),
        # Generous because thinking counts against this ceiling on the models
        # that think: Sonnet 5 truncated an 11-dish reel at 4000. We are only
        # billed for what is generated, so the headroom is free.
        max_tokens=16000,
        system=SYSTEM,
        messages=[{"role": "user",
                   "content": build_content(caption, segments, dishes, frames_bytes)}],
        output_config={"format": {"type": "json_schema", "schema": REPLY_SCHEMA}},
    )


def finish(message) -> tuple[dict, str]:
    """(parsed reply, raw text) from a response message, direct or batched."""
    if message.stop_reason == "refusal":
        raise RuntimeError("model declined this reel (%s)" % getattr(
            getattr(message, "stop_details", None), "category", "unknown"))
    if message.stop_reason == "max_tokens":
        raise RuntimeError("model response truncated at max_tokens")
    raw = next(b.text for b in message.content if b.type == "text")
    return json.loads(raw), raw


def pick(caption, segments, dishes, frames_bytes,
         model: str | None = None, log_ref: str | None = None) -> tuple[dict, str]:
    """One vision call, now. Returns (parsed reply, raw text)."""
    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from env
    resp = client.messages.create(**pick_params(caption, segments, dishes, frames_bytes, model))
    usage.record("frames", resp.model, resp.usage, ref=log_ref)
    return finish(resp)


# The content types the site publishes (cli.DEFAULT_TYPES). Only these need a
# model call; everything else still gets a strip and a transcript, because
# the video is about to be deleted either way.
PUBLISHED_TYPES = ("restaurant_review", "fast_food", "grocery_find")


def store_frame(shortcode: str, t, name: str) -> str | None:
    """Copy one archived frame to the publishable frames tree.

    A copy, not a re-encode: the strip is already at the video's own
    resolution and quality, and re-encoding a JPEG only loses detail.
    Returns the key relative to FRAMES_DIR, or None if the frame is missing.
    """
    src = strip_frame(shortcode, t)
    if src is None:
        return None
    dest = FRAMES_DIR / shortcode / f"{name}.jpg"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(src.read_bytes())
    return f"{shortcode}/{name}.jpg"

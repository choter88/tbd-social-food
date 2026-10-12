"""Stage 4: a frame per dish, read from the stored video -- and the archive
that lets the video be deleted.

  video -> transcript with timestamps       posts.segments
        -> a frame per dish + hero + venue  media/frames/<shortcode>/<slug>.jpg
        -> the archive, with --archive      media/archive/<shortcode>.mp4

The dish frames are what the site shows beside each dish. The archive is
what makes deleting the video safe: every second of the reel as one frame
(HEVC, at the video's own 800px) and its audio (AAC, 32 kbps mono). Every
stage that reads a video -- this pass, transcription, re-extraction --
reads the archive once the video is gone, so a different model, prompt or
whisper can always be run again.

Measured 2026-10-10 on 30 published reels: the archive is ~29% of the
video's size (24% picture, 5% audio) at the same fidelity as the per-second
JPEGs it replaces (SSIM 0.964 against the original frame, vs 0.963 for JPEG
at q5), which took 48%. Two frames a second would be 60% as HEVC and 95% as
JPEG -- most of the space deleting the video was meant to free.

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
import tempfile
from pathlib import Path

import anthropic

from . import usage
from .discover import FALLBACK_BETA

# Sonnet 5.5 at effort medium, from the 2026-10-10 comparison: the ten
# reels in test_runs/ten.txt (56 dishes, the long dish-heavy ones), run
# through this code on Haiku 5.5, Sonnet 5.5 and Opus 5.5, every disputed
# pick judged by eye.
#
#   per reel, Batch API   Haiku 5.5 $0.0007   Sonnet 5.5 $0.0094   Opus 5.5 low $0.018
#   corpus (17k reels)    ~$8                 ~$95                 ~$190
#
# Opus made no wrong picks and the tightest close-ups. Sonnet matched it on
# nearly every dish, framed two better, and published one bad frame (a menu
# poster as the "Biscoff Latte"). Haiku is unusable here despite the price:
# it describes the right image and returns the NEIGHBOURING timestamp (the
# popcorn chicken at t=33 answered as t=36, a car interior), so its picks
# store the wrong moment -- and the timestamp is the whole answer. Sonnet 5.5
# at high effort agreed with medium on 94% of frames for the same price.
#
# An earlier comparison (Sonnet 5 vs Opus 5, 2026-09) was made while the
# model's frames were misaligned with the stored ones (see _seconds), so
# its verdict that Sonnet "wanders on the hard ones" is not evidence.
#
# This is not a one-way door. The frames pass reads the video, or the
# archive once the video is gone, and both hold every second the model saw,
# so a rerun on a different model works at any time:
# --model claude-opus-5-5 --effort low.
DEFAULT_MODEL = "claude-sonnet-5-5"

# Where the two kinds of output live. Both are overridable so a model
# comparison can give each run its own frames directory.
ARCHIVE_DIR = Path(os.environ.get("ARCHIVE_DIR", "media/archive"))
FRAMES_DIR = Path(os.environ.get("FRAMES_DIR", "media/frames"))

# ponytail: two thresholds, deliberately different. STORE_MIN decides whether
# a JPEG is written at all (cheap to keep, impossible to recover once the
# videos are gone, so it is generous). FRAME_MIN in the site repo's
# export_db.py decides whether a stored frame is PUBLISHED, and that one is
# tuned by republishing, never by re-running this pass.
STORE_MIN = 0.4

# How hard the model thinks (output_config.effort). Set explicitly: the 5.5
# models disagree on the default (Haiku 5.5 and Opus 5.5 medium, Sonnet 5.5
# high), and thinking is most of what a frames call is billed for.
# FRAMES_EFFORT overrides it.
DEFAULT_EFFORT = "medium"

# The model reads downscaled frames: 400px tall is ~120 vision tokens a
# frame and still readable for "which dish is this". The stored frame is cut
# at full size instead, so nothing the page shows is downscaled.
MODEL_FRAME_HEIGHT = 400
# Every second, up to three minutes (the corpus p90 is 101 s); longer reels
# get a stride that keeps them at this many. Measured 2026-10-10 on the ten
# comparison reels against the old every-2-3-seconds sampling: of 56 dishes,
# 23 got a different frame, ~12 better and 3 worse -- it catches the one- and
# two-second close-ups the sparser sampling skipped, and corrected a wrong
# dish both sparse runs had picked. It doubles a reel's input tokens (~$165
# for the map on Sonnet 5.5 against ~$95). One request carried 360 frames
# (5 MB) without complaint.
MAX_MODEL_FRAMES = 180


def model_times(duration: float) -> list[int]:
    """Whole seconds to show the model, at most MAX_MODEL_FRAMES of them.

    Whole seconds on purpose: the archive is 1 fps, so every timestamp the
    model can name is a frame the archive keeps, and a later rerun from the
    archive sees exactly what this one saw.
    """
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 1:
        return [0]
    last = max(int(duration - 0.5), 0)
    stride = max(1, math.ceil(duration / MAX_MODEL_FRAMES))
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
    timestamp is snapped to a second the model was shown, confidence is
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


# x265 constant-quality factor for the archive's picture. 32 matches the
# fidelity of per-second JPEGs at q5 (above) at half their size; 26 is
# visibly better (SSIM 0.981) and costs nearly as much as the JPEGs.
ARCHIVE_CRF = 32


def archive_path(shortcode: str) -> Path:
    return ARCHIVE_DIR / f"{shortcode}.mp4"


def probe(path: Path) -> dict:
    """{"frames": video frame count, "audio": has an audio stream}, read
    from the file itself. Zero frames when ffprobe cannot read it."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-count_packets", "-show_entries",
         "stream=codec_type,nb_read_packets", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=120)
    try:
        streams = json.loads(proc.stdout or "{}").get("streams") or []
    except ValueError:
        streams = []
    video = [s for s in streams if s.get("codec_type") == "video"]
    return {"frames": int(video[0].get("nb_read_packets") or 0) if video else 0,
            "audio": any(s.get("codec_type") == "audio" for s in streams)}


def _wanted_frames(duration) -> int | None:
    try:
        return max(int(float(duration or 0)) - 1, 1)
    except (TypeError, ValueError):
        return None


def archive_is_complete(shortcode: str, duration: float, verify: bool = False) -> bool:
    """Whether the archive can stand in for the video.

    build_archive writes beside the destination and renames only after
    checking the result, so an archive at its final path was complete when
    written -- cheap to ask, and frames_todo asks it of every reel. `verify`
    reads the file again (one frame per whole second, less one for the
    tail's rounding): prune --videos asks that, right before deleting the
    video, because there it is the last word.
    """
    p = archive_path(shortcode)
    if not p.exists() or not p.stat().st_size:
        return False
    if not verify:
        return True
    want = _wanted_frames(duration)
    return want is not None and probe(p)["frames"] >= want


def archive_source(shortcode: str) -> Path | None:
    """The archive, if one exists -- what to read when the video is gone."""
    p = archive_path(shortcode)
    return p if p.exists() and p.stat().st_size else None


def build_archive(video: Path, shortcode: str, duration: float) -> int:
    """Write the archive for this reel and return its frame count.

    Checked before it is put in place: a frame for every whole second
    (less one for the tail), and an audio stream whenever the video has one
    -- re-transcription reads it. A failed or short archive raises and
    leaves nothing at the final path.
    """
    dest = archive_path(shortcode)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.stem + ".tmp.mp4")
    try:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(video),
             "-map", "0:v:0", "-map", "0:a:0?", "-vf", "fps=1",
             "-c:v", "libx265", "-crf", str(ARCHIVE_CRF), "-preset", "medium",
             "-tag:v", "hvc1", "-x265-params", "log-level=error",
             "-c:a", "aac", "-b:a", "32k", "-ac", "1",
             "-movflags", "+faststart", str(tmp)],
            capture_output=True, timeout=1200)
        if proc.returncode != 0 or not tmp.exists():
            raise RuntimeError((proc.stderr or b"")[-400:].decode("utf-8", "replace")
                               or "ffmpeg wrote nothing")
        got, src = probe(tmp), probe(video)
        want = _wanted_frames(duration)
        if want is None or got["frames"] < want:
            raise RuntimeError(f"archive has {got['frames']} frames, want {want}")
        if src["audio"] and not got["audio"]:
            raise RuntimeError("archive lost the audio track")
        tmp.replace(dest)
        return got["frames"]
    finally:
        tmp.unlink(missing_ok=True)


def _seconds(video: Path, select: str, quality: int, scale: str = "") -> dict[int, bytes]:
    """{second: JPEG bytes} for the whole seconds `select` keeps, in one
    decode of the video.

    "Second t" means one thing everywhere -- here, in the archive and in the
    stored frame: the frame fps=1 puts in slot t. The archive keeps exactly
    those frames, so reading it gives the same seconds as reading the video. Each file is named
    by that slot (-frame_pts), so nothing depends on counting frames as they
    come out. model_frames used to sample with fps=1/stride, which takes the
    frame nearest each slot anywhere within +/- stride/2 seconds, then zip
    the output with the timestamps: the model's "t=72s" was up to 1.5 s from
    second 72 (5 s on a long reel), and a pick stored the wrong moment --
    on a fast-cut reel, the previous dish (2026-10-10, DbtM8LBqb3J).
    """
    vf = f"fps=1,select='{select}'" + (f",{scale}" if scale else "")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(video), "-vf", vf, "-fps_mode", "vfr",
             "-q:v", str(quality), "-f", "image2", "-frame_pts", "1",
             str(Path(tmp) / "%d.jpg")],
            capture_output=True, timeout=600)
        return {int(p.stem): p.read_bytes() for p in Path(tmp).glob("*.jpg")
                if p.stem.isdigit() and p.stat().st_size}


def cut_seconds(video: Path, seconds) -> dict[int, bytes]:
    """Full-size frames for these whole seconds -- the stored frames -- from
    the video, or from the archive once the video is gone."""
    wanted = sorted({int(t) for t in seconds if t is not None})
    if not wanted or video is None or not Path(video).exists():
        return {}
    return _seconds(Path(video), "+".join(f"eq(t\\,{t})" for t in wanted), 5)


def model_frames(video: Path | None, times: list[int]) -> list[tuple[int, bytes]]:
    """Downscaled JPEG bytes for each timestamp the model will see, cut in
    one pass from the video -- or from the archive, which keeps the same
    seconds, once the video is gone."""
    if not times or video is None or not Path(video).exists():
        return []
    stride = max(times[1] - times[0] if len(times) > 1 else 1, 1)
    got = _seconds(Path(video), f"not(mod(t\\,{stride}))", 6, f"scale=-2:{MODEL_FRAME_HEIGHT}")
    return [(t, got[t]) for t in times if t in got]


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


def effort_level(override: str | None = None) -> str:
    return override or os.environ.get("FRAMES_EFFORT") or DEFAULT_EFFORT


def pick_params(caption, segments, dishes, frames_bytes, model: str | None = None,
                *, effort: str | None = None, cache_ttl: str | None = None) -> dict:
    """The request for one reel -- shared by pick() and the Batch API path
    (cli.cmd_frames), so both ask exactly the same thing.

    The system prompt carries the one cache breakpoint. It and the output
    schema are the only bytes every reel shares (~1.1k tokens, over the 5.5
    models' 512-token minimum; under Sonnet 5's 1024, where a marker was a
    silent no-op). Everything after it -- caption, transcript, dishes,
    frames -- is unique to the reel, so a breakpoint there, or top-level
    automatic caching, would pay the write premium on bytes never read
    again. cache_ttl "1h" is for batches, whose requests run in no fixed
    order over more than five minutes; direct calls follow one another
    within seconds and keep the 5-minute entry warm.

    No thinking parameter: every current model runs adaptive thinking when
    it is omitted, and `effort` is the lever.
    """
    cache = {"type": "ephemeral"}
    if cache_ttl:
        cache["ttl"] = cache_ttl
    return dict(
        model=model_id(model),
        # Generous because thinking counts against this ceiling on the models
        # that think: Sonnet 5 truncated an 11-dish reel at 4000. We are only
        # billed for what is generated, so the headroom is free.
        max_tokens=16000,
        system=[{"type": "text", "text": SYSTEM, "cache_control": cache}],
        messages=[{"role": "user",
                   "content": build_content(caption, segments, dishes, frames_bytes)}],
        output_config={"format": {"type": "json_schema", "schema": REPLY_SCHEMA},
                       "effort": effort_level(effort)},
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
         model: str | None = None, log_ref: str | None = None,
         effort: str | None = None) -> tuple[dict, str]:
    """One vision call, now. Returns (parsed reply, raw text)."""
    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from env
    params = pick_params(caption, segments, dishes, frames_bytes, model, effort=effort)
    # On a refusal the API re-runs the request on the model recommended for
    # that category, inside the same call. Direct calls only: the Batch API
    # rejects the parameter, and Haiku 5.5 has no server-side fallback.
    if "haiku" in params["model"]:
        resp = client.messages.create(**params)
    else:
        resp = client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **params)
    usage.record("frames", resp.model, resp.usage, ref=log_ref)
    return finish(resp)


# The content types the site publishes (cli.DEFAULT_TYPES). Only these need a
# model call; everything else still gets a transcript (and, with --archive,
# its archive), because the video may be deleted either way.
PUBLISHED_TYPES = ("restaurant_review", "fast_food", "grocery_find")


def store_frame(shortcode: str, t, name: str, cut: dict | None = None) -> str | None:
    """One picked frame into the publishable frames tree, from `cut` --
    this reel's frames already cut by cut_seconds, one decode for all of its
    picks. Written beside the destination and renamed into place, so a
    missing frame never truncates one an earlier run stored. Returns the key
    relative to FRAMES_DIR, or None when there is nothing to store.
    """
    blob = (cut or {}).get(int(t)) if t is not None else None
    if not blob:
        return None
    dest = FRAMES_DIR / shortcode / f"{name}.jpg"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(blob)
    tmp.replace(dest)
    return f"{shortcode}/{name}.jpg"

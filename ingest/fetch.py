"""Stage 1: download one reel (video + audio) and derive what later stages need.

The download is the browser's, not Python's: reelpage.fetch_reel loads the
reel page in a never-logged-in Chromium profile and pulls the MP4 from
inside it. ffmpeg then produces two derived inputs: a 16 kHz mono WAV for
whisper, and (at extraction time) a handful of downscaled frames so Claude
can read on-screen text -- restaurant names are often shown only as a video
overlay, never spoken or captioned.
"""

import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import reelpage

MEDIA_DIR = Path("media")

# Standard reel URL forms: /reel/<code>/, /reels/<code>/, /p/<code>/
_SHORTCODE_RE = re.compile(r"instagram\.com/(?:reel|reels|p)/([A-Za-z0-9_-]+)")


_B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def media_pk(shortcode: str | None) -> int:
    """The numeric media id a shortcode encodes (base 64, most significant
    first); 0 for none. Ids grow with time, so this orders reels by when
    they were posted without fetching them. A private post's code is the id
    plus 28 more characters, which are dropped."""
    if not shortcode:
        return 0
    if len(shortcode) > 28:
        shortcode = shortcode[:-28]
    n = 0
    for ch in shortcode:
        i = _B64.find(ch)
        if i < 0:
            return 0
        n = n * 64 + i
    return n


# Instagram media ids keep milliseconds since this moment (2011-08-24) in
# their high bits -- the rest is a shard and a sequence number.
_IG_EPOCH_MS = 1314220021721


def posted_at(shortcode: str | None) -> datetime | None:
    """When a reel was posted, from its shortcode alone (UTC), or None.
    Checked against real reels to the day."""
    pk = media_pk(shortcode)
    if not pk:
        return None
    return datetime.fromtimestamp(((pk >> 23) + _IG_EPOCH_MS) / 1000, timezone.utc)


def parse_shortcode(url: str) -> str | None:
    """Shortcode from the URL without a network call — used for the batch
    skip-if-already-ingested check. Returns None for nonstandard URLs
    (e.g. /share/ links); those still work, yt-dlp resolves them at fetch
    time and we use the id from the metadata instead."""
    m = _SHORTCODE_RE.search(url)
    return m.group(1) if m else None


# What a download leaves that is a video. Everything else beside them is a
# leftover -- a .wav or a whisper .json from an interrupted run, an old
# audio-only .m4a, a download's .part -- and must never be handed to ffmpeg
# as the reel.
VIDEO_SUFFIXES = (".mp4", ".webm", ".mkv", ".mov")


def video_path(shortcode: str) -> Path | None:
    """The downloaded video for a shortcode, if it's on disk: exactly
    <shortcode><suffix>. Not a glob -- that also matched the
    <shortcode>.shrunk.mp4 a shrink writes and renames over the video."""
    for suffix in VIDEO_SUFFIXES:
        p = MEDIA_DIR / f"{shortcode}{suffix}"
        if p.exists():
            return p
    return None


def video_files() -> dict[str, Path]:
    """Every video on disk by shortcode, from one directory listing.

    video_path() globs the media directory, which is a listing of ~30k
    names each time; asking it once per reel across the corpus is hundreds
    of millions of names read to answer one question per reel.
    """
    try:
        names = os.listdir(MEDIA_DIR)
    except FileNotFoundError:
        return {}
    # one dot only: <shortcode>.mp4, never a shrink's <shortcode>.shrunk.mp4
    return {n.split(".", 1)[0]: MEDIA_DIR / n for n in names
            if n.count(".") == 1 and not n.startswith(".")
            and Path(n).suffix in VIDEO_SUFFIXES}


def video_shortcodes() -> set[str]:
    """Every shortcode with a video on disk (see video_files)."""
    return set(video_files())


def download(url: str, page) -> tuple[dict, Path]:
    """The browser half: load the reel page through `page` (see
    reelpage.anon_page) and write the MP4 to media/. Returns (post object,
    video path). Raises Blocked or ReelUnavailable from reelpage."""
    MEDIA_DIR.mkdir(exist_ok=True)
    post, data = reelpage.fetch_reel(page, url)
    src = MEDIA_DIR / f"{post['code']}.mp4"
    src.write_bytes(data)
    return post, src


def prepare(post: dict, src: Path) -> tuple[dict, Path, Path | None]:
    """The local half: shrink the video, read its duration, and derive the
    WAV whisper needs. Touches nothing but ffmpeg, so it can run off the
    browser's thread. Returns (metadata, video path, WAV path or None for a
    silent reel)."""
    src = shrink(src)
    meta = reelpage.to_meta(post, duration_of(src))

    # Some reels genuinely have no audio track -- Instagram strips it from
    # posts that get copyright claims, which mostly bites older ones. That is
    # not a failure: the caption and on-screen text still carry the
    # restaurant name, and frames are read regardless. Returning wav=None
    # lets the caller skip transcription instead of losing the whole post to
    # an ffmpeg error about an output with no streams.
    if not has_audio(src):
        return meta, src, None

    wav = MEDIA_DIR / f"{post['code']}.wav"
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", str(src),
         "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
        capture_output=True,
    )
    if proc.returncode != 0:
        # last part of stderr is where ffmpeg puts the actual error
        raise RuntimeError(f"ffmpeg failed: {proc.stderr.decode(errors='replace')[-500:]}")
    return meta, src, wav


def fetch(url: str, page) -> tuple[dict, Path, Path | None]:
    """Both halves in sequence: download, then prepare."""
    return prepare(*download(url, page))


def duration_of(video: Path) -> float | None:
    """Seconds, from ffprobe; None if it can't tell. The page no longer
    says (yt-dlp used to), and sample_frames needs it."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(video)],
        capture_output=True, timeout=30,
    )
    try:
        return float(proc.stdout.decode().strip())
    except ValueError:
        return None


# What sample_frames() downscales to anyway, so storing more is keeping
# detail nothing ever reads.
STORE_HEIGHT = 800


def shrink(video: Path) -> Path:
    """Re-encode to STORE_HEIGHT and replace the original in place.

    Extraction never sees the video -- it sees frames already scaled to 800px
    -- so the extra pixels are pure disk cost. Measured on a 1080x1920 reel:
    19.9 MB -> 5.4 MB, about 2s of CPU against the ~90s the reel already
    costs. Resolution is the dial that matters here; dropping 30fps to 10fps
    saves only 19%, because near-identical intermediate frames are what a
    codec already stores almost for free.

    Keeping a (smaller) video rather than only the frames preserves
    re-sampling: a future change to the frame strategy, or grabbing a still
    at a specific spoken moment, still works.

    Returns the original untouched if the re-encode fails or would not help
    -- a bigger file is a bad trade, and a broken one is worse.
    """
    if video.suffix.lower() != ".mp4":
        return video
    if height_of(video) <= STORE_HEIGHT:
        return video          # already small enough; re-encoding would only lose quality
    out = video.with_suffix(".shrunk.mp4")
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", str(video), "-vf", f"scale=-2:{STORE_HEIGHT}",
         "-c:v", "libx264", "-crf", "28", "-preset", "veryfast",
         "-c:a", "copy", str(out)],
        capture_output=True, timeout=600,
    )
    if proc.returncode != 0 or not out.exists() or not out.stat().st_size:
        out.unlink(missing_ok=True)
        return video
    if out.stat().st_size >= video.stat().st_size:
        out.unlink(missing_ok=True)   # no saving to be had
        return video
    out.replace(video)                # atomic on the same filesystem
    return video


def height_of(video: Path) -> int:
    """Pixel height, or 0 if ffprobe can't tell us."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
         "stream=height", "-of", "csv=p=0", str(video)],
        capture_output=True, timeout=30,
    )
    return parse_height(proc.stdout.decode())


def parse_height(out: str) -> int:
    """ffprobe's height (csv=p=0) as an int, or 0 if it is not one.

    A stream carrying side data -- iPhone HDR uploads -- prints "1920," and
    int() of that raised, which read as 0, "already small": 434 videos
    (11 GB) stayed at 1080p through every nightly shrink.
    """
    first = (out.strip().split("\n") or [""])[0]
    try:
        return int(first.split(",")[0].strip())
    except ValueError:
        return 0


def has_audio(video: Path) -> bool:
    """Does this file contain an audio stream at all?"""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(video)],
        capture_output=True, timeout=30,
    )
    return bool(proc.stdout.strip())


def frame_times(duration: float) -> list[float]:
    """Timestamps to sample for on-screen text. Overlays (restaurant name,
    address) usually sit near the start or the end, but every creator does
    it differently — so cover both ends densely plus a sparse mid sweep."""
    if duration <= 1:
        return [0.0]
    end = duration - 0.5
    times = {1.0, min(3.0, end), max(end - 3.0, 1.0), end}
    t = 8.0
    while t < duration - 8 and len(times) < 14:
        times.add(t)
        t += 15.0
    return sorted(times)


def sample_frames(video: Path, duration: float, height: int = 800) -> list[bytes]:
    """JPEG bytes for each sampled timestamp, downscaled to `height` px tall
    (800 by default — plenty for reading overlay text at a fraction of the
    vision-token cost of full-resolution frames; the eval harness passes
    other heights to measure that tradeoff). Unreadable frames are skipped,
    not fatal."""
    frames = []
    for t in frame_times(duration):
        proc = subprocess.run(
            ["ffmpeg", "-ss", f"{t:.1f}", "-i", str(video), "-frames:v", "1",
             "-vf", f"scale=-2:{height}", "-q:v", "5",
             "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
            capture_output=True, timeout=60,
        )
        if proc.returncode == 0 and proc.stdout:
            frames.append(proc.stdout)
    return frames

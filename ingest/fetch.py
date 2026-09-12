"""Stage 1: download one reel (video + audio) and derive what later stages need.

Uses yt-dlp with cookies read straight from your browser (no cookies file on
disk). ffmpeg then produces two derived inputs: a 16 kHz mono WAV for
whisper, and (at extraction time) a handful of downscaled frames so Claude
can read on-screen text — restaurant names are often shown only as a video
overlay, never spoken or captioned.
"""

import functools
import platform
import re
import subprocess
from pathlib import Path

from yt_dlp import YoutubeDL

# TLS impersonation. Without it yt-dlp makes a plainly-Python request: its
# handshake fingerprint says "not a browser" no matter whose cookies it
# carries. The backend is curl_cffi, which is optional and version-pinned by
# yt-dlp (0.10.x-0.15.x), so this stays a soft dependency -- the mini pulls
# this code before it has the package, and a missing backend must not turn
# every fetch into an error.
try:
    from yt_dlp.networking import _curlcffi as _  # noqa: F401  (raises if unusable)
    from yt_dlp.networking.impersonate import ImpersonateTarget
    CAN_IMPERSONATE = True
except ImportError:
    CAN_IMPERSONATE = False

# Keyed off the cookie source's name on purpose: handing over Safari's
# cookies inside Chrome's handshake is itself a mismatch worth avoiding.
# Anything else (brave, chromium, ...) simply doesn't impersonate.
IMPERSONATE_BROWSERS = {"safari", "chrome", "firefox", "edge"}


@functools.lru_cache(maxsize=4)
def impersonate_target(browser: str):
    """Newest build of `browser` that matches this machine, or None.

    Left to itself yt-dlp takes the FIRST target matching a spec, which for
    "safari" is an iPhone and for "safari on macos" is Safari 15 on macOS 11
    -- both contradict the cookies and the User-Agent riding along with them,
    which is the opposite of the point. Narrow to the running macOS and take
    the highest version, falling back if curl_cffi has nothing that close.
    """
    if not CAN_IMPERSONATE or browser not in IMPERSONATE_BROWSERS:
        return None
    # Empty on some machines (the mini reports no version at all), so it is
    # a preference, never a requirement.
    major = platform.mac_ver()[0].split(".")[0] or None
    avail = [t for t, _ in YoutubeDL({"quiet": True})._get_available_impersonate_targets()]
    for spec in (ImpersonateTarget(browser, os="macos", os_version=major),
                 ImpersonateTarget(browser, os="macos"),
                 ImpersonateTarget(browser)):
        hits = [t for t in avail if spec in t]
        if hits:
            return max(hits, key=lambda t: [int(n) for n in re.findall(r"\d+", t.version or "0")])
    return None

MEDIA_DIR = Path("media")

# Standard reel URL forms: /reel/<code>/, /reels/<code>/, /p/<code>/
_SHORTCODE_RE = re.compile(r"instagram\.com/(?:reel|reels|p)/([A-Za-z0-9_-]+)")


def parse_shortcode(url: str) -> str | None:
    """Shortcode from the URL without a network call — used for the batch
    skip-if-already-ingested check. Returns None for nonstandard URLs
    (e.g. /share/ links); those still work, yt-dlp resolves them at fetch
    time and we use the id from the metadata instead."""
    m = _SHORTCODE_RE.search(url)
    return m.group(1) if m else None


def video_path(shortcode: str) -> Path | None:
    """The downloaded video for a shortcode, if it's on disk. Skips the
    derived .wav and any .m4a left over from the old audio-only fetches."""
    for p in MEDIA_DIR.glob(f"{shortcode}.*"):
        if p.suffix not in (".wav", ".m4a"):
            return p
    return None


def fetch(url: str, browser: str) -> tuple[dict, Path, Path]:
    """Download one reel. Returns (metadata as fetched, video path, WAV path)."""
    MEDIA_DIR.mkdir(exist_ok=True)
    opts = {
        # Best video+audio, merged into one mp4 if Instagram serves them
        # separately. We keep the video because extraction reads on-screen
        # text from sampled frames.
        "format": "bv*+ba/b",
        # Ask for something close to STORE_HEIGHT rather than 1080p. Frames
        # are downscaled to 800px for extraction anyway, so a bigger source
        # only costs bandwidth, disk, and a re-encode. format_sort prefers
        # the CLOSEST available resolution rather than requiring a match, so
        # a creator who only publishes 1080p still works -- shrink() then
        # handles it, as it did for everything before this.
        "format_sort": [f"res:{STORE_HEIGHT}"],
        "merge_output_format": "mp4",
        "outtmpl": str(MEDIA_DIR / "%(id)s.%(ext)s"),
        "cookiesfrombrowser": (browser,),
        "quiet": True,
        "noprogress": True,
        # yt-dlp colorizes its error text; without this the escape codes end
        # up stored in the posts.error column and make it unreadable.
        "no_color": True,
    }
    target = impersonate_target(browser)
    if target:
        opts["impersonate"] = target
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        src = Path(ydl.prepare_filename(info))
        meta = ydl.sanitize_info(info)  # JSON-safe copy for raw_metadata
    if not src.exists():
        # after a merge the final extension can differ from what
        # prepare_filename predicted; fall back to a directory scan
        src = video_path(meta["id"]) or src

    src = shrink(src)

    # Some reels genuinely have no audio track -- Instagram strips it from
    # posts that get copyright claims, which mostly bites older ones. That is
    # not a failure: the caption and on-screen text still carry the
    # restaurant name, and frames are read regardless. Returning wav=None
    # lets the caller skip transcription instead of losing the whole post to
    # an ffmpeg error about an output with no streams.
    if not has_audio(src):
        return meta, src, None

    wav = MEDIA_DIR / f"{meta['id']}.wav"
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", str(src),
         "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
        capture_output=True,
    )
    if proc.returncode != 0:
        # last part of stderr is where ffmpeg puts the actual error
        raise RuntimeError(f"ffmpeg failed: {proc.stderr.decode(errors='replace')[-500:]}")
    return meta, src, wav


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
    try:
        return int((proc.stdout.decode().strip().split("\n") or ["0"])[0])
    except (ValueError, IndexError):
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

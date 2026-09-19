# Split-Profile Ingest Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reel pages are viewed and downloaded in a never-logged-in Chromium profile; the account only scrolls profile grids; any block signal stops the run; daily reel volume is capped.

**Architecture:** `ingest/reelpage.py` loads `/reel/<code>/` in a persistent `.pw-anon` Playwright profile, reads the post object Instagram inlines, and downloads the MP4 from inside the page. `ingest/breaker.py` holds the `Blocked` exception, the `.blocked-until` cool-off, and the daily count. `fetch.py` loses yt-dlp; `collect.py` borrows cookies only into an empty profile; `cli.py`'s run loop gains the cap, profile-only bouts, and a morning plan rebuild.

**Tech Stack:** Python 3.12+, Playwright (sync API, Chromium), SQLite, ffprobe. Tests are plain `python test_x.py` files, repo style.

## Global Constraints

- `FIRST_RUN_LIMIT` default 50. `DAILY_REEL_CAP` default 200. `BLOCK_COOLOFF_HOURS` default 12. `UNKNOWN_STREAK_TO_TRIP` = 3.
- `BOUT_CREATORS` stays (2, 4); `BOUT_FETCHES` becomes (6, 10).
- Nothing Python-side talks to Instagram or its CDN; every request is the browser's.
- No proxies, no second account, no fingerprint changes.
- Spec: `docs/superpowers/specs/2026-09-18-split-profile-ingest-design.md`.

---

### Task 1: breaker module + `pace.until_wake`

**Files:**
- Create: `ingest/breaker.py`, `test_breaker.py`
- Modify: `ingest/pace.py` (append), `test_pace.py` (append)

**Interfaces:**
- Produces: `breaker.Blocked(reason: str, profile: str)`; `breaker.trip(reason, now=None, path=BLOCKED_FILE) -> datetime`; `breaker.blocked_until(now=None, path=BLOCKED_FILE) -> datetime | None`; `breaker.reels_today(conn, now=None) -> int`; `breaker.UNKNOWN_STREAK_TO_TRIP = 3`; `pace.until_wake(now: datetime, wake: float) -> float` (seconds).

- [ ] **Step 1: Write the failing tests** — `test_breaker.py`:

```python
"""Checks for the stop-and-cool-off logic. Run with: python test_breaker.py"""

import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ingest import breaker, db


def test_blocked_until_round_trip() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / ".blocked-until"
        now = datetime(2026, 9, 18, 10, 0)
        assert breaker.blocked_until(now, path=p) is None          # no file
        until = breaker.trip("login wall", now=now, path=p)
        assert until == now + timedelta(hours=12)                  # default cool-off
        assert breaker.blocked_until(now, path=p) == until          # still blocked
        assert breaker.blocked_until(until, path=p) is None         # expired exactly at until
        p.write_text("garbage\n")
        assert breaker.blocked_until(now, path=p) is None           # unreadable = not blocked


def test_reels_today_uses_local_day() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        # local day = UTC-7 (PDT). Midnight local = 07:00Z.
        tz = timezone(timedelta(hours=-7))
        now = datetime(2026, 9, 18, 12, 0, tzinfo=tz)
        rows = [("a", "2026-09-18T06:59:00+00:00"),   # yesterday local
                ("b", "2026-09-18T07:00:00+00:00"),   # first second of today
                ("c", "2026-09-18T20:00:00+00:00"),   # today, a failed try counts too
                ("d", "2026-09-19T07:00:00+00:00")]   # tomorrow local
        for sc, ts in rows:
            db.upsert_post(conn, url=f"u/{sc}", shortcode=sc, status="fetch_failed"
                           if sc == "c" else "ok", fetched_at=ts)
        assert breaker.reels_today(conn, now) == 2


def test_blocked_carries_profile() -> None:
    e = breaker.Blocked("challenge", "anon")
    assert e.reason == "challenge" and e.profile == "anon"
    assert "anon" in str(e) and "challenge" in str(e)


if __name__ == "__main__":
    test_blocked_until_round_trip()
    test_reels_today_uses_local_day()
    test_blocked_carries_profile()
    print("breaker checks passed")
```

Append to `test_pace.py` (and call it from `__main__`):

```python
def test_until_wake() -> None:
    from ingest.pace import until_wake
    day = lambda h, m=0: datetime(2026, 9, 17, h, m)
    assert until_wake(day(3), 7.0) == 4 * 3600            # before wake: today
    assert until_wake(day(12), 7.0) == 19 * 3600          # after wake: tomorrow
    assert until_wake(day(7), 7.0) == 24 * 3600           # exactly wake: tomorrow
```

- [ ] **Step 2: Run to verify failure** — `.venv/bin/python test_breaker.py` → `ModuleNotFoundError: ingest.breaker`; `.venv/bin/python test_pace.py` → `ImportError: until_wake`.

- [ ] **Step 3: Implement** — `ingest/breaker.py`:

```python
"""Stop on the first sign Instagram has pushed back, and stay stopped a while.

The Sep 17 run made ~215 API calls with a dead session before anyone
noticed: per-reel failures are recorded and swallowed by design, so nothing
above them ever saw the pattern. A person who gets logged out stops; this
makes the run do the same, and refuse to restart until a cool-off passes.
"""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

BLOCKED_FILE = Path(".blocked-until")

# Reel pages that come back unreadable (empty shell, payload not found) are
# one-offs individually and a block collectively. Three in a row is the line.
UNKNOWN_STREAK_TO_TRIP = 3


class Blocked(Exception):
    """Instagram served a login wall or challenge. `profile` says which
    browser tripped it: "account" (the logged-in one) or "anon"."""

    def __init__(self, reason: str, profile: str):
        super().__init__(f"{profile}: {reason}")
        self.reason, self.profile = reason, profile


def trip(reason: str, now: datetime | None = None,
         path: Path = BLOCKED_FILE) -> datetime:
    """Record that a run must not start before now + BLOCK_COOLOFF_HOURS."""
    hours = float(os.environ.get("BLOCK_COOLOFF_HOURS", "12"))
    until = (now or datetime.now()) + timedelta(hours=hours)
    path.write_text(f"{until.isoformat(timespec='seconds')}\n{reason}\n")
    return until


def blocked_until(now: datetime | None = None,
                  path: Path = BLOCKED_FILE) -> datetime | None:
    """When the cool-off ends, or None if there is none (or it has passed)."""
    if not path.exists():
        return None
    try:
        until = datetime.fromisoformat(path.read_text().splitlines()[0].strip())
    except (ValueError, IndexError):
        return None
    return until if until > (now or datetime.now()) else None


def reels_today(conn, now: datetime | None = None) -> int:
    """Reel page loads so far in the local calendar day of `now`.

    Counts posts rows by fetched_at, which upsert_post stamps on every
    attempt -- so a failed try counts, as it should: Instagram saw it too.
    fetched_at is stored as UTC ISO; the day boundary is local.
    """
    now = (now or datetime.now()).astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    lo = start.astimezone(timezone.utc).isoformat(timespec="seconds")
    hi = (start + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="seconds")
    return conn.execute(
        "SELECT COUNT(*) FROM posts WHERE fetched_at >= ? AND fetched_at < ?",
        (lo, hi)).fetchone()[0]
```

Append to `ingest/pace.py`:

```python
def until_wake(now: datetime, wake: float) -> float:
    """Seconds until the next `wake` o'clock -- tomorrow's if today's has
    passed. For ending a day early (reel budget spent, roster done)."""
    morning = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=wake)
    if morning <= now:
        morning += timedelta(days=1)
    return (morning - now).total_seconds()
```

- [ ] **Step 4: Run tests** — both print `... checks passed`.
- [ ] **Step 5: Commit** — `git add ingest/breaker.py ingest/pace.py test_breaker.py test_pace.py && git commit -m "breaker: Blocked, .blocked-until cool-off, reels_today; pace.until_wake"`

---

### Task 2: `reelpage` pure parts — classify, find_post, pick_video, to_meta

**Files:**
- Create: `ingest/reelpage.py`, `test_reelpage.py`, `test_fixtures/reelpage_post.json`

**Interfaces:**
- Produces: `reelpage.ReelUnavailable(outcome: str, detail: str = "")` with `.outcome`; `reelpage.classify(url, text, has_post, has_login_form=False, status=None) -> str` in {"ok","unavailable","login_wall","challenge","unknown"}; `reelpage.find_post(obj, shortcode) -> dict | None`; `reelpage.pick_video(versions, min_height=800) -> dict` (raises `ReelUnavailable("no_video")`); `reelpage.to_meta(post, duration) -> dict`.

- [ ] **Step 1: Fixture** — `test_fixtures/reelpage_post.json` (shape observed 2026-09-18 on a logged-out reel page; URLs shortened):

```json
{
  "__typename": "XDTMediaDict",
  "code": "DdRdwzPuqlV",
  "pk": "3986098042108029269",
  "id": "POLARIS_3986098042108029269",
  "media_type": 2,
  "product_type": "clips",
  "taken_at": 1789400032,
  "has_audio": true,
  "original_width": 1080,
  "original_height": 1920,
  "caption": {"pk": "18023", "text": "📍 @theredbird_ca \n27412 Portola Pkwy", "created_at": 1789400032, "has_translation": false},
  "user": {"username": "laoc.eats", "full_name": "Los Angeles & Orange County Eats", "pk": "51968692729", "id": "17841451981886086"},
  "video_versions": [
    {"type": 101, "url": "https://scontent-lax3-2.cdninstagram.com/o1/v/t2/f2/m86/A.mp4?x=1"},
    {"type": 102, "url": "https://scontent-lax3-2.cdninstagram.com/o1/v/t2/f2/m86/B.mp4?x=2"},
    {"type": 103, "url": "https://scontent-lax3-2.cdninstagram.com/o1/v/t2/f2/m86/C.mp4?x=3"}
  ],
  "video_dash_manifest": "<MPD/>"
}
```

- [ ] **Step 2: Failing tests** — `test_reelpage.py`:

```python
"""Checks for the parts of the reel-page fetcher that need no browser.
Run with: python test_reelpage.py"""

import json
from pathlib import Path

from ingest import reelpage

POST = json.loads(Path("test_fixtures/reelpage_post.json").read_text())
REEL = "https://www.instagram.com/reel/DdRdwzPuqlV/"


def test_to_meta() -> None:
    m = reelpage.to_meta(POST, duration=35.7)
    assert m["id"] == "DdRdwzPuqlV"
    assert m["channel"] == "laoc.eats"                       # what cli._handle reads
    assert m["uploader"] == "Los Angeles & Orange County Eats"
    assert m["uploader_id"] == "51968692729"                 # numeric, like yt-dlp's
    assert m["description"].startswith("📍 @theredbird_ca")
    assert m["timestamp"] == 1789400032
    assert m["upload_date"] == "20260914"                    # YYYYMMDD UTC, as process_url expects
    assert m["duration"] == 35.7
    assert m["source"] == "reelpage" and m["ig"] is POST
    bare = dict(POST, caption=None, user={"username": "x"})
    m = reelpage.to_meta(bare, None)
    assert m["description"] is None and m["uploader"] is None and m["uploader_id"] == ""


def test_pick_video() -> None:
    # no sizes -> lowest type number is Instagram's best rendition
    assert reelpage.pick_video(POST["video_versions"])["type"] == 101
    sized = [{"type": 1, "height": 1920, "url": "a"}, {"type": 2, "height": 1080, "url": "b"},
             {"type": 3, "height": 640, "url": "c"}]
    assert reelpage.pick_video(sized, min_height=800)["url"] == "b"    # smallest >= 800
    assert reelpage.pick_video(sized[2:], min_height=800)["url"] == "c"  # none tall enough: largest
    try:
        reelpage.pick_video([])
        assert False, "expected ReelUnavailable"
    except reelpage.ReelUnavailable as e:
        assert e.outcome == "no_video"


def test_find_post() -> None:
    wrapped = {"require": [["a", None, None, [{"__bbox": {"result": {"data": {
        "xig_polaris_media": {"if_not_gated_logged_out": POST}}}}}]]]}
    assert reelpage.find_post(wrapped, "DdRdwzPuqlV") is POST
    assert reelpage.find_post(wrapped, "OTHER") is None
    # a stray object with the right code but no media_type is not the post
    decoy = {"x": [{"code": "DdRdwzPuqlV", "text": "no"}], "y": wrapped}
    assert reelpage.find_post(decoy, "DdRdwzPuqlV") is POST


def test_classify() -> None:
    c = reelpage.classify
    assert c(REEL, "Log in Sign up", has_post=True) == "ok"
    assert c(REEL, "Log in Post isn't available The link may be broken", False) == "unavailable"
    assert c(REEL, "Sorry, this page isn't available.", False) == "unavailable"
    assert c("https://www.instagram.com/accounts/login/?next=/reel/x/", "Log in", False) == "login_wall"
    assert c(REEL, "Phone number, username, or email", False, has_login_form=True) == "login_wall"
    assert c("https://www.instagram.com/challenge/?next=x", "", False) == "challenge"
    assert c(REEL, "Please wait a few minutes before you try again.", False) == "challenge"
    assert c(REEL, "", False, status=429) == "challenge"
    assert c(REEL, "", False) == "unknown"
    # a challenge outranks a post object that happens to be present
    assert c("https://www.instagram.com/challenge/", "", has_post=True) == "challenge"


if __name__ == "__main__":
    test_to_meta()
    test_pick_video()
    test_find_post()
    test_classify()
    print("reelpage checks passed")
```

- [ ] **Step 3: Run** — `.venv/bin/python test_reelpage.py` → `ModuleNotFoundError`.

- [ ] **Step 4: Implement** — `ingest/reelpage.py` (Task 3 appends the browser half):

```python
"""Fetch one reel the way a browser does: load the page, read the post
object Instagram inlines into it, download the MP4 from inside the page.

Replaces yt-dlp on the Instagram path. yt-dlp never loaded a page -- one
API call per reel, from a client that was not the browser holding the
session -- and that shape is what got the account a checkpoint. Here every
request is the browser's own, in a profile that is never logged in: public
reel pages need no account, so the heavy path has no account to flag.
"""

import base64
import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from . import pace
from .breaker import Blocked

ANON_PROFILE_DIR = Path(".pw-anon")

# Logged out the page says "Post isn't available"; logged in, "Sorry, this
# page isn't available." Match the part they share.
UNAVAILABLE_RE = re.compile(r"isn.t available|not available|page not found", re.I)
CHALLENGE_RE = re.compile(r"try again later|wait a few minutes|suspicious|confirm it.s you", re.I)


class ReelUnavailable(Exception):
    """This reel, not the session: deleted, private, an image post, or a
    page that could not be read. `outcome` is one of unavailable / no_video
    / unknown. Recorded as fetch_failed on the post row, never fatal."""

    def __init__(self, outcome: str, detail: str = ""):
        super().__init__(f"{outcome}: {detail}" if detail else outcome)
        self.outcome = outcome


def classify(url: str, text: str, has_post: bool, has_login_form: bool = False,
             status: int | None = None) -> str:
    """What kind of page came back. Block signals are checked first: a
    challenge page can carry leftover state that looks like a post."""
    path = urlparse(url).path
    if "/challenge" in path or status == 429 or CHALLENGE_RE.search(text or ""):
        return "challenge"
    if path.startswith("/accounts/login") or has_login_form:
        return "login_wall"
    if has_post:
        return "ok"
    if UNAVAILABLE_RE.search(text or ""):
        return "unavailable"
    return "unknown"


def find_post(obj, shortcode: str) -> dict | None:
    """The media object for `shortcode` anywhere inside `obj`.

    Instagram nests it a dozen levels deep under Relay bookkeeping whose
    shape changes; walking for the object itself survives that. The
    real one carries media_type; caption/comment objects can repeat the
    code without it.
    """
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if cur.get("code") == shortcode and "media_type" in cur:
                return cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def pick_video(versions: list[dict], min_height: int = 800) -> dict:
    """The rendition to download: the smallest at least `min_height` tall
    (frames are read at 800px, more is bandwidth), else the largest. When
    Instagram omits sizes, the lowest `type` number is its best one."""
    if not versions:
        raise ReelUnavailable("no_video", "no video_versions -- image or carousel post")
    sized = [v for v in versions if v.get("height")]
    if sized:
        tall = [v for v in sized if v["height"] >= min_height]
        return min(tall, key=lambda v: v["height"]) if tall else max(sized, key=lambda v: v["height"])
    return min(versions, key=lambda v: v.get("type", 999))


def to_meta(post: dict, duration: float | None) -> dict:
    """The keys the rest of the pipeline reads (process_url, cli._handle),
    named as yt-dlp named them so nothing downstream changes, plus the
    whole post object under `ig`."""
    user = post.get("user") or post.get("owner") or {}
    cap = post.get("caption")
    ts = post.get("taken_at")
    return {
        "id": post["code"],
        "channel": user.get("username"),
        "uploader": user.get("full_name"),
        "uploader_id": str(user.get("pk") or user.get("id") or ""),
        "description": cap.get("text") if isinstance(cap, dict) else cap,
        "timestamp": ts,
        "upload_date": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d") if ts else None,
        "duration": duration,
        "source": "reelpage",
        "ig": post,
    }
```

- [ ] **Step 5: Run** — `reelpage checks passed`.
- [ ] **Step 6: Commit** — `git add ingest/reelpage.py test_reelpage.py test_fixtures/reelpage_post.json && git commit -m "reelpage: classify, find_post, pick_video, to_meta"`

---

### Task 3: `reelpage` browser half — `anon_page`, `fetch_reel`

**Files:**
- Modify: `ingest/reelpage.py` (append)

**Interfaces:**
- Produces: `reelpage.anon_page()` context manager yielding a Playwright `Page` in `.pw-anon`; `reelpage.fetch_reel(page, url, dwell=(3.0, 8.0)) -> tuple[dict, bytes]` (post object, MP4 bytes); raises `Blocked` or `ReelUnavailable`.
- Verified by hand in Task 9 (needs a live page).

- [ ] **Step 1: Append to `ingest/reelpage.py`:**

```python
# Instagram inlines the post as JSON in the HTML, so the object is there at
# DOMContentLoaded. Any redirect to a login or challenge page happens as
# navigation, which goto follows before returning.
_JSON_SCRIPTS = 'script[type="application/json"]'

# Runs inside the page: the browser fetches the CDN URL with its own
# identity, and the bytes come back to Python as base64. FileReader does
# the encoding without building a 10 MB string by hand.
_DOWNLOAD_JS = """async (url) => {
  const r = await fetch(url);
  if (!r.ok) throw new Error('cdn ' + r.status);
  const blob = await r.blob();
  return await new Promise((res, rej) => {
    const fr = new FileReader();
    fr.onload = () => res(fr.result.split(',')[1]);
    fr.onerror = () => rej(fr.error);
    fr.readAsDataURL(blob);
  });
}"""


@contextmanager
def anon_page():
    """A page in the never-logged-in profile. Persistent so its device
    cookies stay put across bouts -- a client that keeps its identity, as
    opposed to one that changes shape every few minutes."""
    from playwright.sync_api import sync_playwright  # lazy: heavy import
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(ANON_PROFILE_DIR), headless=False)
        try:
            yield ctx.pages[0] if ctx.pages else ctx.new_page()
        finally:
            ctx.close()


def _page_text(page) -> str:
    try:
        return page.evaluate("document.body ? document.body.innerText : ''")[:4000]
    except Exception:
        return ""


def _find_post_in_page(page, shortcode: str) -> dict | None:
    blobs = page.eval_on_selector_all(_JSON_SCRIPTS, "els => els.map(e => e.textContent)")
    for blob in blobs:
        try:
            post = find_post(json.loads(blob), shortcode)
        except (ValueError, RecursionError):
            continue
        if post:
            return post
    return None


def fetch_reel(page, url: str, dwell: tuple[float, float] = (3.0, 8.0)) -> tuple[dict, bytes]:
    """Load the reel page, read its post object, download the MP4 in-page.

    Returns (post object, mp4 bytes). Raises Blocked on a login wall or
    challenge (the session, not the reel), ReelUnavailable otherwise.
    """
    try:
        resp = page.goto(url, wait_until="load")
    except Exception as e:
        raise ReelUnavailable("unknown", f"navigation failed: {e}") from None
    status = resp.status if resp else None
    page.wait_for_timeout(1500)  # late client-side redirects (login/challenge) land here

    from .fetch import parse_shortcode  # local: fetch imports this module
    code = parse_shortcode(page.url) or parse_shortcode(url)
    post = _find_post_in_page(page, code) if code else None
    outcome = classify(page.url, _page_text(page), post is not None,
                       page.locator('input[name="username"]').count() > 0, status)
    if outcome in ("login_wall", "challenge"):
        raise Blocked(f"{outcome} at {page.url}", "anon")
    if outcome != "ok":
        raise ReelUnavailable(outcome, page.url)

    # The logged-out signup modal: a person closes it, then watches a bit.
    page.keyboard.press("Escape")
    page.wait_for_timeout(pace.jitter(*dwell) * 1000)

    video = pick_video(post.get("video_versions") or [])
    try:
        b64 = page.evaluate(_DOWNLOAD_JS, video["url"])
    except Exception as e:
        raise ReelUnavailable("unknown", f"in-page download failed: {e}") from None
    return post, base64.b64decode(b64)
```

- [ ] **Step 2: Import check** — `.venv/bin/python -c "from ingest import reelpage; print('ok')"` → `ok`; re-run `test_reelpage.py` → passes.
- [ ] **Step 3: Commit** — `git commit -am "reelpage: anon_page and fetch_reel -- load, classify, dwell, download in-page"`

---

### Task 4: `fetch.py` without yt-dlp; deps; gitignore

**Files:**
- Modify: `ingest/fetch.py` (delete lines 16-59 imports/impersonation and the `fetch()` body), `pyproject.toml`, `.gitignore`

**Interfaces:**
- Produces: `fetch.fetch(url: str, page) -> tuple[dict, Path, Path | None]` (meta, video path, wav path or None); `fetch.duration_of(video: Path) -> float | None`. Everything else in `fetch.py` unchanged.

- [ ] **Step 1: Rewrite the top of `fetch.py`** — replace the module docstring's first paragraph and the imports/impersonation block (everything from `import functools` through the end of `impersonate_target`) with:

```python
"""Stage 1: download one reel (video + audio) and derive what later stages need.

The download is the browser's, not Python's: reelpage.fetch_reel loads the
reel page in a never-logged-in Chromium profile and pulls the MP4 from
inside it. ffmpeg then produces two derived inputs: a 16 kHz mono WAV for
whisper, and (at extraction time) a handful of downscaled frames so Claude
can read on-screen text -- restaurant names are often shown only as a video
overlay, never spoken or captioned.
"""

import re
import subprocess
from pathlib import Path

from . import reelpage
```

- [ ] **Step 2: Replace `fetch()`** with:

```python
def fetch(url: str, page) -> tuple[dict, Path, Path | None]:
    """Download one reel through `page` (see reelpage.anon_page).
    Returns (metadata, video path, WAV path or None for a silent reel)."""
    MEDIA_DIR.mkdir(exist_ok=True)
    post, data = reelpage.fetch_reel(page, url)
    src = MEDIA_DIR / f"{post['code']}.mp4"
    src.write_bytes(data)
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
```

- [ ] **Step 3: `pyproject.toml`** — delete the `curl_cffi` line and its comment; change the `yt-dlp` line to `"yt-dlp",  # only for collect.browser_cookies: reading Safari's cookie store`.
- [ ] **Step 4: `.gitignore`** — under `.pw-profile/` add `.pw-anon/` and `.blocked-until`; under `urls.txt` add `urls.pruned.txt`.
- [ ] **Step 5: Check** — `.venv/bin/python -c "from ingest import fetch; print(fetch.fetch.__doc__[:30])"`; `grep -n "yt_dlp\|curl_cffi\|impersonate" ingest/fetch.py` → nothing. Run `test_frames.py` and `test_extract.py` (they import `fetch`) → still pass.
- [ ] **Step 6: Commit** — `git commit -am "fetch: download through the anonymous browser; drop yt-dlp and curl_cffi from the reel path"`

---

### Task 5: `cli.py` — `process_url` outcomes, `fetch_urls` with the anon page, `url`/`batch`

**Files:**
- Modify: `ingest/cli.py` (`process_url` 27-91, `fetch_urls` 121-167, `cmd_batch` 186-195, `main()` `url`/`batch` branches), `ingest/db.py` (append)

**Interfaces:**
- Produces: `process_url(conn, url, page) -> str` returning `"ok"` (fetch succeeded, whatever later stages did) or the `ReelUnavailable.outcome`; `fetch_urls(conn, urls, force=False) -> tuple[int, int]` (opens the anon page itself, raises `Blocked`); `cmd_batch(conn, path, force)`; `db.exhaust(conn, shortcode)`.

- [ ] **Step 1: `db.py`** append:

```python
def exhaust(conn: sqlite3.Connection, shortcode: str) -> None:
    """Give up on a reel now rather than after MAX_ATTEMPTS: an image post
    will not grow a video by being asked again."""
    conn.execute("UPDATE posts SET attempts = ? WHERE shortcode = ?",
                 (MAX_ATTEMPTS, shortcode))
    conn.commit()
```

- [ ] **Step 2: `process_url`** — signature `process_url(conn, url: str, page) -> str`; the fetch block becomes:

```python
    try:
        meta, video, wav = fetch.fetch(url, page)
    except reelpage.ReelUnavailable as e:
        # This reel, not the session -- Blocked is the other case and is
        # deliberately not caught here: it has to stop the whole run.
        sc = fetch.parse_shortcode(url) or url
        db.upsert_post(conn, url=url, shortcode=sc, status="fetch_failed",
                       error=str(e)[:1000], fetched_at=ts)
        n = db.bump_attempts(conn, sc)
        if e.outcome == "no_video":
            db.exhaust(conn, sc)
        print(f"   fetch failed (try {n}): {e}")
        return e.outcome
    except Exception as e:
        sc = fetch.parse_shortcode(url) or url
        db.upsert_post(conn, url=url, shortcode=sc, status="fetch_failed",
                       error=str(e)[:1000], fetched_at=ts)
        n = db.bump_attempts(conn, sc)
        print(f"   fetch failed (try {n}): {e}")
        return "unknown"
```

and every later `return` in the function becomes `return "ok"` (the transcribe-failed return and the final fall-through). Add `reelpage, breaker` to the `from . import ...` line.

- [ ] **Step 3: `fetch_urls`** — replace whole function:

```python
def fetch_urls(conn, urls: list[str], force: bool = False) -> tuple[int, int]:
    """Fetch each URL in order through the anonymous browser, pacing between
    actual downloads. Shared by `batch` and `run`. Returns (fetched, skipped).

    Raises Blocked -- straight from a login wall or challenge, or after
    UNKNOWN_STREAK_TO_TRIP unreadable pages in a row. Nothing here retries
    into a block; the caller trips the breaker and ends the run.
    """
    todo = []
    skipped = 0
    for url in urls:
        sc = fetch.parse_shortcode(url)
        if not force and sc and (db.post_ok(conn, sc) or db.post_exhausted(conn, sc)):
            skipped += 1
        else:
            todo.append(url)
    if not todo:
        return 0, skipped   # no browser for nothing to do

    fetched = broken = unknown = 0
    with reelpage.anon_page() as page:
        for url in todo:
            if fetched:
                # Randomized delay between reel pages -- only between actual
                # fetches, skipped URLs don't cost a sleep.
                lo = float(os.environ.get("BATCH_SLEEP_MIN", "3"))
                hi = float(os.environ.get("BATCH_SLEEP_MAX", "5"))
                delay = pace.jitter(lo, hi)
                if delay >= 0.5:  # a "sleeping 0s" line per reel is just log noise
                    print(f"   sleeping {delay:.0f}s")
                    time.sleep(delay)
            fetched += 1
            try:
                outcome = process_url(conn, url, page)
                broken = 0
            except breaker.Blocked:
                raise
            except Exception as e:
                # process_url records per-stage failures on the post row itself,
                # so getting here means something outside those handlers broke --
                # a locked database, a full disk. Its docstring already promises
                # a run never dies on one URL; that promise had a hole in it
                # (db.insert_extraction sits outside run_extraction's try) and an
                # eight-hour run died in it. The url stays pending, so it retries.
                broken += 1
                print(f"   ABORTED: {type(e).__name__}: {e}")
                try:
                    conn.rollback()
                except Exception:
                    pass
                if broken >= MAX_CONSECUTIVE_FAILURES:
                    print(f"stopping: {broken} reels in a row failed outside "
                          f"their own error handling", file=sys.stderr)
                    break
                continue
            unknown = unknown + 1 if outcome == "unknown" else 0
            if unknown >= breaker.UNKNOWN_STREAK_TO_TRIP:
                raise breaker.Blocked(
                    f"{unknown} reel pages in a row came back unreadable", "anon")
    return fetched, skipped
```

- [ ] **Step 4: `cmd_batch`** — signature `cmd_batch(conn, path: str, force: bool)`, call `fetch_urls(conn, urls, force)`. Wrap in `try: ... except breaker.Blocked as e: until = breaker.trip(str(e)); print(f"BLOCKED ({e}) -- no runs until {until:%Y-%m-%d %H:%M}", file=sys.stderr)` — but still run `prune_batch_file` after.
- [ ] **Step 5: `main()`** — `url` branch: `with reelpage.anon_page() as page: process_url(conn, args.url, page)`; `batch` branch: `cmd_batch(conn, args.file, args.force)`. On both parsers change the `--browser` help to `"ignored: reels are fetched in the anonymous browser profile; kept so old commands still parse"`.
- [ ] **Step 6: Check** — `.venv/bin/ingest --help` lists everything; `.venv/bin/python -c "import ingest.cli"`; `grep -n "browser" ingest/cli.py` shows no remaining `process_url(conn, url, browser)` / `fetch_urls(... browser ...)` call. Run `test_frames.py test_extract.py test_reelpage.py test_breaker.py` → pass.
- [ ] **Step 7: Commit** — `git commit -am "cli: reels through the anonymous browser; outcomes; unknown streak trips Blocked"`

---

### Task 6: `collect.py` — 50, borrow-once, `Blocked` from `diagnose`

**Files:**
- Modify: `ingest/collect.py` (`FIRST_RUN_LIMIT` line 53; `diagnose` 86-110; `scroll_profile` 127-133; `collect` 230-244, 258-262)

- [ ] **Step 1:** `FIRST_RUN_LIMIT = int(os.environ.get("FIRST_RUN_LIMIT", "50"))` and update its comment: the deliberate backfill is `--deep`/`--limit`; a new creator's first pass is its newest 50.
- [ ] **Step 2: `diagnose` returns `(outcome, message)`** — the two block cases return `("challenge", ...)` and `("login_wall", ...)`; the others `("unavailable", ...)` / `("unknown", ...)`. Import `from .breaker import Blocked`.
- [ ] **Step 3: `scroll_profile`** except-branch:

```python
    except Exception:
        outcome, why = diagnose(page)
        shot = Path(f"collect-debug-{handle}.png")
        page.screenshot(path=str(shot))
        if outcome in ("challenge", "login_wall"):
            raise Blocked(f"{why}  (screenshot: {shot})", "account") from None
        raise RuntimeError(f"{why}  (screenshot: {shot})") from None
```

- [ ] **Step 4: `collect()` cookie borrow** — replace the `if browser:` block with:

```python
        # Borrow a session only into an empty profile. Re-injecting Safari's
        # cookies every bout overwrote the device-identity cookies Instagram
        # had rotated in this profile, so one device id kept changing
        # fingerprint -- which is what a checkpoint looks for.
        has_session = any(c["name"] == "sessionid" and c["value"]
                          for c in ctx.cookies("https://www.instagram.com"))
        if browser and not has_session:
            try:
                cookies = browser_cookies(browser)
                ctx.add_cookies(cookies)
                borrowed = len(cookies)
                print(f"borrowed {borrowed} Instagram cookies from {browser}",
                      file=sys.stderr)
            except Exception as e:
                print(f"could not read {browser} cookies ({e}); "
                      "falling back to the browser window's own session",
                      file=sys.stderr)
        elif has_session:
            borrowed = 1  # the profile's own session: a short page wait is right
```

and in the per-handle loop add `except Blocked: raise` before `except Exception as e:`.

- [ ] **Step 5: Check** — `.venv/bin/python -c "from ingest import collect; print(collect.FIRST_RUN_LIMIT)"` → `50`.
- [ ] **Step 6: Commit** — `git commit -am "collect: first run is the newest 50; borrow cookies only into an empty profile; login/challenge raise Blocked"`

---

### Task 7: `cmd_run` — cap, profile-only bouts, morning rebuild, breaker gate

**Files:**
- Modify: `ingest/cli.py` `cmd_run` (whole function)

- [ ] **Step 1: Replace `cmd_run`:**

```python
def cmd_run(conn, from_file: str, path: str, browser: str | None) -> None:
    """Collect and fetch in alternating bouts rather than two long phases.

    `collect` then `batch` produces an unmistakable shape: forty profile
    scrolls back to back, then hours of nothing but downloads. No amount of
    jitter inside a phase hides the boundary between the phases. A bout is
    a couple of profiles followed by a handful of their reels, each browser
    opened and closed around it -- roughly what one person does in one
    sitting, repeated.

    Two browsers, two jobs: the logged-in profile scrolls grids, the
    anonymous one views reels (see reelpage). Profiles are bounded only by
    the working-day windows; reels also by DAILY_REEL_CAP, after which
    bouts go on profile-only until the roster is done.

    Everything durable already survives interruption (URLs are appended and
    the watermark recorded per creator, posts commit per reel), so a killed
    run still loses only whatever bout was in flight.
    """
    until = breaker.blocked_until()
    if until:
        print(f"blocked until {until:%Y-%m-%d %H:%M} ({breaker.BLOCKED_FILE}) -- "
              "not starting", file=sys.stderr)
        return

    BOUT_CREATORS = (2, 4)     # profiles scrolled per bout
    BOUT_FETCHES = (6, 10)     # reels viewed per bout: ~200/day over ~40-50 bouts
    BOUT_PAUSE = (30.0, 90.0)  # between bouts: the app gets closed for a bit
    CAP = int(os.environ.get("DAILY_REEL_CAP", "200"))
    SESSION = (float(os.environ.get("SESSION_HOURS_MIN", "3.5")),
               float(os.environ.get("SESSION_HOURS_MAX", "5.0")))
    BREAK = (float(os.environ.get("BREAK_MIN_MINUTES", "45")),
             float(os.environ.get("BREAK_MAX_MINUTES", "75")))

    handles = read_handles([], from_file)
    if not handles:
        print(f"no creators in {from_file}", file=sys.stderr)
        return

    def fresh_plan() -> list[tuple]:
        plan, _ = build_plan(conn, handles, None)
        random.shuffle(plan)
        return plan

    plan = fresh_plan()
    known = known_for_catchup(conn, path)
    pool = pending_urls(conn, path)
    random.shuffle(pool)
    print(f"{len(plan)} creators to visit, {len(pool)} urls already waiting",
          file=sys.stderr)

    urls_file = Path(path)
    bout = fetched_total = 0

    def new_session() -> float:
        return random.uniform(*SESSION) * 3600

    def sleep_until_morning(seconds: float, why: str) -> None:
        nonlocal plan, known, bed, session_start, session_len
        print(f"--- {why} at {datetime.now():%H:%M}, up around "
              f"{int(wake):02d}:{int(wake % 1 * 60):02d} ---", file=sys.stderr)
        time.sleep(seconds)
        bed = random.uniform(*pace.BED_RANGE)
        session_start, session_len = time.monotonic(), new_session()
        # A run can span days; without this the roster is visited once and
        # every later day only drains the pool.
        plan, known = fresh_plan(), known_for_catchup(conn, path)
        print(f"--- new day: {len(plan)} creators to visit ---", file=sys.stderr)

    wake, bed = random.uniform(*pace.WAKE_RANGE), random.uniform(*pace.BED_RANGE)
    session_start, session_len = time.monotonic(), new_session()
    print(f"first break after ~{session_len / 3600:.1f}h", file=sys.stderr)
    try:
        while plan or pool:
            now = datetime.now()
            night = pace.night_length(now, wake, bed)
            capped = breaker.reels_today(conn) >= CAP
            if night:
                wake = random.uniform(*pace.WAKE_RANGE)  # tomorrow's alarm
                sleep_until_morning(pace.night_length(now, wake, bed), "bed")
                continue
            if capped and not plan:
                wake = random.uniform(*pace.WAKE_RANGE)
                sleep_until_morning(pace.until_wake(now, wake),
                                    f"reel cap ({CAP}) reached and roster done")
                continue
            bout += 1
            just_found: list[str] = []
            group: list[tuple] = []
            if plan:
                k = random.randint(*BOUT_CREATORS)
                group, plan = plan[:k], plan[k:]
            print(f"\n--- bout {bout}: {len(group)} profile(s), "
                  f"{len(pool)} url(s) pooled"
                  f"{', reel cap reached: profiles only' if capped else ''} ---",
                  file=sys.stderr)

            def flush(handle, urls, watermark, _found=just_found):
                ts = now_iso()
                if urls:
                    with urls_file.open("a") as fh:
                        fh.write(f"# @{handle} — {len(urls)} reels collected {ts[:10]}\n")
                        fh.write("".join(u + "\n" for u in urls))
                    _found.extend(urls)
                db.record_creator_run(conn, handle, watermark, len(urls), ts)
                print(f"@{handle}: {len(urls)} new", file=sys.stderr)

            if group:
                _, _, errors = collect.collect(group, browser, known, on_done=flush)
                for handle, err in errors.items():
                    print(f"  failed: @{handle} — {err}", file=sys.stderr)
                pool.extend(just_found)

            if not capped:
                chunk = next_chunk(pool, just_found, random.randint(*BOUT_FETCHES))
                if chunk:
                    done, _ = fetch_urls(conn, chunk)
                    fetched_total += done
                    taken = set(chunk)
                    pool = [u for u in pool if u not in taken]

            if not (plan or pool):
                break
            if time.monotonic() - session_start >= session_len:
                # Deliberately not pace.jitter: its long-break multiplier would
                # occasionally turn an hour off into most of a day.
                rest = random.uniform(*BREAK) * 60
                print(f"--- done for now, back in {rest / 60:.0f}m "
                      f"({now_iso()[11:16]}) ---", file=sys.stderr)
                time.sleep(rest)
                session_start, session_len = time.monotonic(), new_session()
            else:
                nap = pace.jitter(*BOUT_PAUSE)
                print(f"--- pausing {nap:.0f}s ---", file=sys.stderr)
                time.sleep(nap)
    except breaker.Blocked as e:
        until = breaker.trip(str(e))
        print(f"\nBLOCKED by Instagram ({e}). Stopping now; no run will start "
              f"before {until:%Y-%m-%d %H:%M} ({breaker.BLOCKED_FILE}).",
              file=sys.stderr)

    print(f"\ndone: {bout} bouts, {fetched_total} reels fetched", file=sys.stderr)
    prune_batch_file(conn, path)
```

- [ ] **Step 2: Check** — `.venv/bin/python -c "import ingest.cli"`; `echo "2099-01-01T00:00:00" > .blocked-until && .venv/bin/ingest run` → prints `blocked until 2099-01-01 00:00 ... not starting` and exits 0; `rm .blocked-until`.
- [ ] **Step 3: Commit** — `git commit -am "run: daily reel cap with profile-only bouts, plan rebuilt each morning, Blocked trips the breaker"`

---

### Task 8: `prune-urls`

**Files:**
- Modify: `ingest/cli.py` (new `prune_urls()` near `prune_batch_file`, parser + dispatch in `main()`)
- Create: `test_prune_urls.py`

**Interfaces:**
- Produces: `prune_urls(conn, path: str, keep: int, dry_run: bool, pruned_path: str | None = None) -> tuple[int, int]` (kept pending, dropped pending).

- [ ] **Step 1: Failing test** — `test_prune_urls.py`:

```python
"""Checks for `ingest prune-urls`. Run with: python test_prune_urls.py"""

import os
import tempfile
from pathlib import Path

from ingest import db
from ingest.cli import prune_urls

R = "https://www.instagram.com/reel/{}/"


def test_keeps_newest_per_creator_across_blocks() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        db.upsert_post(conn, url=R.format("done1"), shortcode="done1", status="ok")
        db.upsert_post(conn, url=R.format("gone1"), shortcode="gone1",
                       status="fetch_failed", attempts=db.MAX_ATTEMPTS)
        f = Path(tmp) / "urls.txt"
        f.write_text("\n".join([
            "# @alpha — 4 reels collected 2026-08-01",
            R.format("a1"), R.format("a2"), R.format("a3"), R.format("done1"),
            "# @beta — 1 reels collected 2026-08-01",
            R.format("b1"),
            "",
            "# @alpha — 3 reels collected 2026-09-01",   # later block = newer reels
            R.format("a4"), R.format("a5"), R.format("gone1"),
        ]) + "\n")
        pruned = Path(tmp) / "urls.pruned.txt"
        kept, dropped = prune_urls(conn, str(f), keep=3, dry_run=False,
                                   pruned_path=str(pruned))
        assert (kept, dropped) == (4, 2)          # alpha keeps 3, beta keeps 1; a2, a3 dropped
        out = f.read_text().splitlines()
        assert R.format("a4") in out and R.format("a5") in out and R.format("a1") in out
        assert R.format("a2") not in out and R.format("a3") not in out
        assert R.format("done1") not in out       # finished: dropped as prune_batch_file does
        assert R.format("gone1") in out           # exhausted: kept, as prune_batch_file does
        assert R.format("b1") in out
        assert out[0] == "# @alpha — 4 reels collected 2026-08-01"   # comments survive
        assert "" in out                                              # blank lines survive
        p = pruned.read_text().splitlines()
        assert p[0].startswith("# @alpha") and R.format("a2") in p and R.format("a3") in p


def test_dry_run_touches_nothing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        f = Path(tmp) / "urls.txt"
        body = "# @a — x\n" + R.format("x1") + "\n" + R.format("x2") + "\n"
        f.write_text(body)
        assert prune_urls(conn, str(f), keep=1, dry_run=True,
                          pruned_path=str(Path(tmp) / "p.txt")) == (1, 1)
        assert f.read_text() == body and not (Path(tmp) / "p.txt").exists()


if __name__ == "__main__":
    test_keeps_newest_per_creator_across_blocks()
    test_dry_run_touches_nothing()
    print("prune-urls checks passed")
```

- [ ] **Step 2: Run** → `ImportError: cannot import name 'prune_urls'`.
- [ ] **Step 3: Implement** (after `prune_batch_file` in `cli.py`):

```python
def prune_urls(conn, path: str, keep: int, dry_run: bool,
               pruned_path: str | None = None) -> tuple[int, int]:
    """Cap each creator's pending backlog at its `keep` newest reels.

    Blocks are appended per run, so a creator's later blocks hold newer
    reels; within a block the order is the grid's, newest first. So
    "newest" walks that creator's blocks last-to-first, top-to-bottom.
    Finished (`ok`) lines are dropped as prune_batch_file does; exhausted
    ones are kept as it keeps them; comment and blank lines survive.
    Dropped pending lines are appended to urls.pruned.txt under their block
    comment, so nothing is lost -- only demoted. Returns (kept, dropped).

    Catch-up is unaffected: a creator's newest reels are all either kept
    here or already in posts, so a scroll meets KNOWN_RUN_TO_STOP known
    reels before it reaches the dropped tail.
    """
    lines = Path(path).read_text().splitlines()
    # (line index, handle, block number) for every pending url line
    pending: list[tuple[int, str | None, int]] = []
    finished: set[int] = set()
    handle, block = None, 0
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("#"):
            m = re.match(r"#\s*@(\S+)", s)
            if m:
                handle, block = m.group(1), block + 1
            continue
        if not s:
            continue
        sc = fetch.parse_shortcode(s)
        if sc and db.post_ok(conn, sc):
            finished.add(i)
        elif sc and db.post_exhausted(conn, sc):
            continue          # not pending, not dropped: left for the record
        else:
            pending.append((i, handle, block))

    keep_idx: set[int] = set()
    by_handle: dict[str | None, list[tuple[int, int]]] = {}
    for i, h, b in pending:
        by_handle.setdefault(h, []).append((b, i))
    for h, entries in by_handle.items():
        # later block first, then file order within the block
        entries.sort(key=lambda bi: (-bi[0], bi[1]))
        keep_idx.update(i for _, i in entries[:keep])
    drop_idx = {i for i, _, _ in pending} - keep_idx

    if dry_run:
        print(f"dry run: would keep {len(keep_idx)} pending urls, drop "
              f"{len(drop_idx)} (and {len(finished)} finished) from {path}")
        return len(keep_idx), len(drop_idx)

    out, dropped_lines, last_comment = [], [], None
    for i, line in enumerate(lines):
        if line.strip().startswith("#"):
            last_comment = line
        if i in finished or i in drop_idx:
            if i in drop_idx:
                if last_comment and (not dropped_lines or dropped_lines[-1] != last_comment):
                    dropped_lines.append(last_comment)
                    last_comment = None
                dropped_lines.append(line)
            continue
        out.append(line)
    Path(path).write_text("\n".join(out) + "\n")
    if dropped_lines:
        with Path(pruned_path or "urls.pruned.txt").open("a") as fh:
            fh.write("\n".join(dropped_lines) + "\n")
    print(f"kept {len(keep_idx)} pending urls (newest {keep} per creator), "
          f"dropped {len(drop_idx)} to {pruned_path or 'urls.pruned.txt'}, "
          f"removed {len(finished)} finished")
    return len(keep_idx), len(drop_idx)
```

Add `import re` to `cli.py`'s imports. Parser in `main()`:

```python
    p = sub.add_parser("prune-urls",
                       help="cap each creator's pending backlog at its newest N reels")
    p.add_argument("file", nargs="?", default="urls.txt")
    p.add_argument("--keep", type=int, default=50)
    p.add_argument("--dry-run", action="store_true")
```

dispatch: `elif args.cmd == "prune-urls": prune_urls(conn, args.file, args.keep, args.dry_run)`.

- [ ] **Step 4: Run** → `prune-urls checks passed`.
- [ ] **Step 5: Commit** — `git add test_prune_urls.py ingest/cli.py && git commit -m "prune-urls: cap each creator's pending backlog at its newest N"`

---

### Task 9: Docs, then try it for real

**Files:**
- Modify: `README.md` (setup + run sections), `.env.example`

- [ ] **Step 1: `.env.example`** add under the optional overrides: `# FIRST_RUN_LIMIT=50`, `# DAILY_REEL_CAP=200`, `# BLOCK_COOLOFF_HOURS=12`; change the `COOKIES_BROWSER` comment to say it only feeds the logged-in profile used by `collect`/`run`.
- [ ] **Step 2: README** — in the pipeline diagram replace `fetch (yt-dlp)` with `fetch (browser)`; add a short "Two browser profiles" paragraph (what `.pw-profile` and `.pw-anon` are, that `.pw-anon` is never logged in, that `.blocked-until` stops runs and can be deleted by hand once you've checked Instagram in Safari); mention `ingest prune-urls`.
- [ ] **Step 3: Reinstall + all tests** — `.venv/bin/pip install -e . -q` then `for t in test_pace test_breaker test_reelpage test_prune_urls test_frames test_extract; do .venv/bin/python $t.py || break; done`.
- [ ] **Step 4: Prune** — `.venv/bin/ingest prune-urls --dry-run` (expect ~5,000 kept / ~9,100 dropped), then `.venv/bin/ingest prune-urls`.
- [ ] **Step 5: One reel end to end** — `.venv/bin/ingest url https://www.instagram.com/reel/DdRdwzPuqlV/` — a Chromium window opens on the reel, closes; log shows `ok: ...`; `sqlite3 reels.db "select status, reviewer_handle, duration_seconds, substr(raw_metadata,1,40) from posts where shortcode='DdRdwzPuqlV'"` shows `ok|laoc.eats|35.7|{"id": "DdRdwzPuqlV", "channel": "laoc.eats"`.
- [ ] **Step 6: Commit** — `git commit -am "docs: two browser profiles, the breaker, prune-urls"`.
- [ ] **Step 7: Short run** — in Terminal.app (cookie borrowing needs its Full Disk Access): `./run-ingest.sh` for a couple of bouts, watch for `borrowed ... cookies` only on an empty profile, the anon window opening for reels, and no `BLOCKED` line; stop with Ctrl-C.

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
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from . import pace
from .breaker import Blocked

ANON_PROFILE_DIR = Path(".pw-anon")

# Logged out the page says "Post isn't available"; logged in, "Sorry, this
# page isn't available." Match the part they share. Some removed or hidden
# reels say "This content is unavailable" instead, and say it in the page
# title: read as "unknown", two creators' worth of them stopped two runs in a
# row as a block (2026-10-11, -12). The title is matched only where it starts,
# so a caption quoted in "x on Instagram: ..." can never match.
UNAVAILABLE_RE = re.compile(r"isn.t available|not available|content is unavailable|page not found", re.I)
UNAVAILABLE_TITLE_RE = re.compile(r"\s*(this content is unavailable|page not found)", re.I)
# Reels no logged-out visitor can see, however often asked: age-gated ones
# (bars, breweries -- common in food reviews) and private profiles' posts.
# Texts as served 2026-09-23.
RESTRICTED_RE = re.compile(
    r"age-restricted|people under 18 can.t see|this (profile|account) is private", re.I)
CHALLENGE_RE = re.compile(r"try again later|wait a few minutes|suspicious|confirm it.s you", re.I)


class ReelUnavailable(Exception):
    """This reel, not the session: deleted, private or age-gated, an image
    post, or a page that could not be read. `outcome` is one of unavailable
    / restricted / no_video / unknown. Recorded as fetch_failed on the post
    row, never fatal."""

    def __init__(self, outcome: str, detail: str = ""):
        super().__init__(f"{outcome}: {detail}" if detail else outcome)
        self.outcome = outcome


def classify(url: str, text: str, has_post: bool, has_login_form: bool = False,
             status: int | None = None, title: str = "") -> str:
    """What kind of page came back. Block signals are checked first: a
    challenge page can carry leftover state that looks like a post.

    Challenge *wording* only counts on a page without the post, though. A
    reel's caption or comments can say "try again later" or "suspicious";
    a real challenge page does not carry the reel. The redirect and the 429
    are unambiguous and count everywhere."""
    path = urlparse(url).path
    if "/challenge" in path or status == 429:
        return "challenge"
    if not has_post and CHALLENGE_RE.search(text or ""):
        return "challenge"
    if path.startswith("/accounts/login") or has_login_form:
        return "login_wall"
    if has_post:
        return "ok"
    # before "unavailable": these used to fall through to "unknown", which
    # counts toward the streak that stops the run -- a creator with a few
    # age-gated reels in a row could halt it for 12h over nothing.
    if RESTRICTED_RE.search(text or ""):
        return "restricted"
    if UNAVAILABLE_RE.search(text or "") or UNAVAILABLE_TITLE_RE.match(title or ""):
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
    """The keys the rest of the pipeline reads (finish_one, db.meta_fields),
    named as yt-dlp named them so nothing downstream changes, plus the
    whole post object under `ig` -- stored minus its bulky parts
    (db.slim_meta)."""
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


_INSTAGRAM = re.compile(r"(^|\.)instagram\.com$")


def ensure_logged_out(ctx) -> bool:
    """Remove any Instagram login from this browser. Returns True if there
    was one.

    Nothing in this code ever logs this profile in, but its window sits on
    Instagram reel pages that invite you to, and on 2026-09-21 someone did:
    every reel after that was fetched on the account -- ~1,600 of them over
    2.5 days, the exact load this profile exists to keep off it -- and
    nothing noticed. Every Instagram cookie goes, not just sessionid: the
    device ids were tied to the account the moment it logged in.
    """
    if not any(c["name"] == "sessionid" and c.get("value")
               for c in ctx.cookies("https://www.instagram.com")):
        return False
    ctx.clear_cookies(domain=_INSTAGRAM)
    print("WARNING: the anonymous reel browser (.pw-anon) was logged in to "
          "Instagram -- removed that login. Don't sign in in that window; the "
          "account's window is `ingest login`.", file=sys.stderr, flush=True)
    return True


@contextmanager
def anon_page():
    """A page in the never-logged-in profile. Persistent so its device
    cookies stay put across bouts -- a client that keeps its identity, as
    opposed to one that changes shape every few minutes."""
    from playwright.sync_api import sync_playwright  # lazy: heavy import
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(ANON_PROFILE_DIR), headless=False)
        try:
            ensure_logged_out(ctx)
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


def dismiss_signup(page, wait: tuple[float, float] = (0.6, 2.0),
                   appear_ms: int = 4000) -> bool:
    """Close the logged-out "Never miss a post" modal the way a person
    does: a beat to take it in, then its X. Returns True if there was one.

    Escape does nothing to it -- this used to press Escape, and the modal
    sat over every reel for the whole run until someone watching noticed
    (2026-09-23). It is up within ~2s of the page loading.
    """
    close = page.locator('[role="dialog"] svg[aria-label="Close"]').first
    try:
        close.wait_for(state="visible", timeout=appear_ms)
    except Exception:
        return False                  # no modal this time
    page.wait_for_timeout(pace.jitter(*wait) * 1000)
    try:
        close.click(timeout=3000)
    except Exception:
        return False                  # cosmetic: the download does not need it gone
    return True


def fetch_reel(page, url: str, dwell: tuple[float, float] = (3.0, 8.0)) -> tuple[dict, bytes]:
    """Load the reel page, read its post object, download the MP4 in-page.

    Returns (post object, mp4 bytes). Raises Blocked on a login wall or
    challenge (the session, not the reel), ReelUnavailable otherwise.
    """
    # Checked per reel, not only when the browser opens: the login on Sep 21
    # happened mid-bout, with this window open between two reels.
    ensure_logged_out(page.context)
    try:
        resp = page.goto(url, wait_until="load")
    except Exception as e:
        raise ReelUnavailable("unknown", f"navigation failed: {e}") from None
    status = resp.status if resp else None
    page.wait_for_timeout(1500)  # late client-side redirects (login/challenge) land here

    from .fetch import parse_shortcode  # local: fetch imports this module
    code = parse_shortcode(page.url) or parse_shortcode(url)
    post = _find_post_in_page(page, code) if code else None
    text = _page_text(page)
    try:
        title = page.title()
    except Exception:
        title = ""
    outcome = classify(page.url, text, post is not None,
                       page.locator('input[name="username"]').count() > 0, status, title)
    if outcome in ("login_wall", "challenge"):
        # What tripped it, kept: the one reel that stopped three days running
        # left nothing to go on but the word "challenge".
        m = CHALLENGE_RE.search(text or "")
        shot = Path(f"reel-debug-{code or 'unknown'}.png")
        try:
            page.screenshot(path=str(shot))
        except Exception:
            shot = None
        raise Blocked(f"{outcome} at {page.url} (HTTP {status}"
                      + (f", text {m.group(0)!r}" if m else "")
                      + (f", screenshot {shot}" if shot else "") + ")", "anon")
    if outcome == "unknown":
        # A page classify knew nothing about: keep what it said, so the next
        # new kind of page can be read off the post row, not guessed at.
        raise ReelUnavailable(outcome, f"{page.url} (title {title[:100]!r}, "
                                       f"text {' '.join(text.split())[:200]!r})")
    if outcome != "ok":
        raise ReelUnavailable(outcome, page.url)

    # The logged-out signup modal: a person closes it, then watches a bit.
    dismiss_signup(page)
    page.wait_for_timeout(pace.jitter(*dwell) * 1000)

    video = pick_video(post.get("video_versions") or [])
    try:
        b64 = page.evaluate(_DOWNLOAD_JS, video["url"])
    except Exception as e:
        raise ReelUnavailable("unknown", f"in-page download failed: {e}") from None
    return post, base64.b64decode(b64)


def avatar_from_page(page, handle: str, wait_ms: int = 5000) -> bytes | None:
    """The profile photo on a loaded, logged-out profile page, or None.

    The header's <img alt="<handle>'s profile picture"> is 150px -- the same
    as 14 of the site's hand-added logos, and more than the 88px the app ever
    draws an avatar at. (og:image is only 100px.) Downloaded inside the
    page, like reel videos: the request is the browser's own.
    """
    img = page.locator(f'img[alt="{handle}\'s profile picture"]').first
    try:
        img.wait_for(state="attached", timeout=wait_ms)
    except Exception:
        return None
    src = img.get_attribute("src")
    if not src:
        return None
    try:
        return base64.b64decode(page.evaluate(_DOWNLOAD_JS, src))
    except Exception:
        return None


def fetch_avatar(page, handle: str) -> bytes | None:
    """Open https://www.instagram.com/<handle>/ logged out and return the
    profile photo (see avatar_from_page). Raises Blocked on a login wall or
    challenge, like a reel page; None for a missing or photo-less profile."""
    ensure_logged_out(page.context)
    resp = page.goto(f"https://www.instagram.com/{handle}/", wait_until="load")
    page.wait_for_timeout(1500)
    path = urlparse(page.url).path
    if "/challenge" in path or (resp and resp.status == 429) or path.startswith("/accounts/login"):
        raise Blocked(f"profile page for @{handle}: {page.url} (HTTP {resp.status if resp else None})", "anon")
    return avatar_from_page(page, handle)

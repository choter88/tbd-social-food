"""Stage 3 of creator discovery: one Instagram profile page per candidate.

Loads https://www.instagram.com/<handle>/ in the same borrowed-cookie
Chromium that `ingest collect` uses, captures the JSON the page fetches
for itself (bio, follower count, avatar URL, recent posts with captions
and the paid-partnership flag), scrolls until ~30 posts are captured, and
downloads the avatar inside the same session.

Why capture XHR rather than scrape the DOM: the caption, the paid-
partnership flag and the co-author list are in the JSON and not on the
grid. Why the loose field matching in walk(): Instagram has renamed these
fields before (shortcode -> code, taken_at_timestamp -> taken_at) and will
again; matching on "a dict with a caption and a code" survives that.

This is the only discovery stage that talks to Instagram. It is paced,
resumable per handle, runs only in person hours, and on a login wall or
checkpoint raises breaker.Blocked like collect does, so the same cool-off
file keeps the nightly run from starting into the same block.
"""

import os
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import collect, pace
from .breaker import Blocked

AVATARS = Path("media/avatars")
POSTS_WANTED = int(os.environ.get("PROFILE_POSTS", "30"))
IDLE_ROUNDS = 6
# Person hours for this command: refuses to start outside them, stops when
# it crosses the end. Fixed rather than drawn like cmd_run's -- this is run
# by hand, in sittings, and a person can read a clock.
WAKE, BED = 7.0, 18.0


def walk(obj, user: dict, posts: dict) -> None:
    """Pull the profile's user record and every post node out of any JSON
    shape. First user record wins; posts key on shortcode."""
    if isinstance(obj, dict):
        if "biography" in obj and "username" in obj and not user:
            user.update(obj)
        code = obj.get("code") or obj.get("shortcode")
        if isinstance(code, str) and ("caption" in obj or "edge_media_to_caption" in obj):
            posts.setdefault(code, obj)
        for v in obj.values():
            walk(v, user, posts)
    elif isinstance(obj, list):
        for v in obj:
            walk(v, user, posts)


def _caption(node: dict) -> str:
    cap = node.get("caption")
    if isinstance(cap, dict):
        return cap.get("text") or ""
    if isinstance(cap, str):
        return cap
    edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
    return ((edges[0].get("node") or {}).get("text") or "") if edges else ""


def _taken_at(node: dict) -> int:
    return int(node.get("taken_at") or node.get("taken_at_timestamp") or 0)


def post_record(code: str, node: dict) -> dict:
    ts = _taken_at(node)
    return {
        "code": code,
        "date": datetime.fromtimestamp(ts, timezone.utc).date().isoformat() if ts else None,
        "caption": _caption(node),
        "paid_partnership": bool(node.get("is_paid_partnership") or node.get("sponsor_tags")),
        "coauthors": [u["username"] for u in node.get("coauthor_producers") or []
                      if isinstance(u, dict) and u.get("username")],
    }


def user_record(user: dict) -> dict:
    followed = user.get("edge_followed_by") or {}
    return {
        "username": user.get("username"),
        "full_name": user.get("full_name"),
        "bio": user.get("biography") or "",
        "followers": user.get("follower_count") or followed.get("count"),
        "external_url": user.get("external_url"),
        "private": bool(user.get("is_private")),
        "avatar_url": user.get("profile_pic_url_hd") or user.get("profile_pic_url"),
    }


def fetch_profile(page, handle: str, wait: int) -> dict:
    """Load one profile and capture what the page fetches for itself."""
    pending = []

    def on_response(resp):
        if resp.request.resource_type in ("xhr", "fetch") and "instagram.com" in resp.url:
            pending.append(resp)

    user, posts = {}, {}

    def drain():
        # Bodies are read here, outside the event handler, and only while
        # the page is still on this profile -- navigating away drops them.
        while pending:
            r = pending.pop()
            try:
                walk(r.json(), user, posts)
            except Exception:
                pass  # not JSON, or not ours

    page.on("response", on_response)
    try:
        print(f"@{handle}: opening (up to {wait}s)", file=sys.stderr)
        page.goto(f"https://www.instagram.com/{handle}/")
        try:
            page.wait_for_selector(collect.POST_LINKS, timeout=wait * 1000)
        except Exception:
            outcome, why = collect.diagnose(page)
            if outcome in ("challenge", "login_wall"):
                raise Blocked(why, "account") from None
            raise RuntimeError(why) from None
        drain()
        box = page.viewport_size or {"width": 1280, "height": 720}
        page.mouse.move(box["width"] / 2, box["height"] / 2)
        idle = 0
        while len(posts) < POSTS_WANTED and idle < IDLE_ROUNDS:
            before = len(posts)
            page.mouse.wheel(0, random.uniform(1200, 1900))
            page.wait_for_timeout(pace.jitter(1.2, 2.5) * 1000)
            drain()
            idle = idle + 1 if len(posts) == before else 0
            print(f"\r@{handle}: {len(posts)} posts", end="", file=sys.stderr)
        if not user:
            # No user JSON seen (shape changed again?): the page's own meta
            # tags still carry the avatar and a one-line bio.
            user = {"username": handle,
                    "biography": page.locator('meta[property="og:description"]')
                                     .first.get_attribute("content") or "",
                    "profile_pic_url": page.locator('meta[property="og:image"]')
                                           .first.get_attribute("content")}
    finally:
        page.remove_listener("response", on_response)
    rec = user_record(user)
    rec["username"] = rec["username"] or handle
    newest_first = sorted(posts.items(), key=lambda kv: _taken_at(kv[1]), reverse=True)
    rec["posts"] = [post_record(c, n) for c, n in newest_first][:POSTS_WANTED]
    print(f"\r@{handle}: {len(rec['posts'])} posts, {rec['followers']} followers",
          file=sys.stderr)
    return rec


def save_avatar(ctx, url: str, handle: str) -> Path:
    """Download the avatar through the browser context (same cookies), so the
    signed CDN URL is used once, now, and never stored."""
    AVATARS.mkdir(parents=True, exist_ok=True)
    out = AVATARS / f"{handle}.jpg"
    resp = ctx.request.get(url)
    if not resp.ok:
        raise RuntimeError(f"avatar download failed: HTTP {resp.status}")
    out.write_bytes(resp.body())
    return out


def in_person_hours() -> bool:
    return pace.night_length(datetime.now(), WAKE, BED) == 0


def fetch_all(handles: list[str], browser: str | None, on_done) -> None:
    """One browser session for every handle; `on_done` fires after each so a
    killed run keeps what it fetched. Stops -- does not skip -- on leaving
    person hours. A login wall or checkpoint is recorded on that handle and
    re-raised as Blocked for the caller to trip the breaker.

    Session rules are collect's: borrow Safari's cookies only into an empty
    profile (re-injecting them over a live session rotates the device
    identity Instagram watches), and never scroll logged out.
    """
    from playwright.sync_api import sync_playwright  # lazy: heavy import

    if not in_person_hours():
        print(f"outside person hours ({WAKE:.0f}:00-{BED:.0f}:00) -- not starting",
              file=sys.stderr)
        return
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(collect.PROFILE_DIR), headless=False)
        if browser and not collect.has_session(ctx):
            try:
                cookies = collect.browser_cookies(browser)
                ctx.add_cookies(cookies)
                print(f"borrowed {len(cookies)} Instagram cookies from {browser}", file=sys.stderr)
            except Exception as e:
                print(f"could not read {browser} cookies ({e})", file=sys.stderr)
        if not collect.has_session(ctx):
            ctx.close()
            raise collect.NotLoggedIn("the logged-in profile (.pw-profile/) has no Instagram "
                                      "session and none could be borrowed -- run "
                                      "`ingest login` once, then retry")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            for i, handle in enumerate(handles):
                if not in_person_hours():
                    print("person hours over -- stopping; rerun tomorrow", file=sys.stderr)
                    break
                if i:
                    lo = float(os.environ.get("PROFILE_PAUSE_MIN", "20"))
                    hi = float(os.environ.get("PROFILE_PAUSE_MAX", "40"))
                    pause = pace.jitter(lo, hi)
                    print(f"pausing {pause:.0f}s", file=sys.stderr)
                    page.wait_for_timeout(pause * 1000)
                try:
                    profile = fetch_profile(page, handle, wait=30)
                except Blocked as e:
                    print(f"@{handle}: BLOCKED -- {e}", file=sys.stderr)
                    on_done(handle, None, None, f"blocked: {e}")
                    raise
                except Exception as e:
                    print(f"@{handle}: FAILED -- {e}", file=sys.stderr)
                    on_done(handle, None, None, str(e)[:500])
                    continue
                avatar = None
                if profile.get("avatar_url"):
                    try:
                        avatar = save_avatar(ctx, profile["avatar_url"], handle)
                    except Exception as e:
                        print(f"@{handle}: avatar failed -- {e}", file=sys.stderr)
                on_done(handle, profile, avatar, None)
        finally:
            ctx.close()

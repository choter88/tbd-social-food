"""Collect every reel URL from a creator's profile: `ingest collect <handle>`.

yt-dlp can't enumerate an Instagram profile (its profile extractor is broken
upstream), so this drives a real, visible Chromium through the same
scroll-and-collect a human does on the /reels/ tab. Instagram virtualizes
the grid — tiles scrolled off-screen leave the DOM — so URLs are accumulated
during the scroll, not grabbed once at the end.

Logging in inside this browser is often the hard part (2FA codes that never
arrive), so by default the session is borrowed from a browser you're already
logged into: yt-dlp reads that cookie store — the same mechanism fetching
uses — and the cookies are injected into the Playwright context. Falls back
to whatever session .pw-profile/ holds (gitignored, like cookies), so a
manual one-time login in the window still works if cookie import can't.

URLs print to stdout, progress to stderr, so `ingest collect somehandle
>> urls.txt` composes cleanly.
"""

import os
import random
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from . import pace
from .breaker import Blocked

PROFILE_DIR = Path(".pw-profile")

# Match on the href shape anywhere on the page rather than on Instagram's
# container structure — scoping this to <main> looked reasonable and was
# already wrong once.
POST_LINKS = 'a[href*="/reel/"], a[href*="/p/"]'

# Profile grids link as /<handle>/reel/<code>/, not /reel/<code>/, so pull the
# shortcode out of whatever path shape Instagram used and rebuild a canonical
# URL. Dedup keys on the shortcode too — the same reel reached by two path
# forms is one reel.
SHORTCODE_RE = re.compile(r"/(?:reel|reels|p)/([A-Za-z0-9_-]+)")

# Give up after this many consecutive scroll rounds with no new URLs. Each
# idle round also backs off (1s, 2s, 3s...), so this is ~40s of patience
# rather than ~10s: Instagram can be slow to serve the next page, and a
# short fuse silently truncates a catalog and reports it as complete.
IDLE_ROUNDS = 8

# On a repeat visit, stop once this many consecutive already-known reels turn
# up. Not 1: Instagram lets a creator pin up to 3 posts to the top of their
# grid, and a pinned old reel would otherwise end the scroll immediately.
KNOWN_RUN_TO_STOP = 8

# How many recent reels to take from a creator we have never harvested.
# The newest 50: at 300 across a 130-creator roster the backlog ran to 14k
# reels and the fetch rate to 1,900 a day, which is what got the account a
# checkpoint. A deliberate backfill is `collect --deep` / `--limit`, not
# the default. Env-overridable for that reason too.
FIRST_RUN_LIMIT = int(os.environ.get("FIRST_RUN_LIMIT", "50"))


def browser_cookies(browser: str) -> list[dict]:
    """Instagram cookies from a local browser, in Playwright's format.

    Reuses yt-dlp's cookie extraction rather than reimplementing Safari's
    binarycookies format and Chrome's keychain decryption. On macOS this
    needs Full Disk Access for the *terminal running it* — Safari's cookie
    store is protected, and permissions apply per-application.
    """
    from yt_dlp.cookies import extract_cookies_from_browser

    jar = extract_cookies_from_browser(browser)
    out = []
    for c in jar:
        if "instagram.com" not in c.domain:
            continue
        out.append({
            "name": c.name,
            "value": c.value,
            "domain": c.domain,
            "path": c.path,
            # Playwright wants -1 for session cookies, not None
            "expires": c.expires or -1,
            "httpOnly": bool(c.has_nonstandard_attr("HttpOnly")),
            "secure": bool(c.secure),
            "sameSite": "Lax",
        })
    return out


class NotLoggedIn(RuntimeError):
    """The logged-in profile has no session and none could be borrowed.
    Not a block -- nothing to cool off from -- but a run must not scroll
    logged out: Instagram shows a logged-out visitor 12 tiles and no more,
    which reads as "caught up" and quietly collects nothing."""


def has_session(ctx) -> bool:
    """A live Instagram login in this profile: the sessionid cookie."""
    return any(c["name"] == "sessionid" and c["value"]
               for c in ctx.cookies("https://www.instagram.com"))


def _bring_to_front(playwright, page) -> None:
    """Playwright's Chromium is launched as a background process, so its
    window opens behind whatever is frontmost -- and invisibly, if that is
    a full-screen app. `open` on the running bundle activates it the way
    clicking its Dock icon would."""
    import subprocess
    try:
        page.bring_to_front()
        exe = Path(playwright.chromium.executable_path)
        app = next(q for q in exe.parents if q.suffix == ".app")
        subprocess.run(["open", str(app)], capture_output=True, timeout=10)
    except Exception:
        pass  # cosmetic: the window is there either way


def login(timeout_s: int = 300) -> bool:
    """`ingest login`: open the logged-in profile at Instagram's login page
    and wait for you to sign in there. The session then persists in
    .pw-profile/ and nothing needs borrowing from Safari again.

    Nothing is typed for you -- 2FA and all, it is your login in your
    window. Returns True once a sessionid cookie appears.
    """
    from playwright.sync_api import sync_playwright  # lazy: heavy import
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False)
        try:
            if has_session(ctx):
                print("already logged in (.pw-profile/ has a session)", file=sys.stderr)
                return True
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.instagram.com/accounts/login/")
            _bring_to_front(p, page)
            print(f"log in to Instagram in the window that just opened "
                  f"(waiting up to {timeout_s // 60} min)...", file=sys.stderr)
            try:
                for _ in range(timeout_s // 2):
                    page.wait_for_timeout(2000)
                    if has_session(ctx):
                        # let the post-login redirect land before closing
                        page.wait_for_timeout(4000)
                        print("logged in -- session saved in .pw-profile/", file=sys.stderr)
                        return True
            except Exception:
                pass  # window closed by hand: same as no login
            print("no login seen -- nothing saved", file=sys.stderr)
            return False
        finally:
            ctx.close()


def diagnose(page) -> tuple[str, str]:
    """Why didn't the grid appear? These failures look identical from a
    selector timeout and need completely different fixes. Returns
    (outcome, message); challenge and login_wall mean the session, not
    the profile, and the caller stops the run on them."""
    path = urlparse(page.url).path
    if "/challenge" in path:
        return "challenge", ("Instagram interrupted with a security checkpoint. Open "
                             "instagram.com in your normal browser and clear it there — "
                             "do not retry this until you have.")
    # Logged out, a profile URL redirects to the landing page: /accounts/login
    # when the browser has no remembered accounts, plain / when it has some
    # (chips to pick from, no username field). Both are the login wall --
    # the Sep 17 run read the second as "no post links" ten times over.
    if (path.startswith("/accounts/login") or path in ("", "/")
            or page.locator('input[name="username"]').count()):
        return "login_wall", ("Instagram served its login page — the session didn't carry. "
                              f"(url: {page.url})")
    if page.locator("text=/Sorry, this page/i").count():
        return "unavailable", f"Instagram says this page isn't available (url: {page.url})"
    # Show real hrefs rather than guessing at the shape they changed to.
    sample = page.eval_on_selector_all(
        'a[href*="reel"], a[href*="/p/"]',
        "els => els.slice(0, 3).map(e => e.getAttribute('href'))")
    if sample:
        return "unknown", (f"the page has post-ish links that {POST_LINKS} doesn't match "
                           f"— sample hrefs: {sample}")
    return "unknown", (f"the page loaded with no post links at all (url: {page.url}) — "
                       "private account, no reels posted, or Instagram changed its "
                       f"layout again (selector: {POST_LINKS})")

def scroll_profile(page, handle: str, limit: int | None, wait: int,
                   known: frozenset = frozenset()) -> tuple[list[str], str | None]:
    """Scroll one creator's reels tab. Returns (new URLs newest-first, newest
    shortcode seen).

    `known` holds shortcodes already in the database. Since a profile grid is
    newest-first, a run of consecutive known reels means we have caught up on
    this creator, so the scroll stops there instead of walking the whole
    profile. The newest shortcode is returned whether or not it was new, so
    the watermark still advances on a run that finds nothing.
    """
    urls: list[str] = []  # discovery order == grid order == newest first
    seen: set[str] = set()
    newest: str | None = None
    known_run = 0
    print(f"@{handle}: opening (up to {wait}s)", file=sys.stderr)
    page.goto(f"https://www.instagram.com/{handle}/reels/")
    try:
        page.wait_for_selector(POST_LINKS, timeout=wait * 1000)
    except Exception:
        outcome, why = diagnose(page)
        shot = Path(f"collect-debug-{handle}.png")
        page.screenshot(path=str(shot))
        if outcome in ("challenge", "login_wall"):
            raise Blocked(f"{why}  (screenshot: {shot})", "account") from None
        raise RuntimeError(f"{why}  (screenshot: {shot})") from None

    # Put the cursor over the grid before scrolling: mouse.wheel dispatches
    # wherever the pointer happens to be, and it starts at (0, 0) — over the
    # left nav, not the content.
    box = page.viewport_size or {"width": 1280, "height": 720}
    page.mouse.move(box["width"] / 2, box["height"] / 2)

    idle = 0
    while idle < IDLE_ROUNDS and (limit is None or len(seen) < limit):
        hrefs = page.eval_on_selector_all(
            POST_LINKS, "els => els.map(e => e.getAttribute('href'))")
        before = len(seen)
        caught_up = False
        for href in hrefs:
            m = SHORTCODE_RE.search(href or "")
            if not m or m.group(1) in seen:
                continue
            code = m.group(1)
            seen.add(code)
            if newest is None:
                newest = code  # first tile in grid order == most recent reel
            if code in known:
                known_run += 1
                if known_run >= KNOWN_RUN_TO_STOP:
                    caught_up = True
                    break
            else:
                known_run = 0
                urls.append(f"https://www.instagram.com/reel/{code}/")
        if caught_up:
            print(f"\r@{handle}: {len(urls)} new "
                  f"(caught up: hit {KNOWN_RUN_TO_STOP} already-ingested reels)",
                  file=sys.stderr)
            return (urls[:limit] if limit else urls), newest
        if len(seen) == before:
            idle += 1
            # Nothing new: Instagram is probably still fetching the next
            # page. Back off progressively instead of spinning — this is
            # the difference between a slow profile and an exhausted one.
            page.wait_for_timeout(1000 * idle)
        else:
            idle = 0
        print(f"\r@{handle}: {len(seen)} urls", end="", file=sys.stderr)
        # Human-ish scrolling: variable distance, variable pause. Keep the
        # step to ~2-3 grid rows (a reel tile runs ~570px tall) — the grid
        # is virtualized, so a longer jump can scroll past rows that were
        # never in the DOM at sample time, losing them silently.
        step = random.uniform(1200, 1900)
        if random.random() < 0.2:
            # People overshoot and scroll back. Do it inside one round and
            # add the distance back onto the step: a round that ends higher
            # than it started shows no new tiles, which the idle counter
            # would read as an exhausted profile and quietly cut the scroll
            # short.
            back = random.uniform(200, 500)
            page.mouse.wheel(0, -back)
            page.wait_for_timeout(random.uniform(300, 900))
            step += back
        page.mouse.wheel(0, step)
        page.wait_for_timeout(pace.jitter(1.2, 2.5) * 1000)

    # Say which way the loop ended: hitting the cap means there is more to
    # get with a bigger --limit; going idle means either the catalog ran out
    # or the profile is slower than IDLE_ROUNDS allows for.
    hit_limit = limit is not None and len(seen) >= limit
    why = "reached limit" if hit_limit else f"no new posts after {IDLE_ROUNDS} tries"
    print(f"\r@{handle}: {len(urls)} new of {len(seen)} seen ({why})",
          file=sys.stderr)
    return (urls[:limit] if limit else urls), newest


def collect(plan: list[tuple], browser: str | None = None,
            known: frozenset = frozenset(), on_done=None) -> tuple[dict, dict, dict]:
    """Collect reel URLs. Returns ({handle: urls}, {handle: newest}, {handle: error}).

    `plan` is a list of (handle, limit) — the caller decides how deep to go
    for each creator based on whether it has been harvested before.

    `on_done(handle, urls, watermark)`, if given, fires after each creator
    finishes — not just once at the very end. A multi-creator run can take
    a long time, and without this, killing it mid-run (or it dying to a
    crash) loses every creator's results, not just the one in progress:
    nothing hit disk or the database yet. Hit this for real once already.

    All handles share one browser session — relaunching per creator would be
    both slower and a stranger pattern to watch from the outside. One bad
    handle (typo, private, deleted) is recorded and skipped, never fatal:
    the same reason `batch` swallows per-URL failures.
    """
    from playwright.sync_api import sync_playwright  # lazy: heavy import

    results: dict[str, list[str]] = {}
    watermarks: dict[str, str | None] = {}
    errors: dict[str, str] = {}
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False)
        borrowed = 0
        # Borrow a session only into an empty profile. Re-injecting Safari's
        # cookies every bout overwrote the device-identity cookies Instagram
        # had rotated in this profile, so one device id kept changing
        # fingerprint -- which is what a checkpoint looks for.
        session_ok = has_session(ctx)
        if browser and not session_ok:
            try:
                cookies = browser_cookies(browser)
                ctx.add_cookies(cookies)
                borrowed = len(cookies)
                print(f"borrowed {borrowed} Instagram cookies from {browser}",
                      file=sys.stderr)
            except Exception as e:
                # Not fatal: .pw-profile/ may already hold a good session from
                # an earlier manual login, so let the page load decide.
                print(f"could not read {browser} cookies ({e}); "
                      "falling back to the browser window's own session",
                      file=sys.stderr)
        elif session_ok:
            borrowed = 1  # the profile's own session: a short page wait is right
        if not has_session(ctx):
            ctx.close()
            raise NotLoggedIn("the logged-in profile (.pw-profile/) has no Instagram "
                              "session and none could be borrowed -- run "
                              "`ingest login` once, then retry")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        # A borrowed session only needs the page to load; without one you have
        # to log in by hand in the window, which takes as long as it takes.
        wait = 30 if borrowed else 180
        for i, (handle, limit) in enumerate(plan):
            if i:
                # Breather between creators, deliberately not zero. Widen via
                # COLLECT_PAUSE_MIN/MAX in .env if Instagram starts pushing
                # back — walking whole catalogs back to back is a heavy
                # pattern, heavier than fetching individual reels.
                lo = float(os.environ.get("COLLECT_PAUSE_MIN", "2"))
                hi = float(os.environ.get("COLLECT_PAUSE_MAX", "8"))
                pause = pace.jitter(lo, hi)
                print(f"pausing {pause:.0f}s before the next creator",
                      file=sys.stderr)
                page.wait_for_timeout(pause * 1000)
            try:
                urls, watermark = scroll_profile(page, handle, limit, wait, known)
            except Blocked:
                raise
            except Exception as e:
                errors[handle] = str(e)
                print(f"@{handle}: FAILED — {e}", file=sys.stderr)
                continue
            results[handle], watermarks[handle] = urls, watermark
            if on_done:
                on_done(handle, urls, watermark)
        ctx.close()
    return results, watermarks, errors

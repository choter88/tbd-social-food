"""Does Instagram's embed of a reel carry the video?

The site and the app show a reel only through Instagram's embed
(instagram.com/reel/<code>/embed/), and about a third of published reels
have no video there: a licensed track keeps the file out and leaves a still
that links to Instagram, or the reel is gone and the embed serves its broken
page. Checked 2026-10-13 over 40 published reels: 23 video, 13 still, 4
broken. A licensed track does not predict it (5 of 17 still had their
video), so the page itself is read: its own HTML, before any script runs.

One row per shortcode in `embeds` (schema v15), rechecked after
RECHECK_DAYS, because a music claim or a takedown changes a reel's embed.
`export-json` carries the state; the site's build turns image and broken
into the clip's `nv` flag.
"""

import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from . import pace, reelpage
from .breaker import UNKNOWN_STREAK_TO_TRIP, Blocked

EMBED_URL = "https://www.instagram.com/reel/{}/embed/"
STATES = ("video", "image", "broken", "unknown")
RECHECK_DAYS = 60
# An unknown answer (a page that could not be read) is tried again this many
# times before it waits for the recheck like any other row.
UNKNOWN_TRIES = 3
# Never more embed pages than this in a local day, whatever the backlog: the
# first pass over about 20,300 published reels takes about 17 days at 1,200 a
# day.
EMBEDS_PER_DAY = int(os.environ.get("EMBEDS_PER_DAY", "1200"))
# Embed pages per bout of `ingest run`, after its reels.
BOUT_EMBEDS = (8, 14)


def classify_embed(html: str) -> str:
    """What an embed page's own HTML says. A video first (the page's data
    names a video_url, and only a playable reel's page has one), then the
    broken page (it has no media at all), then the still. The video goes
    before the broken marker because that marker can sit in a playable page
    too, in a style rule or a template, and would read every reel as broken;
    a playable reel's page also carries the still, so the still alone is not
    enough for a video."""
    if "video_url" in html:
        return "video"
    if "EmbedBrokenMedia" in html:
        return "broken"
    if "EmbeddedMediaImage" in html:
        return "image"
    return "unknown"


def record(conn, sc: str, state: str, now: str, detail: str = "") -> None:
    """One check's answer, `now` in UTC ISO. An unknown never overwrites a
    state already known: a page that could not be read says nothing about the
    reel."""
    conn.execute(
        """INSERT INTO embeds (shortcode, state, checked_at, attempts, detail)
           VALUES (?, ?, ?, 1, ?)
           ON CONFLICT(shortcode) DO UPDATE SET
             state = CASE WHEN excluded.state = 'unknown' THEN embeds.state
                          ELSE excluded.state END,
             checked_at = excluded.checked_at,
             attempts = embeds.attempts + 1,
             detail = excluded.detail""",
        (sc, state, now, detail))
    conn.commit()


def _local_day(now: datetime) -> tuple[str, str]:
    """The local calendar day of `now` as [lo, hi) in UTC ISO, the format
    `checked_at` is kept in."""
    start = now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return (start.astimezone(timezone.utc).isoformat(timespec="seconds"),
            (start + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="seconds"))


def todo(conn, published: frozenset, now: datetime, limit: int) -> list[str]:
    """What to check next, at most `limit`: published reels never checked, or
    only ever unknown, tried fewer than UNKNOWN_TRIES times and last tried
    before today (local), in shortcode order (a stopped run picks up where it
    left off); then any checked more than RECHECK_DAYS ago, oldest first. An
    unknown is never tried twice in a local day, so every reel is loaded at
    most once a day and checked_today counts exactly what EMBEDS_PER_DAY caps.
    A reel no longer published is never checked."""
    if limit <= 0:
        return []
    rows = {r["shortcode"]: r for r in conn.execute(
        "SELECT shortcode, state, checked_at, attempts FROM embeds")}
    cutoff = (now - timedelta(days=RECHECK_DAYS)).astimezone(timezone.utc).isoformat(timespec="seconds")
    today, _ = _local_day(now)
    first = sorted(sc for sc in published if sc not in rows
                   or (rows[sc]["state"] == "unknown" and rows[sc]["attempts"] < UNKNOWN_TRIES
                       and rows[sc]["checked_at"] < today))
    taken = set(first)
    stale = sorted((rows[sc]["checked_at"], sc) for sc in published
                   if sc in rows and sc not in taken and rows[sc]["checked_at"] < cutoff)
    return (first + [sc for _, sc in stale])[:limit]


def checked_today(conn, now: datetime | None = None) -> int:
    """Embed pages checked so far in the local calendar day of `now`
    (checked_at is UTC ISO; the day boundary is local), as breaker.reels_today
    counts reel pages."""
    lo, hi = _local_day(now or datetime.now())
    return conn.execute(
        "SELECT COUNT(*) FROM embeds WHERE checked_at >= ? AND checked_at < ?",
        (lo, hi)).fetchone()[0]


def check(page, sc: str) -> str:
    """Load one reel's embed in the anonymous browser and classify the
    response's own HTML. Raises Blocked on a login wall, a challenge or a
    429, as a reel page does; anything else that goes wrong is "unknown"."""
    try:
        # Checked per page, as fetch_reel does: a login can happen mid-bout.
        # Inside the try because a closed browser window raises here too.
        reelpage.ensure_logged_out(page.context)
        resp = page.goto(EMBED_URL.format(sc), wait_until="domcontentloaded")
    except Exception:
        return "unknown"
    status = resp.status if resp else None
    path = urlparse(page.url).path
    if status == 429 or "/challenge" in path or path.startswith("/accounts/login"):
        raise Blocked(f"embed page for {sc}: {page.url} (HTTP {status})", "anon")
    try:
        return classify_embed(resp.text() if resp else "")
    except Exception:
        return "unknown"


def check_some(conn, published: frozenset, n: int, now_iso, say,
               browser=None, sleep=time.sleep) -> int:
    """Check up to `n` embeds (fewer once today's EMBEDS_PER_DAY is spent) in
    one anonymous-browser sitting, paced like reel pages (BATCH_SLEEP_MIN/MAX).
    Returns how many pages were loaded. Raises Blocked as fetch_urls does:
    straight from a wall, or after UNKNOWN_STREAK_TO_TRIP unreadable new
    pages in a row (retries aside). `browser` and `sleep` are for tests."""
    n = min(n, EMBEDS_PER_DAY - checked_today(conn))
    batch = todo(conn, published, datetime.now(timezone.utc), n)
    if not batch:
        return 0
    lo = float(os.environ.get("BATCH_SLEEP_MIN", "3"))
    hi = float(os.environ.get("BATCH_SLEEP_MAX", "5"))
    # A reel whose embed already came back unreadable failing again says
    # nothing about the session (as in fetch_urls: persistently unreadable
    # pages stopped two runs in a row as a false "block", 2026-10-11, -12), and
    # todo offers such a reel next to the never-checked ones. Such a retry
    # neither counts toward a streak nor ends one; any readable answer ends it.
    retries = {r[0] for r in conn.execute(
        "SELECT shortcode FROM embeds WHERE state = 'unknown'")}.intersection(batch)
    unknown = 0
    with (browser or reelpage.anon_page)() as page:
        for i, sc in enumerate(batch):
            if i:
                sleep(pace.jitter(lo, hi))
            state = check(page, sc)
            record(conn, sc, state, now_iso())
            say(f"   embed {sc}: {state}")
            if state != "unknown":
                unknown = 0
            elif sc not in retries:
                unknown += 1
            if unknown >= UNKNOWN_STREAK_TO_TRIP:
                raise Blocked(f"{unknown} embed pages in a row came back unreadable", "anon")
    return len(batch)

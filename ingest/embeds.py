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
# first pass is about 20,300 reels, so it takes a few days.
EMBEDS_PER_DAY = int(os.environ.get("EMBEDS_PER_DAY", "1200"))
# Embed pages per bout of `ingest run`, after its reels.
BOUT_EMBEDS = (8, 14)


def classify_embed(html: str) -> str:
    """What an embed page's own HTML says. The broken page first (it has no
    media at all), then a video (the page's data names a video_url; a
    playable reel's page also carries the still, so the still alone is not
    enough), then the still."""
    if "EmbedBrokenMedia" in html:
        return "broken"
    if "video_url" in html:
        return "video"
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

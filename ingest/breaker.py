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
# Any failure at all, unreadable or "unavailable", on reels never tried
# before. A new reel fails about 3% of the time (766 of 28,625 first tries by
# 2026-10-12), so six in a row is not chance -- and a block served as an
# "unavailable" page, which the streak above does not count, still stops the
# run. Age-gated and private reels are not failures of the page and count for
# neither.
FAILED_STREAK_TO_TRIP = 6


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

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
            db.upsert_post(conn, url=f"u/{sc}", shortcode=sc,
                           status="fetch_failed" if sc == "c" else "ok", fetched_at=ts)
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

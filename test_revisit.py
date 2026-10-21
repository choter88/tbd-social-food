"""`ingest run` visits a creator only once a new reel is likely, not daily.

Measured 2026-10-15: 58% of the daily profile scrolls found nothing new --
the median creator posts about once every few days, and the logged-in
account is the one identity that cannot be replaced.
Run with: python test_revisit.py"""

import contextlib
import io
import os
import tempfile
from datetime import date, timedelta
from pathlib import Path

from ingest import cli, collect, db

TODAY = date(2026, 10, 21)


def fresh_db():
    os.environ["REELS_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
    return db.connect()


def day(n: int) -> str:
    """The date n days before TODAY, as posts.upload_date stores it."""
    return (TODAY - timedelta(days=n)).isoformat()


def visited(conn, handle: str, days_ago: int) -> None:
    # noon UTC, so the visit lands on the same local date in any US/EU timezone
    db.record_creator_run(conn, handle, None, 0, day(days_ago) + "T12:00:00+00:00")


def posted(conn, handle: str, *days_ago: int) -> None:
    for n in days_ago:
        sc = f"{handle}{n}"
        db.upsert_post(conn, url=f"https://www.instagram.com/reel/{sc}/", shortcode=sc,
                       reviewer_handle=handle, upload_date=day(n), status="ok")
    conn.commit()


def test_rule() -> None:
    due = lambda rate, elapsed: cli.revisit_why(rate, elapsed, 1, 14)
    assert due(0.5, 2) == "expected"           # one reel expected by now
    assert due(0.5, 1) is None                 # half a reel: not yet
    assert due(3.0, 1) == "expected"           # prolific: every day
    assert due(3.0, 0) is None                 # but never twice in a day
    assert due(0.05, 13) is None               # one reel in 20 days: wait...
    assert due(0.05, 14) == "ceiling"          # ...but at most two weeks
    assert due(0.0, 14) == "ceiling"           # silent creators too


def test_posting_rate() -> None:
    last = TODAY
    assert cli.posting_rate([], last, 60) == 0
    # 6 reels in the last 60 days (one older, outside the window)
    dates = sorted(day(n) for n in (200, 55, 40, 30, 20, 10, 1))
    assert cli.posting_rate(dates, last, 60) == 6 / 60
    # the window ends at the last visit, which is all we know about: a
    # creator last seen ten days ago is not diluted by ten unseen days
    seen = sorted(day(n) for n in (200, 65, 50, 40, 30, 20, 10))
    assert cli.posting_rate(seen, TODAY - timedelta(days=10), 60) == 6 / 60
    # first harvested inside the window: FIRST_RUN_LIMIT reels reached back
    # only 25 days, so that is the span, not 60
    daily = sorted(day(n) for n in range(25))
    assert cli.posting_rate(daily, last, 60) == 25 / 24
    assert cli.posting_rate([day(0)], last, 60) == 1     # never divides by zero


def test_due_creators() -> None:
    conn = fresh_db()
    posted(conn, "daily", *range(1, 40))          # ~1 a day
    visited(conn, "daily", 1)
    posted(conn, "slow", 50, 40, 30, 20, 10)      # one every ten days
    visited(conn, "slow", 5)
    visited(conn, "silent", 13)                   # no reels at all
    posted(conn, "fresh_today", *range(1, 40))
    visited(conn, "fresh_today", 0)               # already seen today
    visited(conn, "dormant", 20)                  # silent, and past the ceiling
    conn.execute("INSERT INTO creators (handle, first_seen_at, last_run_found, "
                 "total_found) VALUES ('kept', 'x', 0, 0)")   # picked, never scrolled
    conn.commit()
    handles = ["daily", "slow", "silent", "fresh_today", "dormant", "kept", "brand_new"]

    due = cli.due_creators(conn, handles, TODAY)
    assert due == {"daily": "expected", "dormant": "ceiling",
                   "kept": "new", "brand_new": "new"}, due
    assert list(due) == ["daily", "dormant", "kept", "brand_new"]   # roster order

    # a few days on, the slow and silent ones come round
    later = cli.due_creators(conn, handles, TODAY + timedelta(days=5))
    assert later["slow"] == "expected" and later["silent"] == "ceiling"

    # both bounds are env-overridable; REVISIT_MAX_DAYS=1 is the old daily rule
    os.environ["REVISIT_MAX_DAYS"] = "1"
    try:
        assert set(cli.due_creators(conn, handles, TODAY)) == set(handles) - {"fresh_today"}
    finally:
        del os.environ["REVISIT_MAX_DAYS"]
    os.environ["REVISIT_MIN_DAYS"] = "2"
    try:
        assert "daily" not in cli.due_creators(conn, handles, TODAY)
    finally:
        del os.environ["REVISIT_MIN_DAYS"]

    # the run's plan is the due creators only, at the depth build_plan picks
    plan = cli.daily_plan(conn, handles, TODAY)
    assert sorted(plan) == sorted((h, collect.FIRST_RUN_LIMIT) for h in due)
    conn.close()


def test_status_shows_new_vs_old() -> None:
    conn = fresh_db()
    db.record_creator_run(conn, "slow", None, 0, cli.now_iso())   # just seen
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "creators.txt").write_text("# roster\ndaily\nslow\nbrand_new\n")
        os.chdir(tmp)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.cmd_status(conn)
        finally:
            os.chdir(cwd)
    text = out.getvalue()
    assert "2 of 3 creators due" in text, text          # slow was just seen
    assert "old rule: all 3" in text, text
    conn.close()


if __name__ == "__main__":
    test_rule()
    test_posting_rate()
    test_due_creators()
    test_status_shows_new_vs_old()
    print("revisit checks passed")

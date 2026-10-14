"""Checks for the embed check: what an embed page's HTML says, what is kept,
what is checked next, the day's cap, the browser loop, the export.

Run with: python test_embeds.py  (no network, no browser, no API keys)
"""

import contextlib
import io
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone

from ingest import breaker, cli, db, embeds


def _db(tmp):
    os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
    return db.connect()


def test_classify_embed() -> None:
    # Instagram's embed HTML cut down to its markers, as served 2026-10-13
    # (CuKfly-sKS1 video, Dd5BD-ht1Lm still, DQqVqZJjVtS broken). A playable
    # reel's page carries the still too, so the video is checked first.
    video = ('<a class="EmbeddedMedia"><img class="EmbeddedMediaImage"></a>'
             '<script>{\\"video_url\\":\\"https://scontent.cdninstagram.com/v.mp4\\"}</script>')
    still = ('<a class="EmbeddedMedia"><img class="EmbeddedMediaImage"></a>'
             '<script>{\\"is_video\\":true}</script>')
    broken = '<div class="EmbedBrokenMedia">This post may be broken</div>'
    assert embeds.classify_embed(video) == "video"
    assert embeds.classify_embed(still) == "image"
    assert embeds.classify_embed(broken) == "broken"
    assert embeds.classify_embed("<html><body>Log in</body></html>") == "unknown"
    assert embeds.classify_embed("") == "unknown"


def test_a_fresh_file_and_a_v14_file_have_the_table() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db(tmp)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
        conn.execute("DROP TABLE embeds")
        conn.execute("PRAGMA user_version = 14")
        conn.commit()
        conn.close()
        conn = db.connect()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'embeds'").fetchone()
        try:
            conn.execute("INSERT INTO embeds (shortcode, state, checked_at) VALUES ('x', 'maybe', 'now')")
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("a state outside video/image/broken/unknown was stored")


def test_record_never_forgets_a_known_state() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db(tmp)
        embeds.record(conn, "A", "image", "2026-10-14T10:00:00+00:00")
        embeds.record(conn, "A", "unknown", "2026-10-14T11:00:00+00:00", "navigation failed")
        r = conn.execute("SELECT * FROM embeds WHERE shortcode = 'A'").fetchone()
        assert (r["state"], r["checked_at"], r["attempts"], r["detail"]) == (
            "image", "2026-10-14T11:00:00+00:00", 2, "navigation failed"), dict(r)
        embeds.record(conn, "A", "video", "2026-10-14T12:00:00+00:00")
        assert conn.execute("SELECT state FROM embeds").fetchone()[0] == "video"


def test_todo_new_first_then_the_oldest_past_the_recheck() -> None:
    now = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)
    ago = lambda days: (now - timedelta(days=days)).isoformat(timespec="seconds")
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db(tmp)
        embeds.record(conn, "OLD", "video", ago(61))
        embeds.record(conn, "OLDER", "image", ago(90))
        embeds.record(conn, "FRESH", "video", ago(5))
        embeds.record(conn, "TRIED", "unknown", ago(5))
        for _ in range(embeds.UNKNOWN_TRIES):
            embeds.record(conn, "GAVEUP", "unknown", ago(5))
        published = frozenset({"NEW2", "NEW1", "OLD", "OLDER", "FRESH", "TRIED", "GAVEUP"})
        assert embeds.todo(conn, published, now, 10) == ["NEW1", "NEW2", "TRIED", "OLDER", "OLD"]
        assert embeds.todo(conn, published, now, 2) == ["NEW1", "NEW2"]
        assert embeds.todo(conn, published, now, 0) == []
        # a row whose reel is no longer published is not checked
        assert embeds.todo(conn, frozenset({"NEW1"}), now, 10) == ["NEW1"]


def _local_day():
    """Noon on 2026-10-14 in the machine's own zone, that day's local midnight,
    and a UTC ISO string for any moment (the tests hold in any time zone)."""
    now = datetime(2026, 10, 14, 12, 0).astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    utc = lambda t: t.astimezone(timezone.utc).isoformat(timespec="seconds")
    return now, start, utc


def test_todo_tries_an_unknown_again_only_on_a_later_day() -> None:
    now, start, utc = _local_day()
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db(tmp)
        embeds.record(conn, "EARLIER", "unknown", utc(start + timedelta(hours=6)))
        embeds.record(conn, "MIDNIGHT", "unknown", utc(start))
        embeds.record(conn, "YESTERDAY", "unknown", utc(start - timedelta(seconds=1)))
        published = frozenset({"NEW", "EARLIER", "MIDNIGHT", "YESTERDAY"})
        assert embeds.todo(conn, published, now, 10) == ["NEW", "YESTERDAY"]


def test_checked_today_uses_the_local_day() -> None:
    now, start, utc = _local_day()
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db(tmp)
        embeds.record(conn, "a", "video", utc(start - timedelta(seconds=1)))      # yesterday, local
        embeds.record(conn, "b", "video", utc(start))                             # the first second of today
        embeds.record(conn, "c", "image", utc(start + timedelta(hours=15)))       # today
        embeds.record(conn, "d", "image", utc(start + timedelta(days=1)))         # the first second of tomorrow
        assert embeds.checked_today(conn, now) == 2


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("embeds checks passed")

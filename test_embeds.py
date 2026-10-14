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


class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def text(self):
        return self._body


class _Ctx:
    """The browser context ensure_logged_out reads: never logged in."""

    def cookies(self, url):
        return []


class _Page:
    """A stand-in for a Playwright page: goto answers from a table of
    url -> (status, body, final url or None)."""

    def __init__(self, answers):
        self.answers, self.url, self.context, self.asked = answers, "", _Ctx(), []

    def goto(self, url, wait_until=None):
        status, body, final = self.answers[url]
        self.asked.append(url)
        self.url = final or url
        return _Resp(status, body)


def test_check_reads_the_response_and_stops_on_a_wall() -> None:
    u = embeds.EMBED_URL.format
    page = _Page({
        u("V"): (200, '{\\"video_url\\":\\"x\\"}', None),
        u("I"): (200, '<img class="EmbeddedMediaImage">', None),
        u("W"): (200, "<html></html>", "https://www.instagram.com/accounts/login/?next=/reel/W/embed/"),
        u("C"): (200, "<html></html>", "https://www.instagram.com/challenge/"),
        u("T"): (429, "", None),
    })
    assert embeds.check(page, "V") == "video"
    assert embeds.check(page, "I") == "image"
    for sc in ("W", "C", "T"):
        try:
            embeds.check(page, sc)
        except breaker.Blocked as e:
            assert e.profile == "anon", e
        else:
            raise AssertionError(f"{sc} should have tripped the breaker")


def test_check_some_paces_keeps_the_days_cap_and_trips_on_unreadable_pages() -> None:
    u = embeds.EMBED_URL.format
    page = _Page({**{u(f"S{i}"): (200, '<img class="EmbeddedMediaImage">', None) for i in range(5)},
                  **{u(f"X{i}"): (200, "<html></html>", None) for i in range(5)}})

    @contextlib.contextmanager
    def browser():
        yield page

    slept = []
    stamp = lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    quiet = lambda m: None
    saved = embeds.EMBEDS_PER_DAY
    embeds.EMBEDS_PER_DAY = 3
    try:
        with tempfile.TemporaryDirectory() as tmp:
            conn = _db(tmp)
            pub = frozenset(f"S{i}" for i in range(5))
            assert embeds.check_some(conn, pub, 10, stamp, quiet, browser, slept.append) == 3
            assert len(slept) == 2, slept   # a pause between pages, none before the first
            assert embeds.check_some(conn, pub, 10, stamp, quiet, browser, slept.append) == 0
            assert [r[0] for r in conn.execute("SELECT state FROM embeds")] == ["image"] * 3
            embeds.EMBEDS_PER_DAY = 100
            try:
                embeds.check_some(conn, frozenset(f"X{i}" for i in range(5)), 10, stamp, quiet,
                                  browser, slept.append)
            except breaker.Blocked as e:
                assert "unreadable" in str(e), e
            else:
                raise AssertionError("three unreadable embed pages in a row should trip the breaker")
            unknown = conn.execute("SELECT COUNT(*) FROM embeds WHERE state = 'unknown'").fetchone()[0]
            assert unknown == breaker.UNKNOWN_STREAK_TO_TRIP, unknown
    finally:
        embeds.EMBEDS_PER_DAY = saved


def test_check_some_does_not_count_a_retried_unknown_toward_the_breaker() -> None:
    """As fetch_urls: a reel whose embed already came back unreadable, drawn
    again, failing again says nothing about the session. As the backlog
    drains, persistently unreadable embeds end up adjacent in a batch."""
    u = embeds.EMBED_URL.format
    unreadable = (200, "<html></html>", None)
    page = _Page({**{u(sc): unreadable for sc in ("N0", "N1", "Q0", "R0", "R1", "R2", "P0")},
                  u("O0"): (200, '{\\"video_url\\":\\"x\\"}', None)})

    @contextlib.contextmanager
    def browser():
        yield page

    stamp = lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    quiet = lambda m: None
    # The previous local day, so todo offers the unknown rows again.
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = (midnight - timedelta(hours=1)).astimezone(timezone.utc).isoformat(timespec="seconds")

    def run(retried, new_reels):
        """check_some over `retried` (unknown yesterday) and `new_reels`;
        returns (pages loaded or the Blocked raised, db)."""
        conn = db.connect()
        for sc in retried:
            embeds.record(conn, sc, "unknown", yesterday)
        pub = frozenset(retried) | frozenset(new_reels)
        try:
            return embeds.check_some(conn, pub, 10, stamp, quiet, browser, lambda s: None), conn
        except breaker.Blocked as e:
            return e, conn

    saved = embeds.EMBEDS_PER_DAY
    embeds.EMBEDS_PER_DAY = 100
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["REELS_DB"] = os.path.join(tmp, "a.db")
            # three retries unreadable again, in a row: no trip
            got, conn = run(["R0", "R1", "R2"], [])
            assert got == 3, got
            assert [r[0] for r in conn.execute("SELECT attempts FROM embeds ORDER BY shortcode")] == [2, 2, 2]
            conn.close()
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["REELS_DB"] = os.path.join(tmp, "b.db")
            # a retry neither counts nor ends a streak: N0, N1 unreadable, P0
            # (a retry) unreadable, Q0 unreadable is the third that counts
            got, conn = run(["P0"], ["N0", "N1", "Q0"])
            assert isinstance(got, breaker.Blocked), got
            assert conn.execute("SELECT 1 FROM embeds WHERE shortcode = 'Q0'").fetchone(), \
                "the retry ended the streak or counted: Q0 should have been the one that tripped"
            conn.close()
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["REELS_DB"] = os.path.join(tmp, "c.db")
            # any readable answer, a retry's included, still ends a streak:
            # N0, N1 unreadable, O0 (a retry) readable, Q0 unreadable
            got, conn = run(["O0"], ["N0", "N1", "Q0"])
            assert got == 4, got
            conn.close()
    finally:
        embeds.EMBEDS_PER_DAY = saved


def test_load_published_is_empty_without_an_index() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        missing = os.path.join(tmp, "nope.json")
        with contextlib.redirect_stderr(io.StringIO()):
            assert cli.load_published(missing) == frozenset()
        path = os.path.join(tmp, "places.json")
        with open(path, "w") as fh:
            json.dump([{"clips": [{"url": "https://www.instagram.com/reel/ABC/"}]}], fh)
        assert cli.load_published(path) == frozenset({"ABC"})
        # parses, but is not an index: a note and nothing, not a crash
        for wrong in ({"places": 5}, 7, [3], {"places": [{"clips": 4}]}):
            with open(path, "w") as fh:
                json.dump(wrong, fh)
            with contextlib.redirect_stderr(io.StringIO()):
                assert cli.load_published(path) == frozenset(), wrong


def test_export_carries_the_embed_state() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db(tmp)
        for sc in ("A", "B"):
            pid = db.upsert_post(conn, url=f"https://www.instagram.com/reel/{sc}/", shortcode=sc, status="ok")
            db.insert_extraction(conn, pid, "m", {"content_type": "review", "mentions": [
                {"restaurant_name": f"R{sc}", "items": []}]}, "{}", "now")
        embeds.record(conn, "A", "image", "2026-10-14T10:00:00+00:00")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cli.cmd_export_json(conn, "all")
        rows = {r["url"].rstrip("/").rsplit("/", 1)[-1]: r for r in json.loads(out.getvalue())}
        assert rows["A"]["embed"] == "image", rows["A"]
        assert rows["B"]["embed"] is None, rows["B"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("embeds checks passed")

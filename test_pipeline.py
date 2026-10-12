"""Checks for the fetch/process split in fetch_urls: the browser fetches,
a worker pool transcribes and extracts. No browser, no network: every
stage that would touch one is replaced with a fake.
Run with: python test_pipeline.py"""

import contextlib
import os
import tempfile
import threading
import time
from pathlib import Path

from ingest import breaker, cli, db, extract, fetch, reelpage, transcribe

R = "https://www.instagram.com/reel/{}/"


class Tracker:
    """Counts how many calls are inside a section at once."""
    def __init__(self):
        self.now = self.peak = self.calls = 0
        self.lock = threading.Lock()

    @contextlib.contextmanager
    def inside(self):
        with self.lock:
            self.now += 1; self.calls += 1
            self.peak = max(self.peak, self.now)
        try:
            yield
        finally:
            with self.lock:
                self.now -= 1


def rig(tmp: str, download=None):
    """Point every external stage at a fake. Returns the trackers."""
    os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
    os.environ["BATCH_SLEEP_MIN"] = os.environ["BATCH_SLEEP_MAX"] = "0"
    # these tests time the inline extraction; the Batch API path has its own
    os.environ["EXTRACT_BATCH"] = "0"
    # made-up codes like "c0" decode to 2011: without this the age cutoff
    # (tested on its own below) would skip every fixture reel
    os.environ["MAX_REEL_AGE_YEARS"] = "0"
    media = Path(tmp)
    t_whisper, t_extract, fetched = Tracker(), Tracker(), []

    @contextlib.contextmanager
    def fake_anon_page():
        yield object()

    def fake_download(url, page):
        code = fetch.parse_shortcode(url)
        fetched.append(code)
        src = media / f"{code}.mp4"
        src.write_bytes(b"x")
        return {"code": code}, src

    def fake_prepare(post, src):
        wav = media / f"{post['code']}.wav"
        wav.write_bytes(b"x")
        return ({"id": post["code"], "channel": "someone", "duration": 30.0,
                 "description": "a caption"}, src, wav)

    def fake_transcribe(wav):
        with t_whisper.inside():
            time.sleep(0.05)
        return ("a transcript long enough to not be low content at all", "whisper_local",
                [], "en")

    def fake_extract(caption, transcript, frames, **kw):
        with t_extract.inside():
            time.sleep(0.2)
        return {"mentions": [{"restaurant_name": "Somewhere", "city": "LA"}]}, "{}", "fake"

    reelpage.anon_page = fake_anon_page
    fetch.download = download or fake_download
    fetch.prepare = fake_prepare
    fetch.sample_frames = lambda video, duration: []
    transcribe.transcribe = fake_transcribe
    extract.extract = fake_extract
    return t_whisper, t_extract, fetched, fake_download


def test_processing_overlaps_and_whisper_is_serial() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        t_whisper, t_extract, _, _ = rig(tmp)
        conn = db.connect()
        urls = [R.format(f"c{i}") for i in range(6)]
        assert cli.fetch_urls(conn, urls) == (6, 0)
        ok = conn.execute("SELECT COUNT(*) FROM posts WHERE status='ok'").fetchone()[0]
        ext = conn.execute("SELECT COUNT(DISTINCT post_id) FROM extractions").fetchone()[0]
        assert ok == 6 and ext == 6, (ok, ext)
        assert t_extract.peak >= 2, t_extract.peak     # extraction runs concurrently
        assert t_whisper.peak == 1, t_whisper.peak     # one whisper at a time (GPU, RAM)
        assert t_whisper.calls == 6


def test_blocked_stops_at_once_and_in_flight_reels_finish() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        calls = []
        def download(url, page):
            calls.append(url)
            if len(calls) == 3:
                raise breaker.Blocked("login_wall at x", "anon")
            return fake(url, page)
        _, _, _, fake = rig(tmp, download=download)
        fetch.download = download
        conn = db.connect()
        urls = [R.format(f"b{i}") for i in range(6)]
        try:
            cli.fetch_urls(conn, urls)
            assert False, "expected Blocked"
        except breaker.Blocked as e:
            assert e.profile == "anon"
        assert len(calls) == 3                          # nothing after the wall
        ok = conn.execute("SELECT COUNT(*) FROM posts WHERE status='ok'").fetchone()[0]
        assert ok == 2, ok                              # the two before it were finished


def test_unknown_streak_trips_but_unavailable_does_not() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        def unknown(url, page):
            raise reelpage.ReelUnavailable("unknown", url)
        rig(tmp, download=unknown)
        conn = db.connect()
        try:
            cli.fetch_urls(conn, [R.format(f"u{i}") for i in range(5)])
            assert False, "expected Blocked"
        except breaker.Blocked:
            pass
        n = conn.execute("SELECT COUNT(*) FROM posts WHERE status='fetch_failed'").fetchone()[0]
        assert n == breaker.UNKNOWN_STREAK_TO_TRIP, n

    with tempfile.TemporaryDirectory() as tmp:
        def gone(url, page):
            raise reelpage.ReelUnavailable("unavailable", url)
        rig(tmp, download=gone)
        conn = db.connect()
        assert cli.fetch_urls(conn, [R.format(f"g{i}") for i in range(5)]) == (5, 0)


def test_process_url_still_does_one_reel_end_to_end() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rig(tmp)
        conn = db.connect()
        with reelpage.anon_page() as page:
            assert cli.process_url(conn, R.format("one"), page) == "ok"
        row = conn.execute("SELECT status, reviewer_handle FROM posts").fetchone()
        assert tuple(row) == ("ok", "someone")


def test_redirected_url_is_done_once_its_reel_is() -> None:
    """Some links are aliases Instagram redirects to the reel's real code
    (/reel/BIYiEyxAB5b/ -> DccQ-6Bo572). The reel is stored under the real
    code; the alias URL must count as done, or it is re-fetched forever."""
    with tempfile.TemporaryDirectory() as tmp:
        _, _, _, fake = rig(tmp)
        def redirected(url, page):
            post, src = fake(url, page)
            return {"code": "REALCODE"}, src
        fetch.download = redirected
        conn = db.connect()
        alias = R.format("ALIAS")
        db.upsert_post(conn, url=alias, shortcode="ALIAS", status="fetch_failed")
        assert cli.fetch_urls(conn, [alias]) == (1, 0)
        assert db.post_ok(conn, "REALCODE")
        assert cli.pending_urls(conn, _urls_file(tmp, [alias])) == []
        assert cli.fetch_urls(conn, [alias]) == (0, 1)      # skipped, not re-fetched


def _urls_file(tmp: str, urls: list[str]) -> str:
    f = Path(tmp) / "urls.txt"
    f.write_text("\n".join(urls) + "\n")
    return str(f)


def _failed_before(conn, codes) -> None:
    for sc in codes:
        db.upsert_post(conn, url=R.format(sc), shortcode=sc, status="fetch_failed",
                       error="unknown: " + R.format(sc), fetched_at="2026-10-08T00:00:00+00:00")
        db.bump_attempts(conn, sc)


def test_retries_of_failed_reels_neither_trip_nor_reset() -> None:
    """Deleted reels that read as unreadable every time, retried in a row
    after a restart, stopped two runs as a block (2026-10-11, -12). A retry
    that fails again says nothing about the session."""
    with tempfile.TemporaryDirectory() as tmp:
        def unknown(url, page):
            raise reelpage.ReelUnavailable("unknown", url)
        rig(tmp, download=unknown)
        conn = db.connect()
        old = [f"old{i}" for i in range(6)]
        _failed_before(conn, old)
        assert cli.fetch_urls(conn, [R.format(sc) for sc in old]) == (6, 0)   # no Blocked

        # ...nor does one break a streak of new reels: new, retry, new, new trips
        _failed_before(conn, ["again"])
        try:
            cli.fetch_urls(conn, [R.format(sc) for sc in ("n1", "again", "n2", "n3", "n4")])
            assert False, "expected Blocked"
        except breaker.Blocked:
            pass
        assert conn.execute("SELECT attempts FROM posts WHERE shortcode='n4'").fetchone() is None


def test_six_new_reels_failing_in_a_row_trip() -> None:
    """"unavailable" never counts toward the unreadable streak, so a block
    served as that page needs its own limit: new reels fail ~3% of the time."""
    with tempfile.TemporaryDirectory() as tmp:
        def gone(url, page):
            raise reelpage.ReelUnavailable("unavailable", url)
        rig(tmp, download=gone)
        conn = db.connect()
        try:
            cli.fetch_urls(conn, [R.format(f"g{i}") for i in range(10)])
            assert False, "expected Blocked"
        except breaker.Blocked as e:
            assert "6 new reels" in str(e), e
        n = conn.execute("SELECT COUNT(*) FROM posts WHERE status='fetch_failed'").fetchone()[0]
        assert n == breaker.FAILED_STREAK_TO_TRIP, n


def test_restricted_reels_never_trip_and_are_given_up_at_once() -> None:
    """Age-restricted and private reels fail the same way every time. They
    must not count toward the unknown streak (a run of them would stop the
    whole run for 12h) and must not be retried."""
    with tempfile.TemporaryDirectory() as tmp:
        def restricted(url, page):
            raise reelpage.ReelUnavailable("restricted", url)
        rig(tmp, download=restricted)
        conn = db.connect()
        urls = [R.format(f"a{i}") for i in range(5)]
        assert cli.fetch_urls(conn, urls) == (5, 0)          # no Blocked
        assert all(db.post_exhausted(conn, fetch.parse_shortcode(u)) for u in urls)
        assert cli.fetch_urls(conn, urls) == (0, 5)          # and not tried again


def test_the_reel_that_trips_the_breaker_is_quarantined() -> None:
    """A block still stops the run -- but the reel it happened on is recorded
    and given up on first. Left pending, one reel tripped the breaker on
    three days running, each time costing the rest of the day."""
    with tempfile.TemporaryDirectory() as tmp:
        def challenged(url, page):
            raise breaker.Blocked("challenge at " + url, "anon")
        rig(tmp, download=challenged)
        conn = db.connect()
        try:
            cli.fetch_urls(conn, [R.format("TRIP")])
            assert False, "expected Blocked"
        except breaker.Blocked:
            pass
        assert db.post_exhausted(conn, "TRIP")
        assert "challenge" in conn.execute("SELECT error FROM posts WHERE shortcode='TRIP'").fetchone()[0]
        assert cli.fetch_urls(conn, [R.format("TRIP")]) == (0, 1)     # not drawn again


def test_reels_over_the_age_limit_are_not_processed() -> None:
    """Posted more than MAX_REEL_AGE_YEARS ago (by the date the shortcode
    encodes): skipped, never downloaded -- in the queue and in fetch_urls."""
    import sys
    sys.path.insert(0, ".")
    from test_newest_first import code_at
    with tempfile.TemporaryDirectory() as tmp:
        _, _, fetched, _ = rig(tmp)
        os.environ["MAX_REEL_AGE_YEARS"] = "3"
        conn = db.connect()
        old, new = R.format(code_at("2020-01-01")), R.format(code_at("2026-01-01"))
        assert cli.fetch_urls(conn, [old, new]) == (1, 1)
        assert fetched == [fetch.parse_shortcode(new)]              # the old one never loaded
        f = Path(tmp) / "q.txt"; f.write_text(old + "\n" + R.format(code_at("2026-02-01")) + "\n")
        assert cli.pending_urls(conn, str(f)) == [R.format(code_at("2026-02-01"))]


if __name__ == "__main__":
    test_processing_overlaps_and_whisper_is_serial()
    test_blocked_stops_at_once_and_in_flight_reels_finish()
    test_unknown_streak_trips_but_unavailable_does_not()
    test_process_url_still_does_one_reel_end_to_end()
    test_redirected_url_is_done_once_its_reel_is()
    test_restricted_reels_never_trip_and_are_given_up_at_once()
    test_the_reel_that_trips_the_breaker_is_quarantined()
    test_reels_over_the_age_limit_are_not_processed()
    print("pipeline checks passed")

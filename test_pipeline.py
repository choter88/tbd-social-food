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
        return "a transcript long enough to not be low content at all", "whisper_local", []

    def fake_extract(caption, transcript, frames):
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


if __name__ == "__main__":
    test_processing_overlaps_and_whisper_is_serial()
    test_blocked_stops_at_once_and_in_flight_reels_finish()
    test_unknown_streak_trips_but_unavailable_does_not()
    test_process_url_still_does_one_reel_end_to_end()
    print("pipeline checks passed")

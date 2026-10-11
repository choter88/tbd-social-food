"""Checks for batch extraction: queue, submit, collect, retry (no API calls).

Run with: python test_extract_batch.py
"""
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

from ingest import batch, db, extract_batch, fetch

ANSWER = {"mentions": [{"restaurant_name": "Holbox", "city": "Los Angeles", "location_source": "caption",
                        "name_source": "caption", "confidence": 0.9, "items": []}],
          "honesty_score": 0.8, "sponsorship_disclosed": False, "content_type": "restaurant_review"}


class FakeBatches:
    def __init__(self, fail=()):
        self.created, self.fail = [], set(fail)

    def create(self, requests):
        self.created.append([r["custom_id"] for r in requests])
        return NS(id=f"b{len(self.created)}")

    def retrieve(self, bid):
        return NS(processing_status="ended")

    def results(self, bid):
        for cid in self.created[int(bid[1:]) - 1]:
            if cid in self.fail:
                yield NS(custom_id=cid, result=NS(type="expired"))
                continue
            msg = NS(model="claude-haiku-4-5", stop_reason="end_turn",
                     content=[NS(type="text", text=json.dumps(ANSWER))],
                     usage=NS(input_tokens=4000, output_tokens=600, cache_read_input_tokens=6000,
                              cache_creation_input_tokens=0, server_tool_use=None))
            yield NS(custom_id=cid, result=NS(type="succeeded", message=msg))


class FakeClient:
    def __init__(self, fail=()):
        self.messages = NS(batches=FakeBatches(fail))

    def with_options(self, **kw):
        return self


def setup(tmp):
    os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
    fetch.video_path = lambda sc: None          # caption + transcript only, no ffmpeg
    conn = db.connect()
    ids = [db.upsert_post(conn, url=f"u{i}", shortcode=f"s{i}", status="ok", caption="Holbox LA",
                          transcript="great ceviche", language="en") for i in range(3)]
    for i in ids:
        extract_batch.enqueue(conn, i)
    return conn, ids


def test_queue_submit_collect() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        try:
            conn, ids = setup(tmp)
            c = FakeClient()
            assert extract_batch.counts(conn) == (3, 0)
            assert extract_batch.submit(conn, c, say=lambda m: None) == 3
            assert extract_batch.counts(conn) == (0, 3)
            # the request is the production one
            assert extract_batch.collect(conn, c, say=lambda m: None) == 3
            assert extract_batch.counts(conn) == (0, 0)
            n = conn.execute("SELECT COUNT(*) FROM mentions WHERE restaurant_name='Holbox'").fetchone()[0]
            assert n == 3, n
            cost = conn.execute("SELECT SUM(batch), COUNT(*) FROM api_calls WHERE kind='extract'").fetchone()
            assert tuple(cost) == (3, 3), tuple(cost)
            # a second collector over the same (now settled) batches stores nothing again
            assert extract_batch.collect(conn, c, say=lambda m: None) == 0
        finally:
            del os.environ["REELS_DB"]


def test_failures_retry_then_give_up() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        try:
            conn, ids = setup(tmp)
            c = FakeClient(fail={f"p{ids[0]}"})
            for _ in range(extract_batch.MAX_ATTEMPTS):
                extract_batch.submit(conn, c, say=lambda m: None)
                extract_batch.collect(conn, c, say=lambda m: None)
            st = conn.execute("SELECT status, error FROM posts WHERE id = ?", (ids[0],)).fetchone()
            assert st["status"] == "extract_failed" and "expired" in st["error"], dict(st)
            assert extract_batch.counts(conn) == (0, 0)
            ok = conn.execute("SELECT COUNT(DISTINCT e.post_id) FROM extractions e").fetchone()[0]
            assert ok == 2, ok
        finally:
            del os.environ["REELS_DB"]


def test_upload_failure_keeps_earlier_batches() -> None:
    """A later pack failing to upload must not lose the batches already
    created: they are paid for, and their reels must not be sent again."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            conn, ids = setup(tmp)
            c = FakeClient()
            real = c.messages.batches.create
            def create(requests):
                if c.messages.batches.created:
                    raise ConnectionError("Connection error.")
                return real(requests)
            c.messages.batches.create = create
            budget, batch.MAX_BYTES = batch.MAX_BYTES, 1     # one reel per batch
            said = []
            try:
                extract_batch.tick(conn, c, say=said.append)
            finally:
                batch.MAX_BYTES = budget
            assert extract_batch.counts(conn) == (2, 1), extract_batch.counts(conn)
            assert "Connection error." in said[-1], said
            # the next tick sends only the two that never went out
            c.messages.batches.create = real
            extract_batch.tick(conn, c, say=said.append)
            assert [len(b) for b in c.messages.batches.created] == [1, 2], c.messages.batches.created
            extract_batch.collect(conn, c, say=said.append)
            assert extract_batch.counts(conn) == (0, 0)
        finally:
            del os.environ["REELS_DB"]


def test_tick_never_raises() -> None:
    class Broken:
        def with_options(self, **kw):
            raise ConnectionError("uplink stalled")
        messages = NS(batches=NS(retrieve=lambda b: (_ for _ in ()).throw(ConnectionError("down"))))
    with tempfile.TemporaryDirectory() as tmp:
        try:
            conn, ids = setup(tmp)
            said = []
            extract_batch.tick(conn, Broken(), say=said.append)
            assert said and "retrying next bout" in said[-1], said
            assert extract_batch.counts(conn) == (3, 0)
        finally:
            del os.environ["REELS_DB"]


def test_reextract_off_map_by_batch() -> None:
    """Recategorizing: `reextract --off-map INDEX --batch` re-extracts every
    reel the site does not show, through the Batch API, appending a new
    extraction (the latest is the current one). Reels on the map are left
    alone, and a failed request leaves the old extraction standing."""
    from ingest import cli, frames
    saved = batch.run, fetch.sample_frames, fetch.MEDIA_DIR
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        media = Path(tmp) / "media"
        media.mkdir()
        fetch.MEDIA_DIR = media
        try:
            conn = db.connect()
            for pid, sc in ((1, "ON"), (2, "OFF"), (3, "OFF2")):
                conn.execute("INSERT INTO posts (id, url, shortcode, status, caption, transcript, "
                             "duration_seconds) VALUES (?, ?, ?, 'ok', 'cap', 'said', 10)", (pid, f"u{pid}", sc))
                conn.execute("INSERT INTO extractions (post_id, content_type) VALUES (?, 'other')", (pid,))
                (media / f"{sc}.mp4").write_bytes(b"x")
            conn.commit()
            index = Path(tmp) / "places.json"
            index.write_text('{"places": [{"clips": [{"url": "https://www.instagram.com/reel/ON/"}]}]}')
            fetch.sample_frames = lambda video, duration, height=800: [b"jpeg"]
            sent = []

            def fake_run(reqs, kind, refs=None, **kw):
                sent.extend(r["custom_id"] for r in reqs)
                assert kind == "extract"
                assert all(r["params"]["model"] == "claude-haiku-5-5" for r in reqs)
                ok = NS(model="claude-haiku-5-5", stop_reason="end_turn",
                        content=[NS(type="text", text=json.dumps(ANSWER))])
                return {r["custom_id"]: ((None, "expired") if r["custom_id"] == "p3" else (ok, None))
                        for r in reqs}
            batch.run = fake_run
            cli.cmd_reextract(conn, None, off_map=str(index), use_batch=True)
            assert sorted(sent) == ["p2", "p3"], sent                 # the map reel is not asked
            latest = {r[0]: r[1] for r in conn.execute(
                "SELECT post_id, content_type FROM extractions e WHERE id = "
                "(SELECT MAX(id) FROM extractions WHERE post_id = e.post_id)")}
            assert latest == {1: "other", 2: "restaurant_review", 3: "other"}, latest
            names = [r[0] for r in conn.execute(
                "SELECT m.restaurant_name FROM mentions m JOIN extractions e ON e.id = m.extraction_id "
                "WHERE e.post_id = 2")]
            assert names == ["Holbox"], names
            conn.close()
        finally:
            batch.run, fetch.sample_frames, fetch.MEDIA_DIR = saved
            del os.environ["REELS_DB"]


def test_reextract_direct_reads_the_archive() -> None:
    """The direct path samples frames from the video, or the archive once
    the video is gone. (A local list once shadowed the frames module here,
    which crashed on the first reel.)"""
    from ingest import cli, extract, frames
    saved = fetch.sample_frames, fetch.MEDIA_DIR, frames.ARCHIVE_DIR, extract.extract
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        fetch.MEDIA_DIR, frames.ARCHIVE_DIR = Path(tmp) / "media", Path(tmp) / "archive"
        fetch.MEDIA_DIR.mkdir()
        frames.ARCHIVE_DIR.mkdir()
        try:
            conn = db.connect()
            conn.execute("INSERT INTO posts (id, url, shortcode, status, caption, transcript, "
                         "duration_seconds) VALUES (1, 'u', 'GONE', 'ok', 'c', 't', 10)")
            conn.commit()
            frames.archive_path("GONE").write_bytes(b"x")
            read = []
            fetch.sample_frames = lambda src, d, height=800: read.append(Path(src).name) or [b"j"]
            extract.extract = lambda *a, **k: (ANSWER, json.dumps(ANSWER), "claude-haiku-5-5")
            cli.cmd_reextract(conn, 1)
            assert read == ["GONE.mp4"] and "archive" in str(frames.archive_path("GONE")), read
            assert conn.execute("SELECT COUNT(*) FROM extractions WHERE post_id = 1").fetchone()[0] == 1
            conn.close()
        finally:
            fetch.sample_frames, fetch.MEDIA_DIR, frames.ARCHIVE_DIR, extract.extract = saved
            del os.environ["REELS_DB"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("extract-batch checks passed")

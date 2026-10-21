"""Checks for the Batch API helper and batch scoring (no API calls).

Run with: python test_batch.py
"""
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

from ingest import batch


def req(i, n):
    return {"custom_id": f"c{i}", "params": {"model": "m", "max_tokens": 1,
                                             "messages": [{"role": "user", "content": "x" * n}]}}


def test_pack() -> None:
    rs = [req(i, 400) for i in range(10)]
    one = batch.size(rs[0])
    packs = batch.pack(rs, max_bytes=one * 3)
    assert [len(p) for p in packs] == [3, 3, 3, 1], [len(p) for p in packs]
    assert [r["custom_id"] for p in packs for r in p] == [f"c{i}" for i in range(10)]
    big = req(99, 5000)
    assert batch.pack([big, rs[0]], max_bytes=one * 2) == [[big], [rs[0]]]   # oversize goes alone
    assert batch.pack([]) == []


class FakeBatches:
    """Ends every batch on the second look; answers each request by its id."""
    def __init__(self, answer):
        self.answer, self.created, self.looks = answer, [], {}

    def create(self, requests):
        self.created.append([r["custom_id"] for r in requests])
        return NS(id=f"b{len(self.created)}")

    def retrieve(self, bid):
        self.retrieves = getattr(self, "retrieves", 0) + 1
        self.looks[bid] = self.looks.get(bid, 0) + 1
        return NS(processing_status="ended" if self.looks[bid] > 1 else "in_progress")

    def list(self, limit=20):
        """Newest first, like the API; one call is a look at every batch."""
        self.lists = getattr(self, "lists", 0) + 1
        out = []
        for i in range(len(self.created), 0, -1):
            bid = f"b{i}"
            self.looks[bid] = self.looks.get(bid, 0) + 1
            out.append(NS(id=bid, processing_status="ended" if self.looks[bid] > 1 else "in_progress"))
        return out

    def results(self, bid):
        for cid in self.created[int(bid[1:]) - 1]:
            text = self.answer(cid)
            if text is None:
                yield NS(custom_id=cid, result=NS(type="expired"))
            else:
                msg = NS(model="claude-sonnet-5-5", stop_reason="end_turn",
                         content=[NS(type="text", text=text)],
                         usage=NS(input_tokens=100, output_tokens=10, cache_read_input_tokens=0,
                                  cache_creation_input_tokens=0, server_tool_use=None))
                yield NS(custom_id=cid, result=NS(type="succeeded", message=msg))


class FakeClient:
    def __init__(self, answer):
        self.messages = NS(batches=FakeBatches(answer))

    def with_options(self, **kw):
        return self


def test_run_logs_at_batch_prices() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        batch.POLL_S = 0
        try:
            c = FakeClient(lambda cid: None if cid == "c1" else '{"ok": true}')
            got = batch.run([req(0, 10), req(1, 10)], "score", client=c, log=lambda m: None)
            assert got["c0"][0].content[0].text == '{"ok": true}' and got["c1"] == (None, "expired")
            import sqlite3
            rows = sqlite3.connect(os.environ["REELS_DB"]).execute(
                "SELECT kind, batch, cost_usd FROM api_calls").fetchall()
            # one logged success, at half of 100 input + 10 output on Sonnet 5.5
            assert rows == [("score", 1, (100 * 2 + 10 * 10) / 1e6 / 2)], rows
        finally:
            del os.environ["REELS_DB"]


def test_score_command_uses_the_batch() -> None:
    from ingest import cli, db, score
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        cwd = os.getcwd(); os.chdir(tmp)
        real_run = batch.run
        try:
            conn = db.connect()
            posts = [{"caption": "great tacos"}, {"caption": "thanks for hosting us #ad"}]
            for h, f in (("good.eater", 9000), ("tiny", 10)):
                db.upsert_candidate(conn, h, "austin", {"url": "https://x", "quote": None,
                                                        "polarity": "recommended", "angle": "press"}, "t")
                db.set_candidate(conn, h, "austin", status="fetched", followers=f,
                                 profile=json.dumps({"handle": h, "bio": "", "posts": posts}))
            conn.commit()
            seen = {}
            def fake_run(reqs, kind, refs=None, **kw):
                seen["n"], seen["kind"] = len(reqs), kind
                seen["model"] = reqs[0]["params"]["model"]
                verdict = {"is_person": True, "is_food_reviewer": True, "home_city_match": True,
                           "home_city": "Austin", "posts": [
                               {"i": 0, "hosted_signal": False, "disclosed": False, "local": True},
                               {"i": 1, "hosted_signal": True, "disclosed": True, "local": True}]}
                msg = NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps(verdict))])
                return {r["custom_id"]: (msg, None) for r in reqs}
            batch.run = fake_run
            score.score_profile = lambda *a, **k: (_ for _ in ()).throw(AssertionError("direct call"))
            cli.cmd_score(conn, "austin")
            assert seen == {"n": 2, "kind": "score", "model": "claude-sonnet-5-5"}, seen
            st = {r["handle"]: (r["status"], r["reason"]) for r in conn.execute(
                "SELECT handle, status, reason FROM candidates")}
            assert st["good.eater"] == ("ranked", None), st
            assert st["tiny"][0] == "rejected" and "follower floor" in st["tiny"][1], st
        finally:
            batch.run = real_run
            os.chdir(cwd)
            del os.environ["REELS_DB"]


def test_frames_command_uses_the_batch() -> None:
    from ingest import cli, db, frames
    saved = (cli.frames_todo, cli.prepare_frames, cli.store_frames, frames.pick_params, batch.run)
    with tempfile.TemporaryDirectory() as tmp:
        # Its own file, made on this thread before the prep workers open
        # their connections, as `ingest frames`'s own connection does. With
        # none, three workers created ./reels.db at once and raced on
        # journal_mode = WAL ("database is locked"), dropping a reel about
        # one fresh run in ten -- and from the live checkout they would have
        # opened the real reels.db.
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        conn = db.connect()
        try:
            rows = [{"id": i, "shortcode": f"S{i}"} for i in range(5)]
            cli.frames_todo = lambda *a, **k: rows
            # reel 0 needs no model call; the rest do
            cli.prepare_frames = lambda conn, row, model, force, archive=False: (
                ("no-dishes", None) if row["id"] == 0 else (None, {"args": (row["shortcode"],)}))
            asked = []
            frames.pick_params = lambda sc, model=None, **kw: asked.append(kw) or {"model": "m", "sc": sc}
            sent, stored = {}, []
            def fake_run(reqs, kind, refs=None, **kw):
                sent["n"], sent["kind"] = len(reqs), kind
                ok = NS(stop_reason="end_turn", content=[NS(type="text", text='{"picks": []}')])
                return {r["custom_id"]: ((None, "expired") if r["params"]["sc"] == "S3" else (ok, None))
                        for r in reqs}
            batch.run = fake_run
            cli.store_frames = lambda conn, row, ctx, reply, model: stored.append(row["shortcode"]) or "done"
            cli.FRAMES_BATCH_CHUNK = 10
            cli.cmd_frames(conn, None, None, False, None)
            assert sent == {"n": 4, "kind": "frames"}, sent
            assert stored == ["S1", "S2", "S4"], stored
            # batched requests ask for the hour-long cache on the shared prefix
            assert asked and all(kw.get("cache_ttl") == "1h" for kw in asked), asked
        finally:
            conn.close()
            cli.frames_todo, cli.prepare_frames, cli.store_frames, frames.pick_params, batch.run = saved
            del os.environ["REELS_DB"]


def test_poll_by_listing() -> None:
    """Waiting on many batches costs one listing per poll, not one retrieve
    per batch: 1 fps frames requests go ~2 to a 1.5 MB batch, so a frames
    chunk is ~75 batches and four chunks in flight were ~300 calls every
    30 seconds."""
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        saved = batch.POLL_S, batch.MAX_BYTES
        batch.POLL_S, batch.MAX_BYTES = 0, batch.size(req(0, 10)) + 1   # one request per batch
        try:
            c = FakeClient(lambda cid: '{"ok": true}')
            got = batch.run([req(i, 10) for i in range(6)], "frames", client=c, log=lambda m: None)
            b = c.messages.batches
            assert len(b.created) == 6 and len(got) == 6, (len(b.created), len(got))
            assert getattr(b, "retrieves", 0) == 0, b.retrieves
            assert b.lists <= 3, b.lists
        finally:
            batch.POLL_S, batch.MAX_BYTES = saved
            del os.environ["REELS_DB"]


def test_overlapped() -> None:
    """Chunks run on worker threads, at most `limit` at once, while the next
    chunk is prepared; every result is handed back on the calling thread
    (sqlite), and a chunk that raises comes back as its exception instead of
    ending the run."""
    import threading
    import time
    main = threading.current_thread()
    live, peak, prepared, done = [0], [0], [], []
    lock = threading.Lock()

    def chunks():
        for i in range(7):
            prepared.append(i)
            yield i

    def run(i):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.02)
        with lock:
            live[0] -= 1
        if i == 3:
            raise RuntimeError("upload stalled")
        return i * 10

    def on_done(i, out):
        assert threading.current_thread() is main
        done.append((i, out if not isinstance(out, Exception) else str(out)))

    batch.overlapped(chunks(), run, on_done, limit=3)
    assert prepared == list(range(7))
    assert sorted(done) == [(0, 0), (1, 10), (2, 20), (3, "upload stalled"),
                            (4, 40), (5, 50), (6, 60)], done
    assert 1 < peak[0] <= 3, peak


def test_frames_prepares_in_parallel() -> None:
    """Reels are prepared (whisper, ffmpeg) on worker threads, each with its
    own database connection, a bounded window ahead, and come back in order:
    one at a time the backfill managed ~5 reels a minute."""
    import threading
    import time
    from ingest import cli
    saved = cli.prepare_frames, cli.FRAMES_PREP_WORKERS
    try:
        threads, live, peak = set(), [0], [0]
        lock = threading.Lock()

        def slow(conn, row, model, force, archive=False):
            with lock:
                threads.add(threading.current_thread().name)
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            assert conn is not None
            time.sleep(0.03)
            with lock:
                live[0] -= 1
            if row["id"] == 4:
                raise RuntimeError("ffmpeg fell over")
            return "done", None
        cli.prepare_frames, cli.FRAMES_PREP_WORKERS = slow, 3
        rows = [{"id": i, "shortcode": f"S{i}"} for i in range(12)]
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
            try:
                got = list(cli.prepared_frames(rows, None, False, False))
            finally:
                del os.environ["REELS_DB"]
        assert [r["id"] for r, _, _ in got] == list(range(12))        # in order
        assert [o for r, o, _ in got if r["id"] == 4] == ["failed"]   # one bad reel, not the run
        assert 1 < peak[0] <= 3 and len(threads) > 1, (peak, threads)
    finally:
        cli.prepare_frames, cli.FRAMES_PREP_WORKERS = saved


def test_why_names_the_cause() -> None:
    try:
        try:
            raise OSError(54, "Connection reset by peer")
        except OSError as e:
            raise RuntimeError("Connection error.") from e
    except RuntimeError as e:
        assert batch.why(e) == "Connection error. <- ConnectionResetError: [Errno 54] Connection reset by peer", batch.why(e)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("batch checks passed")

"""Checks for slim metadata (v16): raw_metadata stored without its bulky
parts, the fields anything reads promoted to posts columns, and `ingest
slim-metadata` bringing older rows in line beside a live writer.

Run with: python test_slim_metadata.py  (no browser, network or API keys)
"""

import contextlib
import gzip
import io
import json
import os
import random
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from ingest import cli, db, fetch, reelpage

POST = json.loads(Path("test_fixtures/reelpage_post.json").read_text())
MARKER = "https://cdn.example/timeline-marker"
COLUMNS = [c for c, _ in db.META_COLUMNS]


def timeline(code: str) -> dict:
    """The creator's own timeline, as the reel page inlines it into
    post.user: ~25 KB of other posts' signed URLs, which gzip no better than
    the real ones do."""
    r = random.Random(code)
    return {"edges": [{"node": {"code": f"other{i}", "image_versions2": {
        "candidates": [{"url": f"{MARKER}/{i}?" + r.randbytes(600).hex()}]}}}
        for i in range(20)]}


def reel(code: str = "DdRdwzPuqlV", location: bool = True, pk=212983635, **user) -> dict:
    """A reel page's metadata, bulky parts and all."""
    post = json.loads(json.dumps(POST))
    post["code"] = code
    post["user"] = {**post["user"], "polaris_ordered_timeline_connection": timeline(code),
                    "profile_pic_url": "https://cdn.example/pic?oe=1",
                    "profile_image_uri": "https://cdn.example/pic2?oe=1", **user}
    post["image_versions2"] = {"candidates": [{"url": "https://cdn.example/t?oe=1"}]}
    post["display_uri"] = "https://cdn.example/d?oe=1"
    post["usertags"] = {"in": [{"user": {"username": "theredbird_ca"}}]}
    post["coauthor_producers"] = [{"username": "a_friend"}]
    post["location"] = ({"pk": pk, "name": "The Redbird", "lat": 34.05,
                         "lng": -118.24} if location else None)
    return reelpage.to_meta(post, 35.7)


def ytdlp(code: str = "Cold123", channel: str | None = "laoc.eats") -> dict:
    """What yt-dlp stored, before the reel page replaced it."""
    m = {"id": code, "uploader": "LA Eats", "uploader_id": "5196",
         "description": "a caption", "timestamp": 1700000000, "upload_date": "20231114",
         "duration": 30.0, "title": "t", "like_count": 5, "thumbnail": "https://cdn.example/t",
         "formats": [{"url": f"{MARKER}/f{i}"} for i in range(30)],
         "thumbnails": [{"url": "https://cdn.example/t"}] * 10,
         "requested_formats": [{"url": "https://cdn.example/r"}],
         "requested_downloads": [{"url": "https://cdn.example/d"}]}
    if channel:
        m["channel"] = channel
    return m


@contextlib.contextmanager
def temp_db():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        conn = db.connect()
        try:
            yield conn, Path(os.environ["REELS_DB"])
        finally:
            conn.close()
            del os.environ["REELS_DB"]


def old_row(conn, meta, status="ok") -> int:
    """A row as the code before v16 wrote it: the whole blob, no columns."""
    return db.upsert_post(conn, url=f"https://www.instagram.com/reel/{meta['id']}/",
                          shortcode=meta["id"], status=status,
                          reviewer_handle=meta.get("channel") or meta.get("uploader"),
                          caption=meta.get("description"), raw_metadata=json.dumps(meta))


def rows(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM posts ORDER BY id")]


def test_slim_meta_drops_only_the_bulky_parts() -> None:
    m = reel()
    s = db.slim_meta(m)
    for k in db.BULKY_IG:
        assert k not in s["ig"], k
    assert s["ig"]["user"] == {k: v for k, v in POST["user"].items()}, s["ig"]["user"]
    # everything else as fetched, in the order it came
    assert list(s["ig"]) == [k for k in m["ig"] if k not in db.BULKY_IG]
    assert {k: v for k, v in s.items() if k != "ig"} == {k: v for k, v in m.items() if k != "ig"}
    for k in ("usertags", "coauthor_producers", "location", "caption", "taken_at", "code"):
        assert s["ig"][k] == m["ig"][k], k
    assert db.slim_meta(s) == s                        # a slim blob stays as it is
    assert "video_versions" in m["ig"] and MARKER in json.dumps(m)   # the fetched object is untouched
    assert len(json.dumps(s)) * 10 < len(json.dumps(m)), (len(json.dumps(s)), len(json.dumps(m)))

    y = db.slim_meta(ytdlp())
    assert not set(db.BULKY_META) & set(y), y
    assert (y["thumbnail"], y["like_count"], y["title"]) == ("https://cdn.example/t", 5, "t")
    assert MARKER not in json.dumps(y)


def test_meta_fields_promote_handle_name_and_location() -> None:
    m = reel()
    f = db.meta_fields(m)
    assert set(f) == set(COLUMNS) | {"raw_metadata"} and set(f) <= set(db.POST_COLUMNS)
    assert (f["username"], f["full_name"]) == ("laoc.eats", "Los Angeles & Orange County Eats")
    assert (f["location_pk"], f["location_name"], f["location_lat"], f["location_lng"]) == (
        "212983635", "The Redbird", 34.05, -118.24)
    # the newer ones come as strings, and pass what a JavaScript number holds
    assert db.meta_fields(reel(pk="122097386270017030"))["location_pk"] == "122097386270017030"
    assert json.loads(f["raw_metadata"]) == db.slim_meta(m)
    assert db.meta_fields(reel(location=False))["location_pk"] is None
    f = db.meta_fields(ytdlp(channel=None))            # no location tag before the reel page
    assert f["username"] is None and f["full_name"] == "LA Eats" and f["location_name"] is None


def test_v16_migration_adds_columns_and_fills_nothing() -> None:
    with temp_db() as (conn, path):
        assert set(COLUMNS) <= {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
        old_row(conn, reel())
        conn.close()
        for older in (15, 14):                         # v15 is the embeds table
            raw = sqlite3.connect(path)
            for c in COLUMNS:
                raw.execute(f"ALTER TABLE posts DROP COLUMN {c}")
            if older == 14:
                raw.execute("DROP TABLE embeds")
            raw.execute(f"PRAGMA user_version = {older}")
            raw.commit()
            raw.close()
            for _ in range(2):                         # and a second open is a no-op
                conn = db.connect()
                assert set(COLUMNS) <= {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
                assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
                assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'embeds'").fetchone()
                r = conn.execute("SELECT * FROM posts").fetchone()
                # parsing every blob is slim-metadata's job, not every connect's
                assert r["username"] is None and MARKER in r["raw_metadata"]
                conn.close()


def test_a_fetched_reel_is_stored_slim() -> None:
    meta = reel()
    saved = fetch.prepare, os.environ.get("EXTRACT_BATCH")
    with temp_db() as (conn, path):
        src = path.with_name("DdRdwzPuqlV.mp4")
        src.write_bytes(b"x")
        fetch.prepare = lambda post, src: (meta, src, None)   # a silent reel: no whisper
        os.environ["EXTRACT_BATCH"] = "1"                     # queued, not extracted
        try:
            cli.finish_one(conn, "https://www.instagram.com/reel/DdRdwzPuqlV/",
                           {"code": "DdRdwzPuqlV"}, src, "2026-10-20T00:00:00+00:00")
        finally:
            fetch.prepare = saved[0]
            if saved[1] is None:
                del os.environ["EXTRACT_BATCH"]
            else:
                os.environ["EXTRACT_BATCH"] = saved[1]
        r = conn.execute("SELECT * FROM posts").fetchone()
        assert r["status"] == "ok" and r["reviewer_handle"] == "laoc.eats"
        assert (r["username"], r["location_name"], r["location_lat"]) == (
            "laoc.eats", "The Redbird", 34.05)
        assert json.loads(r["raw_metadata"]) == db.slim_meta(meta)
        assert MARKER not in r["raw_metadata"]


def test_slim_posts_backfills_and_resumes() -> None:
    metas = [reel("A1"), reel("A2", location=False), reel("A3", pk="122097386270017030"),
             ytdlp("Y1"), ytdlp("Y2", channel=None)]
    with temp_db() as (conn, _):
        for m in metas:
            old_row(conn, m)
        conn.execute("INSERT INTO posts (url, shortcode, status, raw_metadata) "
                     "VALUES ('u', 'BAD', 'ok', '{not json')")
        db.upsert_post(conn, url="u2", shortcode="F1", status="fetch_failed")
        conn.commit()
        before = rows(conn)

        s = db.slim_posts(conn, batch=2, dry_run=True)
        assert (s["rows"], s["changed"], s["unreadable"]) == (6, 5, 1), s
        assert s["after"] * 10 < s["before"], s
        assert rows(conn) == before                    # a dry run writes nothing

        said = []
        s = db.slim_posts(conn, batch=2, say=said.append)
        assert (s["rows"], s["changed"], s["unreadable"]) == (6, 5, 1), s
        got = {r["shortcode"]: r for r in rows(conn)}
        for m in metas:
            want = db.meta_fields(m)
            assert {c: got[m["id"]][c] for c in want} == want, m["id"]
        assert got["A2"]["location_pk"] is None and got["Y2"]["username"] is None
        assert got["BAD"]["raw_metadata"] == "{not json"   # left exactly as it was
        assert got["F1"]["raw_metadata"] is None
        # nothing else in a row moves
        for b in before:
            assert {k: v for k, v in got[b["shortcode"]].items()
                    if k not in COLUMNS and k != "raw_metadata"} == {
                k: v for k, v in b.items() if k not in COLUMNS and k != "raw_metadata"}

        assert db.slim_posts(conn, batch=2)["changed"] == 0   # a rerun has nothing to do
        # a row an older checkout rewrote whole, behind where the pass had got to
        conn.execute("UPDATE posts SET raw_metadata = ? WHERE shortcode = 'A1'",
                     (json.dumps(reel("A1")),))
        conn.commit()
        assert db.slim_posts(conn, batch=2)["changed"] == 1
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 0   # put back


def test_slim_posts_waits_for_a_live_writer() -> None:
    """The run rewrites a row while the pass is waiting for the lock: the
    pass must slim what the run wrote, not put back what it read before."""
    with temp_db() as (conn, path):
        old_row(conn, reel("A1"))
        old_row(conn, reel("A2"))
        holding, done = threading.Event(), threading.Event()

        def live_run():
            w = db.connect()
            w.execute("BEGIN IMMEDIATE")
            w.execute("UPDATE posts SET raw_metadata = ? WHERE shortcode = 'A1'",
                      (json.dumps(reel("A1", full_name="Renamed")),))
            holding.set()
            time.sleep(0.5)
            w.commit()
            w.close()
            done.set()

        threading.Thread(target=live_run).start()
        holding.wait()
        t = time.time()
        s = db.slim_posts(conn, batch=1)
        assert done.is_set() and time.time() - t >= 0.4
        assert s["changed"] == 2, s
        r = conn.execute("SELECT full_name, raw_metadata FROM posts "
                         "WHERE shortcode = 'A1'").fetchone()
        assert r["full_name"] == "Renamed" and MARKER not in r["raw_metadata"]


def _export(fn, *args) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        fn(*args)
    return out.getvalue()


def test_exports_read_the_columns_and_fall_back_before_the_backfill() -> None:
    with temp_db() as (conn, _):
        for m in (reel("A1"), ytdlp("Y1", channel=None)):
            pid = old_row(conn, m)
            db.insert_extraction(conn, pid, "m", {
                "content_type": "restaurant_review",
                "mentions": [{"restaurant_name": "The Redbird", "city": "LA",
                              "name_source": "caption", "mention_type": "dedicated"}]},
                "{}", "now")

        def exports():
            return [_export(cli.cmd_export, conn), _export(cli.cmd_export_verdicts, conn),
                    _export(cli.cmd_export_names, conn, None, True),
                    _export(cli.cmd_export_json, conn, None)]

        unslimmed = exports()                          # columns empty: read the blob
        assert "\t@laoc.eats\t" in unslimmed[0] and "\tLA Eats\t" in unslimmed[0]
        assert "'laoc.eats':{ name:'Los Angeles & Orange County Eats' }" in unslimmed[2]
        db.slim_posts(conn)
        assert exports() == unslimmed
        # the columns alone answer now: the blob is not even read
        conn.execute("UPDATE posts SET raw_metadata = 'not json'")
        conn.commit()
        assert exports() == unslimmed


def test_slimmed_bytes_leave_the_nightly_snapshot() -> None:
    """backup.sh copies every page, free or not, and gzips the copy: freed
    pages that kept the old bytes would leave the snapshot as big as ever."""
    with temp_db() as (conn, path):
        for i in range(20):
            old_row(conn, reel(f"A{i}"))

        def snapshot() -> int:
            """The size of the gzipped snapshot, made the way backup.sh does."""
            snap = path.with_name("snap.db")
            src, dst = sqlite3.connect(path), sqlite3.connect(snap)
            src.backup(dst)
            dst.close(); src.close()
            data = snap.read_bytes()
            snap.unlink()
            return len(gzip.compress(data))

        before = snapshot()
        db.slim_posts(conn, batch=5)
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 50   # no VACUUM
        assert snapshot() * 5 < before, (snapshot(), before)


def test_slim_metadata_command_vacuums() -> None:
    with temp_db() as (conn, path):
        for i in range(150):
            old_row(conn, reel(f"A{i}"))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        def on_disk():
            wal = path.with_name(path.name + "-wal")
            return path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)

        start = on_disk()
        out = _export(cli.cmd_slim_metadata, conn, True, 50, True)
        assert "dry run" in out and "vacuumed" not in out, out
        assert conn.execute("SELECT COUNT(*) FROM posts WHERE username IS NULL").fetchone()[0] == 150
        out = _export(cli.cmd_slim_metadata, conn, False, 50, True)
        assert "150 posts with metadata, 150 rewritten" in out and "vacuumed" in out, out
        assert on_disk() * 5 < start, (on_disk(), start)
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
        out = _export(cli.cmd_slim_metadata, conn, False, 50, False)
        assert "150 posts with metadata, 0 rewritten" in out, out


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("slim metadata checks passed")

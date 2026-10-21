"""Smallest checks that fail if the frames pipeline's pure logic breaks.

Run with: python test_frames.py  (no API keys or network needed)
"""

import os
import sqlite3
import tempfile


def test_schema() -> None:
    """A fresh database has the frames tables and the segments column, and a
    v11 database migrates up to them without losing rows."""
    from ingest import db

    with tempfile.TemporaryDirectory() as tmp:
        # fresh file: schema.sql creates everything
        os.environ["REELS_DB"] = os.path.join(tmp, "fresh.db")
        conn = db.connect()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
        assert "segments" in cols, cols
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"dish_frames", "post_frames"} <= tables, tables
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
        # frames_todo asks latest_items and frame_state once per reel; on
        # 30k reels without these each one was a table scan
        idx = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"extractions_post", "mentions_extraction", "items_mention"} <= idx, idx
        conn.close()

        # a v11 file migrates additively and keeps its rows
        old = os.path.join(tmp, "old.db")
        c = sqlite3.connect(old)
        c.executescript(
            "PRAGMA user_version = 11;"
            "CREATE TABLE posts (id INTEGER PRIMARY KEY, url TEXT, shortcode TEXT,"
            " duration_seconds REAL, low_content INTEGER NOT NULL DEFAULT 0,"
            " status TEXT);"
            "INSERT INTO posts (id, shortcode, status) VALUES (1, 'ABC', 'ok');")
        c.commit()
        c.close()
        os.environ["REELS_DB"] = old
        conn = db.connect()
        assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 1
        cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
        assert "segments" in cols, cols
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
        conn.close()


def test_frame_rows() -> None:
    """save_dish_frames writes both tables at once; frame_state reads back
    what a later run needs to decide the post is done."""
    from ingest import db

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        conn.execute("INSERT INTO posts (id, url, shortcode, status) "
                     "VALUES (1, 'u', 'ABC', 'ok')")
        conn.execute("INSERT INTO extractions (id, post_id) VALUES (1, 1)")
        conn.execute("INSERT INTO mentions (id, extraction_id) VALUES (1, 1)")
        for i, name in ((10, "Tacos"), (11, "Horchata")):
            conn.execute("INSERT INTO items (id, mention_id, item, item_type, "
                         "stance) VALUES (?, 1, ?, 'dish', 'mentioned')", (i, name))
        conn.commit()

        db.save_dish_frames(
            conn, 1,
            [{"item_id": 10, "t": 12, "confidence": 0.9, "shown": True,
              "why": "fills frame", "path": "ABC/tacos.jpg"},
             {"item_id": 11, "t": None, "confidence": 0.0, "shown": False,
              "why": "never shown", "path": None}],
            {"t": 12, "confidence": 0.8}, {"t": 3, "confidence": 0.5},
            "claude-haiku-4-5", "2026-09-09T00:00:00+00:00")

        rows = conn.execute("SELECT item_id, t, shown, path FROM dish_frames "
                            "ORDER BY item_id").fetchall()
        assert [tuple(r) for r in rows] == [
            (10, 12, 1, "ABC/tacos.jpg"), (11, None, 0, None)], rows
        pf = conn.execute("SELECT hero_t, venue_t, model FROM post_frames "
                          "WHERE post_id = 1").fetchone()
        assert tuple(pf) == (12, 3, "claude-haiku-4-5"), tuple(pf)

        st = db.frame_state(conn, 1)
        assert st == {"has_post_frames": True, "missing_items": 0}, st
        conn.close()


def test_model_times() -> None:
    """Every timestamp is a whole second inside the video: every second up
    to three minutes, then a stride that keeps a reel at 180 frames."""
    from ingest.frames import model_times

    assert model_times(30) == list(range(0, 30)), model_times(30)
    t79 = model_times(79)
    assert t79 == list(range(0, 79)) and all(isinstance(x, int) for x in t79), t79
    assert model_times(10) == list(range(0, 10)), model_times(10)
    assert model_times(180) == list(range(0, 180)), len(model_times(180))
    # past three minutes the stride grows, and the count stays capped
    assert model_times(181)[:3] == [0, 2, 4] and len(model_times(181)) <= 180
    assert len(model_times(600)) <= 180, len(model_times(600))
    # degenerate durations do not explode
    assert model_times(0) == [0]
    assert model_times(1) == [0]


def test_slug() -> None:
    """The key is derived from the dish name, because item ids differ between
    this Mac's database and the mini's and change on re-extraction."""
    from ingest.frames import slug

    assert slug("Chorizo Breakfast Burrito") == "chorizo-breakfast-burrito"
    assert slug("Pollo a la Brasa!!") == "pollo-a-la-brasa"
    assert slug("  Ceviche  ") == "ceviche"
    assert slug("Caf\u00e9 Con Leche") == "caf-con-leche"
    assert slug("") == "dish"
    assert slug("!!!") == "dish"
    assert len(slug("x" * 80)) == 40


def test_segment_lines() -> None:
    from ingest.frames import segment_lines

    assert segment_lines([[5.3, 6.72, " This is from Taqueria Nopal."]]) == \
        "[5.3-6.7] This is from Taqueria Nopal."
    assert segment_lines([]) == ""


def test_normalize() -> None:
    """Belt and braces on the model's reply, so a slip cannot reach the DB."""
    from ingest.frames import normalize

    times = [0, 2, 4, 6, 8, 10, 12]
    out = normalize({
        "picks": [
            {"dish": "Tacos", "t": 5.4, "confidence": 1.7, "shown": True, "why": "close up"},
            {"dish": "Ghost Dish", "t": 4, "confidence": 0.9, "shown": True, "why": "x"},
            {"dish": "Horchata", "t": 8, "confidence": 0.9, "shown": False, "why": "not shown"},
        ],
        "hero": {"t": 11.6, "confidence": 0.8},
        "venue": {"t": 2, "confidence": -1, "shown": True},
    }, ["Tacos", "Horchata", "Flan"], times)

    picks = {p["dish"]: p for p in out["picks"]}
    # a dish the input never named is dropped entirely
    assert set(picks) == {"Tacos", "Horchata", "Flan"}, set(picks)
    # t snaps to a sampled second; confidence clamps into [0, 1]
    assert picks["Tacos"]["t"] == 6 and picks["Tacos"]["confidence"] == 1.0
    # shown false means no timestamp and no confidence to publish
    assert picks["Horchata"]["shown"] is False
    assert picks["Horchata"]["t"] is None and picks["Horchata"]["confidence"] == 0.0
    # a dish the model ignored still gets a row saying we looked
    assert picks["Flan"] == {"dish": "Flan", "t": None, "confidence": 0.0,
                             "shown": False, "why": ""}, picks["Flan"]
    assert out["hero"] == {"t": 12, "confidence": 0.8}, out["hero"]
    assert out["venue"] == {"t": 2, "confidence": 0.0}, out["venue"]

    # a reply with nothing usable in it still yields one row per dish
    empty = normalize({}, ["Tacos"], times)
    assert empty["picks"] == [{"dish": "Tacos", "t": None, "confidence": 0.0,
                               "shown": False, "why": ""}]
    assert empty["hero"] == {"t": None, "confidence": 0.0}


def test_parse_whisper_json() -> None:
    """whisper-cli -oj gives millisecond offsets; segments are seconds."""
    from ingest.transcribe import parse_whisper_json

    doc = {"transcription": [
        {"timestamps": {"from": "00:00:05,300", "to": "00:00:06,720"},
         "offsets": {"from": 5300, "to": 6720},
         "text": " This is from Taqueria Nopal."},
        {"offsets": {"from": 6720, "to": 9640}, "text": "   "},
    ]}
    assert parse_whisper_json(doc) == [[5.3, 6.72, "This is from Taqueria Nopal."]]
    assert parse_whisper_json({}) == []


def _video(path, seconds, audio=True, colours=None):
    """A small real video: testsrc (or a colour per half second) with a tone."""
    import subprocess
    if colours:
        src = ";".join(f"color=c={c}:s=90x160:r=30:d=0.5[s{i}]" for i, c in enumerate(colours))
        cat = "".join(f"[s{i}]" for i in range(len(colours)))
        graph = [f"{src};{cat}concat=n={len(colours)}:v=1:a=0[v]"]
        if audio:
            graph = [graph[0] + f";sine=frequency=440:duration={len(colours) / 2}[a]"]
        args = ["-filter_complex", graph[0], "-map", "[v]"] + (["-map", "[a]"] if audio else [])
    else:
        args = ["-f", "lavfi", "-i", f"testsrc=size=90x160:rate=30:duration={seconds}"]
        if audio:
            args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args, "-pix_fmt", "yuv420p",
                    "-c:a", "aac", str(path)] if audio else
                   ["ffmpeg", "-v", "error", "-y", *args, "-pix_fmt", "yuv420p", str(path)],
                   check=True)
    return path


def test_archive() -> None:
    """The archive replaces the video: one frame per whole second and the
    audio. It is put in place only once it checks out, and verify=True reads
    it back -- that is what prune --videos trusts before deleting."""
    import shutil
    from pathlib import Path
    from ingest import frames

    if not shutil.which("ffmpeg"):
        print("  (test_archive skipped: no ffmpeg)")
        return
    saved = frames.ARCHIVE_DIR
    with tempfile.TemporaryDirectory() as tmp:
        frames.ARCHIVE_DIR = Path(tmp) / "archive"
        try:
            v = _video(Path(tmp) / "V.mp4", 6)
            assert frames.archive_source("V") is None
            assert frames.archive_is_complete("V", 6) is False
            n = frames.build_archive(v, "V", 6)
            assert n >= 5, n
            assert frames.archive_is_complete("V", 6) is True
            assert frames.archive_is_complete("V", 6, verify=True) is True
            assert frames.archive_source("V") == frames.archive_path("V")
            got = frames.probe(frames.archive_path("V"))
            assert got["audio"] is True and got["frames"] >= 5, got
            # verify holds the file to the reel's own length
            assert frames.archive_is_complete("V", 30, verify=True) is False
            # a silent reel archives without audio
            q = _video(Path(tmp) / "Q.mp4", 4, audio=False)
            frames.build_archive(q, "Q", 4)
            assert frames.probe(frames.archive_path("Q"))["audio"] is False
            # an archive that comes out short is never put in place
            try:
                frames.build_archive(q, "SHORT", 40)
                raise AssertionError("a short archive must raise")
            except RuntimeError:
                pass
            assert not frames.archive_path("SHORT").exists()
            assert list(frames.ARCHIVE_DIR.glob("*.tmp.mp4")) == []
        finally:
            frames.ARCHIVE_DIR = saved


def test_build_content() -> None:
    """Every image is preceded by its own timestamp label, or the model has
    no way to name the frame it picked."""
    from ingest.frames import build_content

    content = build_content(
        "a caption", [[1.0, 2.0, "hello"]],
        [{"name": "Tacos", "quote": "so good"}],
        [(0, b"\xff\xd8one"), (2, b"\xff\xd8two")])

    assert content[0]["type"] == "text"
    head = content[0]["text"]
    assert "a caption" in head and "[1.0-2.0] hello" in head
    assert "Tacos" in head and "so good" in head

    labels = [c["text"] for c in content if c["type"] == "text"]
    assert "t=0s" in labels and "t=2s" in labels, labels
    # label immediately before its image, in order
    kinds = [c["type"] for c in content]
    assert kinds == ["text", "text", "image", "text", "image"], kinds
    assert content[2]["source"]["media_type"] == "image/jpeg"

    # no frames at all is legal -- caption and transcript still say something
    assert all(c["type"] == "text"
               for c in build_content("c", [], [{"name": "X", "quote": ""}], []))


def test_model_id() -> None:
    """--model wins over the env var, which wins over the default."""
    import os
    from ingest import frames

    os.environ.pop("FRAMES_MODEL", None)
    assert frames.model_id() == frames.DEFAULT_MODEL == "claude-sonnet-5-5"
    os.environ["FRAMES_MODEL"] = "claude-opus-5-5"
    assert frames.model_id() == "claude-opus-5-5"
    assert frames.model_id("claude-haiku-5-5") == "claude-haiku-5-5"
    os.environ.pop("FRAMES_MODEL", None)



def test_frames_todo() -> None:
    """Selection: a post with a video and unfinished frame work is picked;
    one that is complete is not; --force ignores completion."""
    import os
    import tempfile
    from pathlib import Path
    from ingest import cli, db, fetch, frames

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        media = Path(tmp) / "media"
        media.mkdir()
        fetch.MEDIA_DIR = media
        frames.ARCHIVE_DIR = Path(tmp) / "archive"
        conn = db.connect()

        # two posts, both with a video on disk
        for pid, sc in ((1, "AAA"), (2, "BBB")):
            conn.execute("INSERT INTO posts (id, url, shortcode, status, "
                         "duration_seconds, segments) VALUES (?, ?, ?, 'ok', 10, NULL)",
                         (pid, f"u{pid}", sc))
            (media / f"{sc}.mp4").write_bytes(b"x")
            conn.execute("INSERT INTO extractions (id, post_id, content_type) "
                         "VALUES (?, ?, 'restaurant_review')", (pid, pid))
            # each reel names its own geocoded place: the default scope is
            # reels that reach the map
            conn.execute("INSERT INTO mentions (id, extraction_id, restaurant_name, city) "
                         "VALUES (?, ?, ?, 'LA')", (pid, pid, f"Spot {sc}"))
            conn.execute("INSERT INTO places (place_key, name, city, lat, lon) "
                         "VALUES (?, ?, 'LA', 34.0, -118.2)", (f"spot {sc.lower()}|la", f"Spot {sc}"))
            conn.execute("INSERT INTO items (id, mention_id, item, item_type, "
                         "stance) VALUES (?, ?, 'Tacos', 'dish', 'mentioned')",
                         (pid * 10, pid))
        # a third post has no video on disk
        conn.execute("INSERT INTO posts (id, url, shortcode, status, "
                     "duration_seconds) VALUES (3, 'u3', 'CCC', 'ok', 10)")
        conn.commit()

        todo = cli.frames_todo(conn, None, None, False)
        assert [r["shortcode"] for r in todo] == ["AAA", "BBB"], \
            [r["shortcode"] for r in todo]

        def codes(*a, **k):
            return [r["shortcode"] for r in cli.frames_todo(conn, *a, **k)]

        # finish post 1: segments and both frame tables. No archive -- it is
        # opt-in (--archive), so a reel is done without one.
        conn.execute("UPDATE posts SET segments = '[]' WHERE id = 1")
        conn.commit()
        db.save_dish_frames(conn, 1, [{"item_id": 10, "t": 2, "confidence": 0.9,
                                       "shown": True, "why": "", "path": "AAA/tacos.jpg"}],
                            {"t": 2, "confidence": 0.9}, {"t": 1, "confidence": 0.4},
                            "claude-haiku-4-5", "2026-09-09T00:00:00+00:00")
        assert codes(None, None, False) == ["BBB"]

        # --archive still wants AAA's archive, until there is one
        assert codes(None, None, False, archive=True) == ["AAA", "BBB"]
        frames.ARCHIVE_DIR.mkdir(parents=True)
        frames.archive_path("AAA").write_bytes(b"x")
        assert codes(None, None, False, archive=True) == ["BBB"]

        # a reel whose video was pruned is still worked from its archive
        (media / "AAA.mp4").unlink()
        assert codes(None, None, True) == ["AAA", "BBB"]

        # --force brings a finished post back
        assert codes(None, None, True) == ["AAA", "BBB"]
        # --post-id narrows to one
        assert codes(None, 2, False) == ["BBB"]

        # --published: exactly the reels the site's index carries
        index = Path(tmp) / "places.json"
        index.write_text('{"places": [{"clips": [{"url": "https://www.instagram.com/reel/BBB/"}]}]}')
        assert codes(None, None, True, published=str(index)) == ["BBB"]

        # a place that never geocoded is not on the map: the default scope
        # leaves that reel (and its video) alone
        conn.execute("UPDATE places SET lat = NULL, lon = NULL WHERE place_key = 'spot bbb|la'")
        conn.commit()
        assert codes(None, None, True) == ["AAA"]
        conn.close()


def test_pick_params() -> None:
    """The request every reel sends. The system prompt is the one cache
    breakpoint: it is identical for every reel, and everything after it (the
    caption, transcript, dishes and frames) is unique, so a marker anywhere
    later would only pay the cache-write premium on bytes never read back."""
    import json
    import os
    from ingest import frames

    dishes = [{"name": "Tacos", "quote": ""}]
    shot = [(0, b"\xff\xd8x\xff\xd9")]
    p = frames.pick_params("cap", [[0.0, 1.0, "hi"]], dishes, shot,
                           "claude-haiku-5-5", effort="low")
    assert p["model"] == "claude-haiku-5-5"
    assert p["system"] == [{"type": "text", "text": frames.SYSTEM,
                            "cache_control": {"type": "ephemeral"}}], p["system"]
    assert p["output_config"]["effort"] == "low"
    assert p["output_config"]["format"]["schema"] is frames.REPLY_SCHEMA
    assert "cache_control" not in p                      # no automatic breakpoint
    assert not any("cache_control" in b for b in p["messages"][0]["content"])

    # the cached prefix is byte-identical from one reel to the next
    q = frames.pick_params("other caption", [], [{"name": "Pho"}], [], "claude-haiku-5-5",
                           effort="low")
    for key in ("system", "output_config", "model", "max_tokens"):
        assert json.dumps(p[key], sort_keys=True) == json.dumps(q[key], sort_keys=True), key

    # batches ask for the hour-long cache: a batch's requests run in no
    # particular order over minutes, not one after another
    b = frames.pick_params("cap", [], dishes, [], "claude-haiku-5-5", cache_ttl="1h")
    assert b["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}

    # effort: the argument, then FRAMES_EFFORT, then the default
    os.environ["FRAMES_EFFORT"] = "high"
    try:
        assert frames.pick_params("c", [], dishes, [])["output_config"]["effort"] == "high"
    finally:
        os.environ.pop("FRAMES_EFFORT")
    assert frames.pick_params("c", [], dishes, [])["output_config"]["effort"] == \
        frames.DEFAULT_EFFORT


def test_store_frame() -> None:
    """A picked frame is stored from the frames cut for this reel, written
    beside its destination and renamed into place."""
    import shutil
    import subprocess
    from pathlib import Path
    from ingest import frames

    if not shutil.which("ffmpeg"):
        print("  (test_store_frame skipped: no ffmpeg)")
        return
    saved = frames.FRAMES_DIR
    with tempfile.TemporaryDirectory() as tmp:
        frames.FRAMES_DIR = Path(tmp) / "frames"
        try:
            video = Path(tmp) / "V.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc=size=90x160:rate=10:duration=3",
                            "-pix_fmt", "yuv420p", str(video)], check=True)
            cut = frames.cut_seconds(video, [1, 2, 30, None])
            assert sorted(cut) == [1, 2], sorted(cut)       # past the end: nothing
            assert frames.store_frame("V", 1, "tacos", cut) == "V/tacos.jpg"
            assert (frames.FRAMES_DIR / "V/tacos.jpg").read_bytes() == cut[1]
            assert frames.store_frame("V", 30, "late", cut) is None
            assert not (frames.FRAMES_DIR / "V/late.jpg").exists()
            assert list((frames.FRAMES_DIR / "V").glob("*.tmp")) == []
            assert frames.store_frame("V", 1, "none") is None   # nothing to take it from
            assert frames.cut_seconds(None, [1]) == {} and frames.cut_seconds(video, []) == {}
        finally:
            frames.FRAMES_DIR = saved


def _rgb(jpeg: bytes) -> tuple:
    """A JPEG's average colour, via ffmpeg (no imaging library here)."""
    import subprocess
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "image2pipe", "-c:v", "mjpeg", "-i", "-",
         "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        input=jpeg, capture_output=True).stdout
    return tuple(out[:3])


def test_one_second_everywhere() -> None:
    """The frame the model is shown as "t=3s", the frame stored for t=3 and
    second 3 of the archive are the same picture.

    They were not: the model's frames came from fps=1/stride, which takes
    the frame nearest each slot anywhere within +/- stride/2 seconds, while
    the stored frame is second t. A pick of "t=72" stored a frame up to
    1.5 s away (5 s on a long reel) -- on a fast-cut reel, the previous
    dish. Here the colour changes every half second, so any two definitions
    of "second t" that differ show different colours."""
    import shutil
    from pathlib import Path
    from ingest import frames

    if not shutil.which("ffmpeg"):
        print("  (test_one_second_everywhere skipped: no ffmpeg)")
        return
    colours = ["red", "lime", "blue", "yellow", "magenta", "cyan", "white", "black",
               "orange", "purple", "gray", "navy", "olive", "teal"]
    saved = frames.ARCHIVE_DIR
    with tempfile.TemporaryDirectory() as tmp:
        frames.ARCHIVE_DIR = Path(tmp) / "archive"
        try:
            video = _video(Path(tmp) / "V.mp4", 7, colours=colours)
            times = [0, 3, 6]                              # a stride of 3
            shown = dict(frames.model_frames(video, times))
            cut = frames.cut_seconds(video, times)
            frames.build_archive(video, "V", 7)
            kept = frames.cut_seconds(frames.archive_path("V"), times)
            again = dict(frames.model_frames(frames.archive_path("V"), times))
            assert sorted(shown) == sorted(cut) == sorted(kept) == sorted(again) == times, \
                (sorted(shown), sorted(cut), sorted(kept), sorted(again))

            def near(a, b):
                return all(abs(x - y) <= 40 for x, y in zip(a, b))
            for t in times:
                assert near(_rgb(shown[t]), _rgb(cut[t])), (t, _rgb(shown[t]), _rgb(cut[t]))
                assert near(_rgb(cut[t]), _rgb(kept[t])), (t, _rgb(cut[t]), _rgb(kept[t]))
                assert near(_rgb(again[t]), _rgb(shown[t])), (t, _rgb(again[t]), _rgb(shown[t]))
            assert not near(_rgb(cut[0]), _rgb(cut[3]))    # and the seconds do differ
        finally:
            frames.ARCHIVE_DIR = saved


def test_video_shortcodes() -> None:
    """One directory listing answers "has a video" for every reel, by the
    same rule as video_path: leftovers (.wav, .json, .m4a, a download's
    .part) are not videos."""
    from pathlib import Path
    from ingest import fetch

    saved = fetch.MEDIA_DIR
    with tempfile.TemporaryDirectory() as tmp:
        fetch.MEDIA_DIR = Path(tmp)
        try:
            for n in ("AAA.mp4", "BBB.wav", "BBB.json", "CCC.m4a",
                      "DDD.fdash-1v.mp4.part", "EEE.json", "FFF.webm", ".shrink-swept",
                      "AAA.shrunk.mp4", "GGG.shrunk.mp4"):
                (Path(tmp) / n).write_bytes(b"x")
            (Path(tmp) / "avatars").mkdir()
            assert fetch.video_shortcodes() == {"AAA", "FFF"}, fetch.video_shortcodes()
            # a shrink in progress writes <sc>.shrunk.mp4 beside the video and
            # renames it over; it is never the video
            assert fetch.video_files()["AAA"].name == "AAA.mp4"
            for sc in ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG"):
                assert (fetch.video_path(sc) is not None) == (sc in {"AAA", "FFF"}), sc
            assert fetch.video_path("AAA").name == "AAA.mp4"
        finally:
            fetch.MEDIA_DIR = saved


def test_duplicate_dish_names() -> None:
    """A roundup can name the same dish at ten restaurants. The model is
    asked once per unique name and every item sharing it gets a row --
    otherwise the primary key collides and the post is never finished."""
    import os
    import tempfile
    from ingest import db, frames

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "dup.db")
        conn = db.connect()
        conn.execute("INSERT INTO posts (id, url, shortcode, status) "
                     "VALUES (1, 'u', 'DUP', 'ok')")
        conn.execute("INSERT INTO extractions (id, post_id, content_type) "
                     "VALUES (1, 1, 'restaurant_review')")
        conn.execute("INSERT INTO mentions (id, extraction_id) VALUES (1, 1)")
        for i in (10, 11, 12):
            conn.execute("INSERT INTO items (id, mention_id, item, item_type, "
                         "stance) VALUES (?, 1, 'Breakfast Burrito', 'dish', "
                         "'mentioned')", (i,))
        conn.commit()

        items = db.latest_items(conn, 1)
        by_name = {}
        for i in items:
            by_name.setdefault(i["item"], []).append(i["id"])
        names = list(by_name)
        assert names == ["Breakfast Burrito"], names          # asked once
        assert by_name["Breakfast Burrito"] == [10, 11, 12]   # answered thrice

        out = frames.normalize(
            {"picks": [{"dish": "Breakfast Burrito", "t": 4, "confidence": 0.9,
                        "shown": True, "why": "held up"}],
             "hero": {"t": 4, "confidence": 0.9}, "venue": {"t": 0, "confidence": 0.1}},
            names, [0, 2, 4, 6])
        rows = [{"item_id": iid, "t": p["t"], "confidence": p["confidence"],
                 "shown": p["shown"], "why": p["why"], "path": "DUP/breakfast-burrito.jpg"}
                for p in out["picks"] for iid in by_name[p["dish"]]]
        assert len(rows) == 3, rows
        db.save_dish_frames(conn, 1, rows, out["hero"], out["venue"],
                            "claude-haiku-4-5", "2026-09-09T00:00:00+00:00")

        # every item answered, so the post can actually reach "done"
        assert db.frame_state(conn, 1) == {"has_post_frames": True,
                                           "missing_items": 0}
        conn.close()



def test_video_prunable() -> None:
    """A video may only be deleted once everything derived from it exists:
    the transcript, the archive, and -- for a reel on the map -- every
    frame row. Missing any one keeps the video."""
    import os
    import tempfile
    from pathlib import Path
    from ingest import cli, db, frames

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        frames.ARCHIVE_DIR = Path(tmp) / "archive"
        conn = db.connect()
        conn.execute("INSERT INTO posts (id, url, shortcode, status, "
                     "duration_seconds, low_content, segments) "
                     "VALUES (1, 'u', 'AAA', 'ok', 10, 0, NULL)")
        conn.execute("INSERT INTO extractions (id, post_id, content_type) "
                     "VALUES (1, 1, 'restaurant_review')")
        conn.execute("INSERT INTO mentions (id, extraction_id) VALUES (1, 1)")
        conn.execute("INSERT INTO items (id, mention_id, item, item_type, stance) "
                     "VALUES (10, 1, 'Tacos', 'dish', 'mentioned')")
        conn.commit()

        def row():
            return conn.execute(
                "SELECT p.id, p.shortcode, p.duration_seconds, p.low_content, "
                "p.segments, (SELECT e.content_type FROM extractions e "
                " WHERE e.post_id = p.id ORDER BY e.id DESC LIMIT 1) AS content_type "
                "FROM posts p WHERE p.id = 1").fetchone()

        assert cli.video_prunable(conn, row()) is False   # nothing done yet
        # off the map, the archive alone will do: it keeps the audio, so the
        # timestamps can be made from it if the reel ever reaches the map
        frames.ARCHIVE_DIR.mkdir(parents=True)
        frames.archive_path("AAA").write_bytes(b"x")
        assert cli.video_prunable(conn, row(), on_map=frozenset()) is True
        assert cli.video_prunable(conn, row(), on_map=frozenset({"AAA"})) is False
        frames.archive_path("AAA").unlink()

        conn.execute("UPDATE posts SET segments = '[]' WHERE id = 1")
        conn.commit()
        assert cli.video_prunable(conn, row()) is False   # no archive

        frames.archive_path("AAA").write_bytes(b"x")
        assert cli.video_prunable(conn, row()) is False   # no frame rows
        # ...unless the reel is off the map: it can be framed from the archive
        assert cli.video_prunable(conn, row(), on_map=frozenset()) is True
        assert cli.video_prunable(conn, row(), on_map=frozenset({"AAA"})) is False

        db.save_dish_frames(conn, 1, [{"item_id": 10, "t": 2, "confidence": 0.9,
                                       "shown": True, "why": "", "path": "AAA/tacos.jpg"}],
                            {"t": 2, "confidence": 0.9}, {"t": 1, "confidence": 0.2},
                            "claude-haiku-4-5", "2026-09-09T00:00:00+00:00")
        assert cli.video_prunable(conn, row()) is True    # all three present

        # an unpublished type never needed a model call, so archive plus
        # transcript is the whole bar for it
        conn.execute("UPDATE extractions SET content_type = 'other' WHERE id = 1")
        conn.execute("DELETE FROM post_frames")
        conn.commit()
        assert cli.video_prunable(conn, row()) is True

        # a music-only reel has no transcript to wait for
        conn.execute("UPDATE posts SET segments = NULL, low_content = 1 WHERE id = 1")
        conn.commit()
        assert cli.video_prunable(conn, row()) is True
        conn.close()


def test_prune_videos() -> None:
    """prune --videos --archive, end to end on real (tiny) videos: each
    ready reel is archived, the archive read back, then the video deleted;
    everything not ready keeps its video. --dry-run deletes nothing."""
    import os
    import shutil
    import time
    from pathlib import Path
    from ingest import cli, db, fetch, frames

    if not shutil.which("ffmpeg"):
        print("  (test_prune_videos skipped: no ffmpeg)")
        return
    saved = fetch.MEDIA_DIR, frames.ARCHIVE_DIR
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        media = Path(tmp) / "media"
        media.mkdir()
        fetch.MEDIA_DIR, frames.ARCHIVE_DIR = media, Path(tmp) / "archive"
        try:
            conn = db.connect()
            old = time.time() - 3 * 86400
            # AAA on the map, framed; BBB off the map; CCC on the map, not
            # framed; DDD fetched an hour ago; EEE queued for extraction;
            # FFF on the map, never transcribed; GGG off it, never transcribed
            for pid, sc, ct in ((1, "AAA", "restaurant_review"), (2, "BBB", "other"),
                                (3, "CCC", "restaurant_review"), (4, "DDD", "other"),
                                (5, "EEE", "other"), (6, "FFF", "other"), (7, "GGG", "other")):
                conn.execute("INSERT INTO posts (id, url, shortcode, status, duration_seconds, "
                             "low_content, segments) VALUES (?, ?, ?, 'ok', 4, 0, ?)",
                             (pid, f"u{pid}", sc, None if sc in ("FFF", "GGG") else "[]"))
                conn.execute("INSERT INTO extractions (id, post_id, content_type) VALUES (?, ?, ?)",
                             (pid, pid, ct))
                conn.execute("INSERT INTO mentions (id, extraction_id) VALUES (?, ?)", (pid, pid))
                conn.execute("INSERT INTO items (id, mention_id, item, item_type, stance) "
                             "VALUES (?, ?, 'Tacos', 'dish', 'mentioned')", (pid * 10, pid))
                v = _video(media / f"{sc}.mp4", 4)
                if sc != "DDD":
                    os.utime(v, (old, old))
            db.save_dish_frames(conn, 1, [{"item_id": 10, "t": 1, "confidence": 0.9,
                                           "shown": True, "why": "", "path": "AAA/tacos.jpg"}],
                                {"t": 1, "confidence": 0.9}, {"t": 0, "confidence": 0.1},
                                "claude-sonnet-5-5", "2026-10-10T00:00:00+00:00")
            conn.execute("CREATE TABLE extract_queue (post_id INTEGER PRIMARY KEY, queued_at TEXT)")
            conn.execute("INSERT INTO extract_queue VALUES (5, 'now')")
            conn.commit()
            index = Path(tmp) / "places.json"
            index.write_text('{"places": [{"clips": [{"url": "https://www.instagram.com/reel/AAA/"},'
                             ' {"url": "https://www.instagram.com/reel/CCC/"},'
                             ' {"url": "https://www.instagram.com/reel/FFF/"}]}]}')

            def videos():
                return sorted(p.stem for p in media.glob("*.mp4"))

            cli.cmd_prune(conn, True, True, str(index), True)        # dry run
            assert videos() == ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG"]
            assert not frames.ARCHIVE_DIR.exists() or not list(frames.ARCHIVE_DIR.iterdir())

            cli.cmd_prune(conn, False, True, str(index), False)      # no --archive
            assert len(videos()) == 7                                # nothing has one

            cli.cmd_prune(conn, False, True, str(index), True)
            assert videos() == ["CCC", "DDD", "EEE", "FFF"], videos()
            for sc in ("AAA", "BBB", "GGG"):
                assert frames.archive_is_complete(sc, 4, verify=True), sc
            for sc in ("CCC", "DDD", "EEE", "FFF"):
                assert not frames.archive_path(sc).exists(), sc
            conn.close()
        finally:
            fetch.MEDIA_DIR, frames.ARCHIVE_DIR = saved




def main() -> None:
    test_schema()
    test_frame_rows()
    test_model_times()
    test_slug()
    test_segment_lines()
    test_normalize()
    test_parse_whisper_json()
    test_archive()
    test_build_content()
    test_model_id()
    test_frames_todo()
    test_pick_params()
    test_store_frame()
    test_video_shortcodes()
    test_one_second_everywhere()
    test_duplicate_dish_names()
    test_video_prunable()
    test_prune_videos()
    print("all frames checks passed")


if __name__ == "__main__":
    main()

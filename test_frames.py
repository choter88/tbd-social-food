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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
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
    """Every timestamp is a whole second inside the video, and no reel sends
    more than 60 frames however long it is."""
    from ingest.frames import model_times

    assert model_times(30) == list(range(0, 30, 2)), model_times(30)
    t79 = model_times(79)
    assert t79[0] == 0 and t79[-1] <= 78 and all(isinstance(x, int) for x in t79)
    assert t79 == list(range(0, 79, 2)), t79
    assert len(model_times(180)) <= 60, len(model_times(180))
    assert len(model_times(600)) <= 60, len(model_times(600))
    # a stride never drops below 2s, so a short reel is not sampled per-frame
    assert model_times(10) == [0, 2, 4, 6, 8], model_times(10)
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


def test_strip_completeness() -> None:
    """A strip counts as complete at one file per whole second, less one for
    the rounding at the tail. prune --videos reads exactly this."""
    import tempfile
    from pathlib import Path
    from ingest import frames

    with tempfile.TemporaryDirectory() as tmp:
        frames.STRIP_DIR = Path(tmp)
        d = frames.strip_dir_for("ABC")
        d.mkdir(parents=True)
        for i in range(9):
            (d / f"{i:03d}.jpg").write_bytes(b"x")
        assert frames.strip_is_complete("ABC", 10) is True
        assert frames.strip_is_complete("ABC", 30) is False
        assert frames.strip_is_complete("ZZZ", 10) is False
        assert frames.strip_frame("ABC", 3) == d / "003.jpg"
        assert frames.strip_frame("ABC", 99) is None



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
    assert frames.model_id() == frames.DEFAULT_MODEL == "claude-sonnet-5"
    os.environ["FRAMES_MODEL"] = "claude-opus-5"
    assert frames.model_id() == "claude-opus-5"
    assert frames.model_id("claude-haiku-4-5") == "claude-haiku-4-5"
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
        frames.STRIP_DIR = Path(tmp) / "strips"
        conn = db.connect()

        # two posts, both with a video on disk
        for pid, sc in ((1, "AAA"), (2, "BBB")):
            conn.execute("INSERT INTO posts (id, url, shortcode, status, "
                         "duration_seconds, segments) VALUES (?, ?, ?, 'ok', 10, NULL)",
                         (pid, f"u{pid}", sc))
            (media / f"{sc}.mp4").write_bytes(b"x")
            conn.execute("INSERT INTO extractions (id, post_id, content_type) "
                         "VALUES (?, ?, 'restaurant_review')", (pid, pid))
            conn.execute("INSERT INTO mentions (id, extraction_id) VALUES (?, ?)",
                         (pid, pid))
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

        # finish post 1 completely: segments, a strip, and both frame tables
        conn.execute("UPDATE posts SET segments = '[]' WHERE id = 1")
        conn.commit()
        d = frames.strip_dir_for("AAA")
        d.mkdir(parents=True)
        for i in range(9):
            (d / f"{i:03d}.jpg").write_bytes(b"x")
        db.save_dish_frames(conn, 1, [{"item_id": 10, "t": 2, "confidence": 0.9,
                                       "shown": True, "why": "", "path": "AAA/tacos.jpg"}],
                            {"t": 2, "confidence": 0.9}, {"t": 1, "confidence": 0.4},
                            "claude-haiku-4-5", "2026-09-09T00:00:00+00:00")

        assert [r["shortcode"] for r in cli.frames_todo(conn, None, None, False)] == ["BBB"]
        # --force brings a finished post back
        assert [r["shortcode"] for r in cli.frames_todo(conn, None, None, True)] == \
            ["AAA", "BBB"]
        # --post-id narrows to one
        assert [r["shortcode"] for r in cli.frames_todo(conn, None, 2, False)] == ["BBB"]
        conn.close()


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
    the transcript, a complete strip, and (for a published type) every
    frame row. Missing any one of the three keeps the video."""
    import os
    import tempfile
    from pathlib import Path
    from ingest import cli, db, frames

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        frames.STRIP_DIR = Path(tmp) / "strips"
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

        conn.execute("UPDATE posts SET segments = '[]' WHERE id = 1")
        conn.commit()
        assert cli.video_prunable(conn, row()) is False   # no strip

        d = frames.strip_dir_for("AAA")
        d.mkdir(parents=True)
        for i in range(9):
            (d / f"{i:03d}.jpg").write_bytes(b"x")
        assert cli.video_prunable(conn, row()) is False   # no frame rows

        db.save_dish_frames(conn, 1, [{"item_id": 10, "t": 2, "confidence": 0.9,
                                       "shown": True, "why": "", "path": "AAA/tacos.jpg"}],
                            {"t": 2, "confidence": 0.9}, {"t": 1, "confidence": 0.2},
                            "claude-haiku-4-5", "2026-09-09T00:00:00+00:00")
        assert cli.video_prunable(conn, row()) is True    # all three present

        # an unpublished type never needed a model call, so strip plus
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



def main() -> None:
    test_schema()
    test_frame_rows()
    test_model_times()
    test_slug()
    test_segment_lines()
    test_normalize()
    test_parse_whisper_json()
    test_strip_completeness()
    test_build_content()
    test_model_id()
    test_frames_todo()
    test_duplicate_dish_names()
    test_video_prunable()
    print("all frames checks passed")


if __name__ == "__main__":
    main()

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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 12
        conn.close()

        # a v11 file migrates additively and keeps its rows
        old = os.path.join(tmp, "old.db")
        c = sqlite3.connect(old)
        c.executescript(
            "PRAGMA user_version = 11;"
            "CREATE TABLE posts (id INTEGER PRIMARY KEY, shortcode TEXT,"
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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 12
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


def main() -> None:
    test_schema()
    test_frame_rows()
    print("all frames checks passed")


if __name__ == "__main__":
    main()

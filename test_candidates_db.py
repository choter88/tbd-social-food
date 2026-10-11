"""Smallest check that fails if the candidates table or its helpers break.

Run with: python test_candidates_db.py
"""

import os
import tempfile

os.environ["REELS_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")

from ingest import db  # noqa: E402  (REELS_DB must be set before connect)


def test_candidates() -> None:
    conn = db.connect()
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 13   # candidates arrived in v13

    src = {"url": "https://r.com/1", "quote": "honest", "polarity": "recommended",
           "angle": "reddit"}
    db.upsert_candidate(conn, "eatsatx", "austin", src, "2026-09-20T00:00:00Z")
    db.upsert_candidate(conn, "eatsatx", "austin", src, "2026-09-20T00:00:00Z")  # same url: no dup
    db.upsert_candidate(conn, "eatsatx", "austin",
                        {**src, "url": "https://r.com/2", "polarity": "called_out"}, "x")
    db.upsert_candidate(conn, "eatsatx", "nyc", src, "x")  # same handle, other city: own row
    conn.commit()

    rows = db.candidates(conn, "austin", "found")
    assert len(rows) == 1
    assert rows[0]["endorsements"] == 0          # +1 recommended, -1 called_out
    assert rows[0]["sources"].count("https://") == 2
    assert len(db.candidates(conn, "nyc", "found")) == 1

    db.set_candidate(conn, "eatsatx", "austin", status="dropped", reason="brand")
    db.upsert_candidate(conn, "eatsatx", "austin",
                        {**src, "url": "https://r.com/3"}, "x")
    assert db.candidates(conn, "austin", "dropped")[0]["reason"] == "brand"  # status kept
    assert db.candidates(conn, "austin", "found") == []

    try:
        db.set_candidate(conn, "eatsatx", "austin", nope=1)
        assert False, "unknown field accepted"
    except ValueError:
        pass

    db.mark_creator_kept(conn, "eatsatx", "austin", "media/avatars/eatsatx.jpg", "x")
    db.mark_creator_kept(conn, "eatsatx", "austin", "media/avatars/eatsatx.jpg", "x")
    row = db.creator_state(conn, "eatsatx")
    assert row["city"] == "austin" and row["avatar_path"].endswith("eatsatx.jpg")
    conn.close()


if __name__ == "__main__":
    test_candidates()
    print("candidates db checks passed")

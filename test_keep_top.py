"""`ingest keep <city> --top N`: the N best ranked candidates, by the same
rank the review sheet sorts on. Run with: python test_keep_top.py"""

import os
import tempfile

from ingest import cli, db


def row(conn, handle, status, endorsements, rate, followers, city="austin"):
    conn.execute(
        "INSERT INTO candidates (handle, city, sources, endorsements, status, "
        "disclosure_rate, followers) VALUES (?, ?, '[]', ?, ?, ?, ?)",
        (handle, city, endorsements, status, rate, followers))


def test_top_ranked() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        row(conn, "most_vouched", "ranked", 5, 0.2, 1000)
        row(conn, "honest_small", "ranked", 2, 1.0, 5000)     # ties on endorsements...
        row(conn, "promo_big", "ranked", 2, 0.1, 900000)      # ...disclosure breaks it
        row(conn, "nothing_hosted", "ranked", 2, None, 4000)  # no hosted posts = as good as 1.0
        row(conn, "rejected_star", "rejected", 9, 1.0, 50000) # never picked
        row(conn, "not_scored", "fetched", 9, None, 50000)    # never picked
        row(conn, "other_city", "ranked", 9, 1.0, 50000, city="miami")
        conn.commit()
        assert cli.top_ranked(conn, "austin", 3) == ["most_vouched", "honest_small", "nothing_hosted"]
        assert cli.top_ranked(conn, "austin", 10) == ["most_vouched", "honest_small",
                                                      "nothing_hosted", "promo_big"]  # fewer than N: all
        assert cli.top_ranked(conn, "boston", 10) == []


if __name__ == "__main__":
    test_top_ranked()
    print("keep --top checks passed")

"""Checks for `ingest prune-urls`. Run with: python test_prune_urls.py"""

import os
import tempfile
from pathlib import Path

from ingest import db
from ingest.cli import prune_urls

R = "https://www.instagram.com/reel/{}/"


def test_keeps_newest_per_creator_across_blocks() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        db.upsert_post(conn, url=R.format("done1"), shortcode="done1", status="ok")
        db.upsert_post(conn, url=R.format("gone1"), shortcode="gone1",
                       status="fetch_failed")
        db.exhaust(conn, "gone1")
        f = Path(tmp) / "urls.txt"
        f.write_text("\n".join([
            "# @alpha — 4 reels collected 2026-08-01",
            R.format("a1"), R.format("a2"), R.format("a3"), R.format("done1"),
            "# @beta — 1 reels collected 2026-08-01",
            R.format("b1"),
            "",
            "# @alpha — 3 reels collected 2026-09-01",   # later block = newer reels
            R.format("a4"), R.format("a5"), R.format("gone1"),
        ]) + "\n")
        pruned = Path(tmp) / "urls.pruned.txt"
        kept, dropped = prune_urls(conn, str(f), keep=3, dry_run=False,
                                   pruned_path=str(pruned))
        assert (kept, dropped) == (4, 2)          # alpha keeps 3, beta keeps 1; a2, a3 dropped
        out = f.read_text().splitlines()
        assert R.format("a4") in out and R.format("a5") in out and R.format("a1") in out
        assert R.format("a2") not in out and R.format("a3") not in out
        assert R.format("done1") not in out       # finished: dropped as prune_batch_file does
        assert R.format("gone1") in out           # exhausted: kept, as prune_batch_file does
        assert R.format("b1") in out
        assert out[0] == "# @alpha — 4 reels collected 2026-08-01"   # comments survive
        assert "" in out                                              # blank lines survive
        p = pruned.read_text().splitlines()
        assert p[0].startswith("# @alpha") and R.format("a2") in p and R.format("a3") in p


def test_dry_run_touches_nothing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        f = Path(tmp) / "urls.txt"
        body = "# @a — x\n" + R.format("x1") + "\n" + R.format("x2") + "\n"
        f.write_text(body)
        assert prune_urls(conn, str(f), keep=1, dry_run=True,
                          pruned_path=str(Path(tmp) / "p.txt")) == (1, 1)
        assert f.read_text() == body and not (Path(tmp) / "p.txt").exists()


if __name__ == "__main__":
    test_keeps_newest_per_creator_across_blocks()
    test_dry_run_touches_nothing()
    print("prune-urls checks passed")

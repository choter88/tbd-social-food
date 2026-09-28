"""`ingest site-logos ROSTER LOGOS`: a site creator with no logo gets their
profile photo from discovery, so they are not held back from the site.
Run with: python test_site_logos.py"""

import os
import tempfile
from pathlib import Path

from ingest import cli, db


def test_fills_only_missing_logos_from_avatars() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        os.environ["REELS_DB"] = str(t / "r.db")
        conn = db.connect()
        avatars = t / "avatars"; avatars.mkdir()
        logos = t / "logos"; logos.mkdir()
        (avatars / "newbie.jpg").write_bytes(b"NEW")          # discovered, kept
        (avatars / "haslogo.jpg").write_bytes(b"AVATAR")
        (logos / "haslogo.png").write_bytes(b"HAND-MADE")     # a hand-made logo wins
        roster = t / "creators.txt"
        roster.write_text("# creators with at least 20 places\nnewbie\nhaslogo\nnophoto\n"
                          "# thin  (3)\n")
        copied, missing = cli.fill_site_logos(conn, roster, logos, avatars)
        assert copied == ["newbie"] and missing == ["nophoto"], (copied, missing)
        assert (logos / "newbie.jpg").read_bytes() == b"NEW"
        assert (logos / "haslogo.png").read_bytes() == b"HAND-MADE"
        assert not (logos / "haslogo.jpg").exists()
        assert cli.fill_site_logos(conn, roster, logos, avatars) == ([], ["nophoto"])  # idempotent


if __name__ == "__main__":
    test_fills_only_missing_logos_from_avatars()
    print("site-logos checks passed")

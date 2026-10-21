"""The SQL that joins a mention to its place must build the same key the
geocoder stored it under -- geocode.place_key, not lower(trim()).

Run with: python test_place_joins.py  (no API keys or network needed)
"""

import contextlib
import io
import os
import tempfile
from pathlib import Path


def test_a_punctuated_accented_place_is_found() -> None:
    """"Moo's Café, Montréal" is stored as "moo s cafe|montreal". A join
    that lowercases and trims looks for "moo's café|montréal", finds
    nothing, and the reel drops out of the roster, the frames scope and the
    map-ready count."""
    from ingest import cli, db, fetch, frames, geocode

    saved = fetch.MEDIA_DIR, frames.ARCHIVE_DIR, os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            os.chdir(tmp)                       # cmd_status reads ./urls.txt
            os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
            fetch.MEDIA_DIR = Path(tmp) / "media"
            fetch.MEDIA_DIR.mkdir()
            frames.ARCHIVE_DIR = Path(tmp) / "archive"
            conn = db.connect()

            conn.execute("INSERT INTO posts (id, url, shortcode, status, duration_seconds, "
                         "raw_metadata) VALUES (1, 'u1', 'AAA', 'ok', 10, ?)",
                         ('{"channel": "moocreator"}',))
            (fetch.MEDIA_DIR / "AAA.mp4").write_bytes(b"x")
            conn.execute("INSERT INTO extractions (id, post_id, content_type) "
                         "VALUES (1, 1, 'restaurant_review')")
            conn.execute("INSERT INTO mentions (id, extraction_id, restaurant_name, city) "
                         "VALUES (1, 1, ' Moo''s Café ', 'Montréal')")
            key = geocode.place_key(" Moo's Café ", "Montréal")
            assert key == "moo s cafe|montreal", key
            conn.execute("INSERT INTO places (place_key, name, city, lat, lon) "
                         "VALUES (?, 'Moo''s Café', 'Montréal', 45.5, -73.6)", (key,))
            conn.commit()

            # the roster counts it as the creator's one mapped place
            roster = Path(tmp) / "creators.txt"
            roster.write_text("moocreator\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                cli.cmd_export_roster(conn, str(roster), 1)
            kept = [l for l in out.getvalue().splitlines() if l and not l.startswith("#")]
            assert kept == ["moocreator"], out.getvalue()

            # the frames default scope (MAPPED) sees the reel as on the map
            todo = cli.frames_todo(conn, None, None, False)
            assert [r["shortcode"] for r in todo] == ["AAA"], [r["shortcode"] for r in todo]

            # and status counts its mention as map-ready
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.cmd_status(conn)
            assert "map-ready: 1 of 1 mentions" in out.getvalue(), out.getvalue()

            # an unmapped place still keeps it out of all three
            conn.execute("UPDATE places SET lat = NULL, lon = NULL")
            conn.commit()
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                cli.cmd_export_roster(conn, str(roster), 1)
            assert "# moocreator  (0)" in out.getvalue(), out.getvalue()
            assert cli.frames_todo(conn, None, None, False) == []
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.cmd_status(conn)
            assert "map-ready: 0 of 1 mentions" in out.getvalue(), out.getvalue()
            conn.close()
        finally:
            fetch.MEDIA_DIR, frames.ARCHIVE_DIR = saved[:2]
            os.chdir(saved[2])


def main() -> None:
    test_a_punctuated_accented_place_is_found()
    print("place join checks passed")


if __name__ == "__main__":
    main()

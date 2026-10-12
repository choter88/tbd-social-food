"""`ingest shrink` must leave just-downloaded videos alone (a worker may be
shrinking them) and sweep them next time. Run with: python test_shrink_cutoff.py"""

import os
import tempfile
import time
from pathlib import Path

from ingest import cli, db, fetch


def test_recent_videos_skipped_and_swept_later() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        fetch.MEDIA_DIR = Path(tmp)
        probed = []
        fetch.height_of = lambda v: probed.append(v.name) or 800   # all already small
        old, new = Path(tmp) / "old.mp4", Path(tmp) / "new.mp4"
        old.write_bytes(b"x"); new.write_bytes(b"x")
        hour_ago = time.time() - 3600
        os.utime(old, (hour_ago, hour_ago))
        cli.cmd_shrink(conn, None, False)
        assert probed == ["old.mp4"], probed               # the fresh one is not touched
        marker = Path(tmp) / ".shrink-swept"
        assert marker.stat().st_mtime < time.time() - 500   # marker at the cutoff, not now
        # ten minutes later the fresh one is old enough, and still after the marker
        later = time.time() - 700
        os.utime(new, (later, later))
        os.utime(marker, (later - 60, later - 60))
        probed.clear()
        cli.cmd_shrink(conn, None, False)
        assert probed == ["new.mp4"], probed


def test_parse_height() -> None:
    """ffprobe's csv writer appends an empty field for a stream that carries
    side data (iPhone HDR uploads): "1920,". Reading that as "can't tell"
    left 434 videos (11 GB) at 1080p, every night, as already small."""
    assert fetch.parse_height("1920,\n") == 1920
    assert fetch.parse_height("800\n") == 800
    assert fetch.parse_height("1280,\n720\n") == 1280      # first video stream
    assert fetch.parse_height("") == 0
    assert fetch.parse_height("N/A\n") == 0


if __name__ == "__main__":
    test_parse_height()
    test_recent_videos_skipped_and_swept_later()
    print("shrink cutoff checks passed")

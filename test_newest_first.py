"""The backlog is drawn roughly newest first. Run with: python test_newest_first.py"""

import random

from ingest import fetch
from ingest.cli import next_chunk

R = "https://www.instagram.com/reel/{}/"
ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def code(n: int) -> str:
    """The shortcode of media id n (the inverse of fetch.media_pk)."""
    s = ""
    while n:
        n, r = divmod(n, 64)
        s = ALPHA[r] + s
    return s or "A"


def test_media_pk() -> None:
    assert fetch.media_pk("DdRdwzPuqlV") == 3986098042108029269   # the fixture reel's pk
    assert fetch.media_pk(code(123456789)) == 123456789
    # a private post's code carries 28 extra characters after the id
    assert fetch.media_pk("DS8O_GGEptknFzLZXoDOklTbNW5OApJs0mFmmo0") == fetch.media_pk("DS8O_GGEptk")
    assert fetch.media_pk(None) == 0 and fetch.media_pk("") == 0


def test_backlog_draws_from_the_newest() -> None:
    random.seed(1)
    ids = list(range(1_000, 1_000 + 500))
    pool = [R.format(code(i)) for i in ids]
    random.shuffle(pool)
    newest = {R.format(code(i)) for i in ids[-80:]}          # the newest 80 of 500
    for _ in range(50):
        c = next_chunk(pool, [], 10)
        assert len(c) == 10 and len(set(c)) == 10
        assert set(c) <= newest, "drew from beyond the newest slice"
    # not a strict order: two draws differ (no crawler-like sequence)
    assert next_chunk(pool, [], 10) != next_chunk(pool, [], 10)
    # links with no shortcode sort last but are still drawn once they are all that is left
    assert next_chunk(["https://www.instagram.com/share/x"], [], 10) == ["https://www.instagram.com/share/x"]


def test_retries_are_held_to_a_couple_per_chunk() -> None:
    """After a restart the reels that already failed sit at the top of the
    newest-first backlog -- 35 of the first 40 drawn on 2026-10-12, most of
    them deleted. They get a couple of slots, and the rest only when nothing
    new is left."""
    from ingest.cli import RETRIES_PER_CHUNK
    random.seed(2)
    new = [R.format(code(i)) for i in range(1_000, 1_200)]
    old = [R.format(code(i)) for i in range(5_000, 5_040)]   # newer ids than every new one
    pool = new + old
    for _ in range(30):
        c = next_chunk(pool, [], 10, set(old))
        assert len(c) == 10 and len(set(c)) == 10
        assert len(set(c) & set(old)) == RETRIES_PER_CHUNK, c
    # nothing new left: the retries fill the chunk
    assert sorted(next_chunk(old[:7], [], 10, set(old))) == sorted(old[:7])
    # no retries known: as before
    assert len(next_chunk(new, [], 10)) == 10


IG_EPOCH_MS = 1314220021721


def code_at(when: str) -> str:
    """A shortcode for a reel posted at ISO date `when`."""
    from datetime import datetime, timezone
    ms = int(datetime.fromisoformat(when).replace(tzinfo=timezone.utc).timestamp() * 1000)
    return code((ms - IG_EPOCH_MS) << 23)


def test_posted_at_and_age_cutoff() -> None:
    import os
    from datetime import date
    from ingest import cli
    assert fetch.posted_at("DdRdwzPuqlV").date() == date(2026, 9, 14)   # its real taken_at
    assert fetch.posted_at(None) is None
    old, new = R.format(code_at("2021-06-01")), R.format(code_at("2025-06-01"))
    os.environ["MAX_REEL_AGE_YEARS"] = "3"
    assert cli.too_old(old) and not cli.too_old(new)
    assert not cli.too_old("https://www.instagram.com/share/x")         # unknown age: kept
    os.environ["MAX_REEL_AGE_YEARS"] = "0"                               # 0 turns it off
    assert not cli.too_old(old)
    os.environ["MAX_REEL_AGE_YEARS"] = "3"


if __name__ == "__main__":
    test_media_pk()
    test_backlog_draws_from_the_newest()
    test_posted_at_and_age_cutoff()
    print("newest-first checks passed")

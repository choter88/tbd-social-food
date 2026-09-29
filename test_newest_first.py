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


if __name__ == "__main__":
    test_media_pk()
    test_backlog_draws_from_the_newest()
    print("newest-first checks passed")

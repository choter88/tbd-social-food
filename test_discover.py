"""Checks for the pure parts of creator discovery (no API calls).

Run with: python test_discover.py
"""

from ingest.discover import CITIES, city_name, clean_finding, ig_handles, passes


def test_cities() -> None:
    assert len(CITIES) == 15
    assert CITIES["denver"] == "Denver, Colorado" and CITIES["atlanta"] == "Atlanta, Georgia"
    # every metro needs its subreddit too: Denver was added without one and
    # its discovery died with KeyError halfway through (2026-09-27)
    from ingest.discover import SUBREDDITS
    assert set(SUBREDDITS) == set(CITIES), set(CITIES) ^ set(SUBREDDITS)
    assert city_name("nyc") == "New York City"
    try:
        city_name("gotham")
        assert False, "unknown slug accepted"
    except SystemExit as e:
        assert "austin" in str(e)


def test_clean_finding() -> None:
    f = clean_finding({"handle": "@Eats.ATX/", "url": "https://r.com/x",
                       "quote": "q" * 500, "polarity": "recommended"})
    assert f["handle"] == "eats.atx"
    assert len(f["quote"]) == 200
    assert clean_finding({"handle": "has space", "url": "https://r.com",
                          "quote": None, "polarity": "recommended"}) is None
    assert clean_finding({"handle": "ok", "url": "instagram.com/ok",
                          "quote": None, "polarity": "recommended"}) is None
    assert clean_finding({"handle": "ok", "url": "https://r.com",
                          "quote": None, "polarity": "recommended"})["quote"] is None


def test_ig_handles() -> None:
    hrefs = ["https://www.instagram.com/Eats.ATX/", "https://instagram.com/eats.atx?hl=en",
             "https://www.instagram.com/p/Cabc123/", "https://www.instagram.com/explore/tags/x/",
             "https://www.instagram.com/reel/xyz/", "https://www.instagram.com/512bites"]
    assert ig_handles(hrefs) == ["eats.atx", "512bites"]


def test_passes() -> None:
    v = {"handle": "x", "is_person": True, "is_food_reviewer": True,
         "city_match": True, "reason": ""}
    assert passes(v)
    assert not passes({**v, "city_match": False})


if __name__ == "__main__":
    test_cities()
    test_clean_finding()
    test_ig_handles()
    test_passes()
    print("discover checks passed")

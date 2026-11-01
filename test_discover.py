"""Checks for the pure parts of creator discovery (no API calls).

Run with: python test_discover.py
"""

import json

from ingest.discover import (CITIES, PAGE_SEP, city_name, clean_finding, ig_handles,
                             parse, passes, prefilter)


INTERNATIONAL = ["tokyo", "seoul", "bangkok", "taipei", "mexico-city", "paris",
                 "rome", "barcelona", "istanbul", "london"]


def test_cities() -> None:
    assert len(CITIES) == 87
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


US_STATES = """Alabama Alaska Arizona Arkansas California Colorado Connecticut Delaware
Florida Georgia Hawaii Idaho Illinois Indiana Iowa Kansas Kentucky Louisiana Maine
Maryland Massachusetts Michigan Minnesota Mississippi Missouri Montana Nebraska Nevada
New_Hampshire New_Jersey New_Mexico New_York North_Carolina North_Dakota Ohio Oklahoma
Oregon Pennsylvania Rhode_Island South_Carolina South_Dakota Tennessee Texas Utah
Vermont Virginia Washington West_Virginia Wisconsin Wyoming DC""".split()
US_STATES = [s.replace("_", " ") for s in US_STATES]


def test_every_state_has_a_metro() -> None:
    # the owner's ask (2026-10-31): at least one city in every state
    named = {v.split(", ")[-1] for v in CITIES.values()}
    # the first metros were written without their state; LA and San Diego
    # are hand-picked, so California has San Francisco's entry for them
    named |= {"Washington", "Florida", "Louisiana", "New York", "Massachusetts",
              "Illinois", "Minnesota", "Tennessee", "Pennsylvania"}
    missing = [s for s in US_STATES if s not in named]
    assert len(US_STATES) == 51 and not missing, missing


def test_international_search_languages() -> None:
    from ingest.discover import CITY_LANGUAGE, SUBREDDITS, page_prompt
    for slug in INTERNATIONAL:
        assert slug in CITIES and slug in SUBREDDITS, slug
    # every non-English metro names its language, and its searches ask for it
    assert CITY_LANGUAGE["tokyo"] == "Japanese" and CITY_LANGUAGE["mexico-city"] == "Spanish"
    assert "london" not in CITY_LANGUAGE and "austin" not in CITY_LANGUAGE
    for angle in ("press", "trust"):
        p = page_prompt("tokyo", angle)
        assert "Tokyo, Japan" in p and "Japanese" in p, p
        # US metros read exactly as before: no language clause
        assert "language" not in page_prompt("austin", angle)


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
    # what an SVG link's href came back as before read_pages took its baseVal
    assert ig_handles([{"baseVal": "https://www.instagram.com/x/", "animVal": "…"},
                       "https://www.instagram.com/jcfoodie/"]) == ["jcfoodie"]


def test_passes() -> None:
    v = {"handle": "x", "is_person": True, "is_food_reviewer": True,
         "city_match": True, "reason": ""}
    assert passes(v)
    assert not passes({**v, "city_match": False})


class _Resp:
    def __init__(self, text, stop):
        self.content = [type("B", (), {"type": "text", "text": text})()]
        self.stop_reason = stop
        self.model, self.usage = "claude-opus-5-5", None


class _Client:
    """Answers truncated whenever the notes hold more than `fits` pages --
    what a busy metro's press angle did to Phoenix, Chicago and Nashville."""
    def __init__(self, fits):
        self.fits, self.calls = fits, []
        self.messages = self
        self.beta = self      # discover.create calls client.beta.messages.create

    def create(self, **kw):
        assert kw.get("fallbacks") == "default" and kw["model"] == "claude-opus-5-5", kw
        notes = kw["messages"][0]["content"]
        pages = notes.split(PAGE_SEP)
        self.calls.append(len(pages))
        if len(pages) > self.fits:
            return _Resp('{"findings": [{"handle": "cut", "url": "https://x', "max_tokens")
        found = [{"handle": pg.split("\n")[0].split("/")[-1], "url": pg.split("\n")[0][5:],
                  "quote": None, "polarity": "recommended"} for pg in pages]
        found.append({"handle": "everywhere", "url": "https://same.example/", "quote": None,
                      "polarity": "recommended"})           # on every page: kept once
        return _Resp(json.dumps({"findings": found}), "end_turn")


def test_parse_splits_a_truncated_answer() -> None:
    notes = PAGE_SEP.join(f"URL: https://p.example/h{i}\nsome text" for i in range(8))
    c = _Client(fits=2)
    out = parse(notes, client=c)
    assert sorted(f["handle"] for f in out) == sorted([f"h{i}" for i in range(8)] + ["everywhere"])
    assert c.calls == [8, 4, 2, 2, 4, 2, 2], c.calls          # halved at page boundaries until it fits
    one = _Client(fits=0)                                      # a single page that cannot fit
    try:
        parse("URL: https://p.example/h0\ntext", client=one)
        assert False, "expected an error"
    except RuntimeError as e:
        assert "one page" in str(e)


def test_prefilter_keeps_the_rows_handle() -> None:
    # Opus 5.5 writes handles back as "@allie.eats"; cmd_discover saves each
    # verdict by its handle, so an "@" there saved nothing for SF (2026-10-14).
    class C:
        def __init__(self):
            self.beta = self.messages = self
        def create(self, **kw):
            return _Resp(json.dumps({"verdicts": [
                {"handle": "@Allie.Eats", "is_person": True, "is_food_reviewer": True,
                 "city_match": False, "reason": "LA based"}]}), "end_turn")
    rows = [{"handle": "allie.eats", "sources": "[]"}, {"handle": "skipped", "sources": "[]"}]
    out = prefilter(rows, "San Francisco, California", client=C())
    assert [v["handle"] for v in out] == ["allie.eats", "skipped"], out
    assert out[0]["reason"] == "LA based" and not out[0]["city_match"]
    assert out[1]["reason"] == "no verdict returned" and passes(out[1])


if __name__ == "__main__":
    test_prefilter_keeps_the_rows_handle()
    test_parse_splits_a_truncated_answer()
    test_cities()
    test_every_state_has_a_metro()
    test_clean_finding()
    test_ig_handles()
    test_passes()
    print("discover checks passed")

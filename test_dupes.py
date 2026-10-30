"""Checks for `ingest place-dupes`: which look-alike places are asked about,
and how Claude's answers land in the site's place_merges.tsv.
Run with: python test_dupes.py"""

import json
import sys
import tempfile
import types
from pathlib import Path

from ingest import dupes


def place(name, city="Buena Park", exact=True, lat=33.8583, lon=-117.9976, url=None):
    return {"name": name, "city": city, "exact": exact, "lat": lat, "lon": lon, "addr": "",
            "clips": [{"url": url or name, "h": "a", "ds": [{"n": "soup"}], "cu": "Korean", "v": "good"}]}


# A stand-in for the site's canon module: the real one lives in the site
# repo. Keys are the joined words; merge_dupes folds equal keys per city.
def _canon(n):
    return "".join(dupes.words(n))


def _merge(ps):
    seen, out = set(), []
    for p in ps:
        k = (p["city"].casefold(), _canon(p["name"]))
        if k not in seen:
            seen.add(k); out.append(p)
    return out, len(ps) - len(out)


CANON = types.SimpleNamespace(canon=_canon, city_key=lambda p: p["city"].casefold(), merge_dupes=_merge)


def test_rules():
    assert dupes.rule(place("Jumunjin"), place("Jumin Jin", exact=False)) == "fuzzy"
    assert dupes.rule(place("Seoul Stop"), place("Seoul Stop at The Source OC")) == "prefix"
    assert dupes.rule(place("Ayce Sushi & Kbbq"), place("Q KBBQ")) == "point", "one spot, overlapping names"
    assert dupes.rule(place("Cheesetella"), place("Bagelier")) is None, "one spot, nothing in common"
    far = place("Jumin Jin", lat=33.87)
    assert dupes.rule(place("Jumunjin"), far) is None, "two exact pins 1.3 km apart are two places"
    assert dupes.rule(place("Jumunjin"), dict(far, exact=False)) == "fuzzy", "an approximate pin's distance says nothing"
    assert dupes.rule(place("Tang"), place("Tang Dynasty")) == "prefix"
    assert dupes.rule(place("Jin"), place("Jin Cook", exact=False)) is None, "a prefix under four letters is too common to ask about"
    assert dupes.rule(place("Golden Roosters Bar", exact=False), place("Golden Rooster Bar")) == "fuzzy", \
        "a plural inside a name is canon's blind spot, so it is asked"


def test_candidates_skip_decided_and_other_cities():
    ps = [place("Jumunjin", url="1"), place("Jumin Jin", exact=False, url="2"),
          place("Jumin Jin", city="Fullerton", url="3"),
          place("Seoul Stop", url="4"), place("Seoul Stop at The Source OC", url="5")]
    got = dupes.candidates(ps, CANON, set())
    assert [(c["a"], c["b"], c["rule"]) for c in got] == [
        ("juminjin", "jumunjin", "fuzzy"), ("seoulstop", "seoulstopatsourceoc", "prefix")], got
    assert got[0]["pa"]["name"] == "Jumin Jin" and got[0]["pb"]["name"] == "Jumunjin", "pa is a's place"
    assert dupes.candidates(ps, CANON, {("buena park", "juminjin", "jumunjin")})[0]["a"] == "seoulstop"


def test_tsv_round_trip():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "place_merges.tsv"
        c = dupes.candidates([place("Jumunjin"), place("Jumin Jin", exact=False)], CANON, set())[0]
        dupes.append(path, [dupes.row(c, {"same": True, "why": "a typo,\tsame\naddress"})])
        dupes.append(path, [["buena park", "x", "a", "different", "peter", ""]])
        text = path.read_text()
        assert text.startswith("# ") and text.count("city\ta\tb\tverdict\tby\tnote") == 1, "one header"
        assert "buena park\tjuminjin\tjumunjin\tsame\tclaude\tJumin Jin / Jumunjin: a typo, same address\n" in text
        assert dupes.decided(path) == {("buena park", "juminjin", "jumunjin"), ("buena park", "a", "x")}


def test_judge_parses_and_drops_strays():
    answer = {"pairs": [{"i": 0, "same": True, "why": "typo"}, {"i": 7, "same": False, "why": "stray"}]}
    resp = types.SimpleNamespace(
        model="claude-sonnet-5-5", usage=None, stop_reason="end_turn",
        content=[types.SimpleNamespace(type="text", text=json.dumps(answer))])
    sent = {}
    def create(**kw):
        sent.update(kw); return resp
    client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(create=create)))
    pairs = dupes.candidates([place("Jumunjin"), place("Jumin Jin", exact=False)], CANON, set())
    assert dupes.judge(pairs, client=client) == [{"i": 0, "same": True, "why": "typo"}]
    msg = sent["messages"][0]["content"]
    assert "[0] city: buena park" in msg and "approximate" in msg and "dishes: soup" in msg, msg



def test_load_canon_imports_its_neighbours():
    # The site's canon.py imports a module beside it (musts): the load finds it
    # there, and leaves the path as it was.
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "src"
        src.mkdir()
        (src / "dupes_neighbour.py").write_text("def key(n):\n    return n.casefold()\n")
        (src / "canon.py").write_text("from dupes_neighbour import key\n\ndef canon(n):\n    return key(n)\n")
        before = list(sys.path)
        mod = dupes.load_canon(Path(d))
        assert mod.canon("Jumunjin") == "jumunjin"
        assert sys.path == before

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

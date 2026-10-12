"""The geocoder's city anchor reads the state or country the location text
names, and a full street address with a ZIP is trusted over the anchor.

The answers are ArcGIS's own, recorded once (test_fixtures/
arcgis_anchor_context.json); nothing here touches the network.
Run with: python test_geocode.py"""

import json
from pathlib import Path

from ingest import geocode

FIXTURE = json.loads((Path(__file__).parent / "test_fixtures" / "arcgis_anchor_context.json").read_text())
ANSWERS = {(a["SingleLine"], a["countryCode"]): a["candidates"] for a in FIXTURE["answers"]}


class Recorded:
    """geocode.arcgis, answered from the recording. A query it never saw has no candidates."""
    def __init__(self):
        self.asked = []

    def __call__(self, query, timeout=25, country=None):
        self.asked.append((query, country))
        return ANSWERS.get((query, country), [])


def with_recording(fn):
    def run():
        real = geocode.arcgis
        geocode.arcgis = Recorded()
        try:
            fn(geocode.arcgis)
        finally:
            geocode.arcgis = real
    run.__name__ = fn.__name__
    return run


def test_region_of() -> None:
    r = geocode.region_of
    assert r("2690 Union Ave, San Jose, CA") == ("CA", "USA")
    assert r("1661 Abbot Kinney Blvd, Venice, CA 90291") == ("CA", "USA")
    assert r("Kendall sq, Cambridge, ma") == ("MA", "USA")
    assert r("Seattle, Washington, 98101") == ("WA", "USA")
    assert r("Venice, Italy") == (None, "ITA") and r("Vancouver, BC") == ("BC", "CAN")
    assert r("Rome, Italy 00186") == (None, "ITA") and r("San Jose, CA, USA") == ("CA", "USA")
    assert r("8 rue de Lévis, 75017") == (None, None), "a French postcode is no US ZIP"
    # what it must not read as a state
    assert r("Koreatown, LA") == (None, None), "LA is Los Angeles"
    assert r("12860 W Washington Blvd") == (None, None) and r("Venice") == (None, None)
    assert r(None) == (None, None) and r("") == (None, None)


def test_has_postcode() -> None:
    p = geocode.has_postcode
    assert p("1661 Abbot Kinney Blvd, Venice, CA 90291") and p("101 Rogers St Cambridge, MA 02142")
    assert p("13215 SE Mill Plain Blvd C5, Vancouver, WA 98684")
    assert p("Public Market, 1689 Johnston St, Vancouver, BC V6H 3R9, Canada")
    assert p("Via Marsala, 2, 20121 Milano MI, Italy")
    assert not p("5815 Cottle Road, San Jose, CA"), "a street, but no ZIP"
    assert not p("Venice, CA 90291"), "a ZIP, but no street"
    assert not p("Venice, CA") and not p(None)


@with_recording
def test_the_anchor_asks_with_the_state(asked) -> None:
    for city, loc, state in (("San Jose", "5815 Cottle Road, San Jose, CA", "CA"),
                             ("Venice", "Venice, CA", "CA"),
                             ("Cambridge", "101 Rogers St Cambridge, MA 02142", "MA"),
                             ("Vancouver", "13215 SE Mill Plain Blvd C5, Vancouver, WA 98684", "WA")):
        bare = geocode.city_anchor(city, {}, None)
        told = geocode.city_anchor(city, {}, loc)
        # the bare name is somewhere else entirely: Costa Rica, Italy, England, British Columbia
        assert geocode.km(*bare, *told) > geocode.RADIUS_KM, (city, bare, told)
        assert -125 < told[1] < -66 and 24 < told[0] < 50, (city, told)
        assert (f"{city}, {state}", "USA") in asked.asked
    # one cache, one call per city and region
    cache, n = {}, len(asked.asked)
    geocode.city_anchor("Venice", cache, "Venice, CA")
    geocode.city_anchor("Venice", cache, "Abbot Kinney, Venice, CA")
    geocode.city_anchor("Venice", cache, None)
    assert len(asked.asked) == n + 2 and len(cache) == 2


@with_recording
def test_a_bare_city_takes_the_corpus_hint(asked) -> None:
    places = ([{"city": "San Jose", "loc": f"{n} Main St, San Jose, CA"} for n in range(19)]
              + [{"city": "Venice", "loc": "Venice, Italy"}] * 9 + [{"city": "Venice", "loc": "Venice, CA"}] * 5
              + [{"city": "Montrose", "loc": "Montrose, CO"}] * 4 + [{"city": "Nowhere", "loc": None}])
    hints = geocode.region_hints(places)
    assert hints == {"san jose": ("CA", "USA")}, "Venice is split, Montrose has too few"
    told = geocode.city_anchor("San Jose", {}, "Westfield Valley Fair", hints.get("san jose"))
    assert 37 < told[0] < 38, told
    geocode.city_anchor("San Jose", {}, "San José, Costa Rica", hints["san jose"])
    assert asked.asked[-1] == ("San Jose", "CRI"), "a text that names its country beats the hint"


@with_recording
def test_a_california_address_resolves_in_california(asked) -> None:
    # Each of these was refused against the bare-city anchor (Costa Rica,
    # Italy, England, British Columbia) and left unresolved or worse.
    for name, loc, city in (("Pho 85", "5815 Cottle Road, San Jose, CA", "San Jose"),
                            ("Levain", "1661 Abbot Kinney Blvd, Venice, CA 90291", "Venice"),
                            ("Nomu", "101 Rogers St Cambridge, MA 02142", "Cambridge"),
                            ("Pan Grill", "13215 SE Mill Plain Blvd C5, Vancouver, WA 98684", "Vancouver")):
        got = geocode.resolve(name, loc, city, sleep=0)
        assert got.get("lat") is not None, (name, got)
        assert 24 < got["lat"] < 50 and -125 < got["lon"] < -66, (name, got)
        bare = geocode.city_anchor(city, {}, None)
        assert geocode.km(*bare, got["lat"], got["lon"]) > geocode.RADIUS_KM, "the old anchor would have refused it"


@with_recording
def test_a_same_named_place_abroad_is_refused(asked) -> None:
    # "Awan Ice Cream, Venice" answers with ice cream shops in Venice, Italy.
    # Against the bare "Venice" anchor (Italy) the first was taken; the video
    # said Venice, CA, so now it is refused and the place stays unresolved.
    got = geocode.resolve("Awan Ice Cream", "Venice, CA", "Venice", sleep=0)
    assert got.get("lat") is None and got["flag"] == "LOW_SCORE", got
    # with no state in the text, nothing changes: the bare anchor, as before
    got = geocode.resolve("Awan Ice Cream", "Venice", "Venice", sleep=0)
    assert got.get("lat") is not None and 45 < got["lat"] < 46, got


@with_recording
def test_a_street_address_with_a_zip_beats_the_anchor(asked) -> None:
    # however wrong the anchor, the geocoder's match for a full address with
    # its ZIP is the one taken
    real = geocode.city_anchor
    geocode.city_anchor = lambda city, cache, location_text=None, hint=None: (9.93, -84.08)   # San José, Costa Rica
    try:
        got = geocode.resolve("Levain", "1661 Abbot Kinney Blvd, Venice, CA 90291", "Venice", sleep=0)
        assert got.get("lat") is not None and 33.9 < got["lat"] < 34.1, got
        # a street with no ZIP still has to agree with the anchor
        got = geocode.resolve("Pho 85", "5815 Cottle Road, San Jose, CA", "San Jose", sleep=0)
        assert got.get("lat") is None, got
    finally:
        geocode.city_anchor = real


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("geocode checks passed")

"""The geocoder's city anchor reads the state or country the location text
names, and a full street address with a ZIP is trusted over the anchor.
And the rescue of what it leaves unpinned: a reel's own Instagram location
tag, and its creator's home metro, taken only when nothing contradicts them.

The anchor answers are ArcGIS's own, recorded once (test_fixtures/
arcgis_anchor_context.json); the rescue's are written out below, shaped like
ArcGIS's. Nothing here touches the network.
Run with: python test_geocode.py"""

import contextlib
import io
import json
import os
import tempfile
from pathlib import Path

import sys

import fix_street_rows
from ingest import cli, db, geocode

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


def street(addr, at, score=90.0, kind="StreetName"):
    """One ArcGIS candidate for a street, not a building: a StreetName has no house number."""
    return {"score": score, "location": {"x": at[1], "y": at[0]},
            "attributes": {"Addr_type": kind, "Match_addr": addr, "Place_addr": addr,
                           "City": addr.split(",")[1].strip()}}


def test_a_street_named_like_the_place_is_no_pin() -> None:
    # Asked "Twice Matcha, Sacramento", ArcGIS answered with Match Ct, a street
    # in Sacramento, and the place was pinned on it as a street match. The
    # same for Kalbi Social Club on Social Ct and Komal on Komar Dr (asked in
    # Los Angeles; the restaurant is downtown, the street in Tarzana). A street
    # we did not ask about is the name read as a street, not the restaurant.
    answers = {"Twice Matcha, Sacramento": [street("Match Ct, Sacramento, California, 95829", (38.4536, -121.3024))],
               "Kalbi Social Club, Irvine": [street("Social Ct, Irvine, California, 92697", (33.6461, -117.8427))],
               "Komal, Los Angeles": [street("Komar Dr, Tarzana, California, 91356", (34.1622, -118.5516))],
               "Pho 85, 5815 Cottle Road, San Jose, CA": [street("Cottle Rd, San Jose, California, 95123", (37.2516, -121.8037))]}
    real_arcgis, real_anchor = geocode.arcgis, geocode.city_anchor
    geocode.arcgis = lambda query, timeout=25, country=None: answers.get(query, [])
    geocode.city_anchor = lambda city, cache, location_text=None, hint=None: None
    try:
        for name, city in (("Twice Matcha", "Sacramento"), ("Kalbi Social Club", "Irvine"), ("Komal", "Los Angeles")):
            got = geocode.resolve(name, None, city, sleep=0)
            assert got.get("lat") is None and got["flag"] == "LOW_SCORE", (name, got)
        # a street the post itself gave is still a street match: we asked for it
        got = geocode.resolve("Pho 85", "5815 Cottle Road, San Jose, CA", "San Jose", sleep=0)
        assert got.get("lat") is not None and got["precision"] == "street", got
    finally:
        geocode.arcgis, geocode.city_anchor = real_arcgis, real_anchor


def test_fix_street_rows_resets_only_the_name_read_as_a_street() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        at = "2026-10-29T00:00:00Z"
        for key, name, city, got in (
                ("twice matcha|sacramento", "Twice Matcha", "Sacramento",
                 {"street_address": "Match Ct, Sacramento, California, 95829", "query": "Twice Matcha, Sacramento"}),
                ("pho 85|san jose", "Pho 85", "San Jose",   # the post's own street, asked for
                 {"street_address": "Cottle Rd, San Jose, California, 95123",
                  "query": "Pho 85, 5815 Cottle Road, San Jose, CA"}),
                ("levain|venice", "Levain", "Venice",       # a building on the street
                 {"street_address": "1661 Abbot Kinney Blvd, Venice, California, 90291", "query": "Levain, Venice"})):
            db.save_place(conn, key, name, city, dict(got, lat=34.0, lon=-118.0, precision="street", source="arcgis"), at)
        db.save_place(conn, "bestia|los angeles", "Bestia", "Los Angeles",
                      {"street_address": "Bestia, Los Angeles", "query": "Bestia, Los Angeles", "lat": 34.03,
                       "lon": -118.23, "precision": "poi", "source": "arcgis"}, at)
        conn.row_factory = __import__("sqlite3").Row
        assert [r["place_key"] for r in fix_street_rows.bare_street_rows(conn)] == ["twice matcha|sacramento"]
        conn.close()
        backup, argv = os.path.join(tmp, "b.json"), sys.argv
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                sys.argv = ["fix_street_rows.py", path, "--apply", "--backup", backup]
                fix_street_rows.main()
                conn = db.connect()
                twice = conn.execute("SELECT lat, precision, query FROM places WHERE place_key = 'twice matcha|sacramento'").fetchone()
                assert tuple(twice) == (None, None, None), tuple(twice)
                sys.argv = ["fix_street_rows.py", path, "--restore", backup]
                fix_street_rows.main()
        finally:
            sys.argv = argv
        twice = conn.execute("SELECT lat, precision FROM places WHERE place_key = 'twice matcha|sacramento'").fetchone()
        assert tuple(twice) == (34.0, "street"), tuple(twice)


# ── rescue ────────────────────────────────────────────────────────────────

LA, NYC, PAS = (34.05, -118.25), (40.73, -73.99), (34.147, -118.144)


def poi(name, at, score=100.0, city="Los Angeles"):
    """One ArcGIS POI candidate."""
    return {"score": score, "location": {"x": at[1], "y": at[0]},
            "attributes": {"Addr_type": "POI", "Match_addr": f"{name}, {city}",
                           "Place_addr": f"1 Main St, {city}, California", "City": city}}


def tag(name, at, pk="1"):
    return {"pk": pk, "name": name, "lat": at[0], "lon": at[1]}


def near(at, dx_km=0.0, dy_km=0.0):
    return (at[0] + dy_km / 111.0, at[1] + dx_km / 92.0)


class Asked:
    """geocode.arcgis, answered from a dict. Records what it was asked, and around where."""
    def __init__(self, answers):
        self.answers, self.asked, self.near = answers, [], []

    def __call__(self, query, timeout=25, country=None, max_locations=3, near=None):
        self.asked.append(query)
        self.near.append(near)
        found = self.answers.get(query, [])
        if near:      # nearest that point first, as ArcGIS ranks them
            found = sorted(found, key=lambda c: geocode.km(near[0], near[1], c["location"]["y"], c["location"]["x"]))
        return found[:max_locations]                # its top N, as asked


def with_answers(answers):
    def wrap(fn):
        def run():
            real = geocode.arcgis
            geocode.arcgis = Asked(answers)
            try:
                fn(geocode.arcgis)
            finally:
                geocode.arcgis = real
        run.__name__ = fn.__name__
        return run
    return wrap


def corpus(extra_places=(), mentions=(), metros=None):
    """A corpus with two creators who have homes: @la_eater, six places in
    Los Angeles, and @ny_eater, six in New York. Plus whatever a test adds."""
    places, ms = [], []
    for who, at, city in (("la_eater", LA, "Los Angeles"), ("ny_eater", NYC, "New York")):
        for i in range(6):
            key = f"{who} spot {i}|{city.lower()}"
            places.append({"place_key": key, "name": f"{who} spot {i}", "city": city,
                           "lat": near(at, i)[0], "lon": near(at, i)[1], "flag": None,
                           "query": None, "source": "arcgis"})
            ms.append({"key": key, "name": f"{who} spot {i}", "city": city, "post": f"{who}{i}",
                       "handle": who, "type": "dedicated", "tag": None, "native": None})
    places += list(extra_places)
    ms += list(mentions)
    return geocode.corpus(places, ms, metros)


def unpinned(name, city=None, flag=None, query=None):
    return {"place_key": geocode.place_key(name, city), "name": name, "city": city,
            "lat": None, "lon": None, "query": query, "source": None,
            "flag": flag or ("LOW_SCORE" if city else "AMBIGUOUS")}


def reel(name, post, handle, city=None, at=None, tag_name=None, kind="dedicated", native=None, pk="1"):
    return {"key": geocode.place_key(name, city), "name": name, "city": city, "post": post,
            "handle": handle, "type": kind, "native": native,
            "tag": tag(tag_name or name, at, pk) if at else None}


def test_same_name() -> None:
    s = geocode.same_name
    assert not s("Crab N Spice", "Crab N Grab"), "they share 'crab', which names_agree takes"
    assert geocode.names_agree("Crab N Spice", "Crab N Grab")
    assert s("Pas Joli", "Pasjoli") and s("Major Domo", "Majordomo")
    assert s("Baekjeong Korean BBQ", "Baekjeong Lynnwood"), "the tag names its branch"
    assert s("Little Skewers", "Little Skewer") and s("Kabuki Japanese Restaurant", "Kabuki Restaurant Huntington Beach")
    assert not s("Sushi Yu", "Sushi Me") and not s("Natalie's Sugarcane", "Natalie's on Alki")
    # a name with no distinctive words agrees with anything under names_agree
    assert geocode.names_agree("Coffee &", "Buena Park, California") and not s("Coffee &", "Buena Park, California")
    # a tag in Japanese: only our name in its own script can match it
    assert geocode.names_agree("Toyoda-ya", "あんこう鍋・白子鍋 豊田屋")
    assert s("Toyoda-ya", "あんこう鍋・白子鍋 豊田屋", "豊田屋") and not s("Toyoda-ya", "あんこう鍋・白子鍋 豊田屋")
    assert not s("Kaki to Kai", "築地本願寺", "牡蠣と貝"), "a temple near the place is not the place"
    # a geocoder's search hit is held to the same words exactly
    assert s("Aki Boulangerie", "La Boulangerie") and not s("Aki Boulangerie", "La Boulangerie", exact=True)
    assert s("John Baker", "John Baker DDS") and not s("John Baker", "John Baker DDS", exact=True)
    assert s("It's Raw Poke", "It's Raw Poke Shop", exact=True) and s("Wasabi at City Walk", "Wasabi at CityWalk", exact=True)



def test_a_name_run_together_or_misspelled_agrees() -> None:
    # Real pairs from matching the index against Google Maps records: the
    # same restaurant, but no whole word in common, so names_agree flagged
    # NAME_DIFFERS and same_name refused the tag.
    agree, s = geocode.names_agree, geocode.same_name
    for ours, theirs in (("Bo.re.kas", "Borekas Sephardic Pastries"),
                         ("Ishanghai", "I Shanghai Delight"),
                         ("Taqueria El Pasorcito", "Taqueria El Pastorcito")):
        assert agree(ours, theirs) and agree(theirs, ours), (ours, theirs)
        assert s(ours, theirs) and s(theirs, ours), (ours, theirs)
    # one letter changed in a short name is two restaurants, and a name
    # inside another is not it...
    assert not agree("Vito's Tacos", "Tito's Tacos") and not s("Vito's Tacos", "Tito's Tacos")
    assert not agree("Massara", "Massawa") and agree("Egg Bread", "Eggbred")
    assert not agree("Donuttery", "The Nuttery") and not s("Donuttery", "The Nuttery")
    # ...words like Pizza and Market prove nothing, run together or not...
    assert not agree("Joe's Market Place", "Central Market") and not s("Joe's Market Place", "Central Market")
    assert not agree("Golden Pizza", "Pizza Hut Express") and not s("Pizza", "Pizza Hut Express")
    assert not agree("Melewa", "Mei Lai Wah"), "a garble stays NAME_DIFFERS, for review"
    # ...and a geocoder's hit is still held to the same words exactly
    assert not s("Ishanghai", "I Shanghai Delight", exact=True)
    assert not s("Taqueria El Pasorcito", "Taqueria El Pastorcito", exact=True)

def test_ig_tag() -> None:
    t = geocode.ig_tag('{"pk": 214063824, "lat": 34.1467, "lng": -118.1488, "name": "Pasadena, California"}')
    assert t == {"pk": "214063824", "name": "Pasadena, California", "lat": 34.1467, "lon": -118.1488}
    assert geocode.ig_tag({"pk": 1, "lat": None, "lng": None, "name": "ZOE Coffee and Tacos"}) is None
    assert geocode.ig_tag({"pk": 1, "name": "Supreme Dumplings"}) is None
    assert geocode.ig_tag({"pk": 1, "lat": 0, "lng": 0, "name": "x"}) is None
    assert geocode.ig_tag(None) is None and geocode.ig_tag("not json") is None


def test_tag_kind() -> None:
    towns = geocode.towns(["Los Angeles", "Venice", "Tokyo", "new york", "San Dimas"])
    k = lambda n: geocode.tag_kind(n, towns)
    assert k("Los Angeles, California") == "town" and k("Venice") == "town"
    assert k("Koreatown, Los Angeles") == "town" and k("Tokyo, Japan") == "town"
    assert k("New York") == "town", "a state's name that is also a city"
    assert k("Arizona") == "region" and k("Japan") == "region" and k("California, USA") == "region"
    assert k("Trader Joe's-San Dimas,CA") == "town", "costs a pin, never a wrong one"
    assert k("Crab N Grab") == "poi" and k("Venice Steakhouse") == "poi" and k("臺北大巨蛋") == "poi"


def test_shared_tags() -> None:
    city, hall, shop = tag("Venice", LA, "9"), tag("Grand Central Market", LA, "8"), tag("Masani Pizza", LA, "7")
    tagged = ([(city, [(f"place {i}", None)]) for i in range(8)] + [(city, [("Venice Steakhouse", None)])]
              + [(hall, [(n, None)]) for n in ("Eggslut", "Sarita's Pupuseria", "Wexler's Deli")]
              + [(shop, [("Masani Pizza", None)]), (shop, [("Masani Pizza Place", None)]), (shop, [])])
    assert geocode.shared_tags(tagged) == {"9", "8"}, "Masani's own page is on three reels of Masani"


def test_home() -> None:
    la = [(*near(LA, i), "Los Angeles") for i in range(6)]
    ny = [(*near(NYC, i), "New York") for i in range(4)]
    tokyo = [(35.68 + i / 100, 139.76, "Tokyo") for i in range(5)]
    h = geocode.home(la + ny)
    assert h["city"] == "Los Angeles" and geocode.km(h["lat"], h["lon"], *LA) < 10, "six of ten is home"
    assert geocode.home(la[:4] + ny + tokyo) is None, "four of thirteen is travelling"
    assert geocode.home(la[:4]) is None, "too few to tell"
    # discovered for a metro: a newcomer with two places is placed there; a
    # creator whose places are mostly elsewhere is not
    homes = geocode.homes({"a": la, "b": la[:2], "c": la[:1] + tokyo}, {"a": "los-angeles", "b": "los-angeles", "c": "los-angeles"})
    assert homes["b"]["city"] == "Los Angeles" and "c" not in homes


def test_a_tag_by_another_name_is_refused() -> None:
    c = corpus()
    place = unpinned("Crab N Spice", "Los Angeles")
    got = c.rescue(place, [reel("Crab N Spice", "p1", "la_eater", "Los Angeles", near(LA, 2), "Crab N Grab")])
    assert got is None
    got = c.rescue(place, [reel("Crab N Spice", "p1", "la_eater", "Los Angeles", near(LA, 2), "Crab N Spice LA")])
    assert got["source"] == "instagram" and got["precision"] == "poi" and got["flag"] is None
    assert abs(got["lat"] - near(LA, 2)[0]) < 1e-9 and got["city"] == "Los Angeles"


def test_a_city_tag_is_no_pin() -> None:
    # a city is a town once any reel has named it
    c = corpus(mentions=[reel("Gjusta", "v1", "la_eater", "Venice")])
    for name, tag_name in (("Venice Steakhouse", "Venice"), ("Boston Market", "Boston, Massachusetts")):
        got = c.rescue(unpinned(name, "Los Angeles"), [reel(name, "p1", "la_eater", "Los Angeles", LA, tag_name)])
        assert got is None, (name, got)


def test_a_tag_in_another_city_is_refused() -> None:
    c = corpus()
    # tagged in New York, but the video said Los Angeles: one of them is wrong
    reels = [reel("Joe's Pizza", "p1", "la_eater", "Los Angeles", near(NYC, 1))]
    assert c.rescue(unpinned("Joe's Pizza", "Los Angeles"), reels) is None
    assert c.rescue(unpinned("Joe's Pizza", "New York"), [dict(reels[0], city="New York")])["lat"]


def test_a_branch_the_corpus_knows_keeps_an_untagged_reel_out() -> None:
    other = {"place_key": "jinya|pasadena", "name": "Jinya", "city": "Pasadena", "lat": PAS[0],
             "lon": PAS[1], "flag": None, "query": None, "source": "arcgis"}
    c = corpus([other])
    tagged = reel("Jinya", "p1", "la_eater", "Los Angeles", near(LA, 3), "JINYA. West Hollywood")
    untagged = reel("Jinya", "p2", "la_eater", "Los Angeles")
    assert c.rescue(unpinned("Jinya", "Los Angeles"), [tagged, untagged]) is None, "p2 may be Pasadena's"
    assert c.rescue(unpinned("Jinya", "Los Angeles"), [tagged])["lat"], "every reel of it tagged this one"
    two = dict(untagged, tag=tag("Jinya", near(LA, 20)))
    assert c.rescue(unpinned("Jinya", "Los Angeles"), [tagged, dict(two, type="dedicated")]) is None, "two spots"


@with_answers({})
def test_a_place_with_a_city_never_asks(asked) -> None:
    c = corpus()
    for flag in geocode.RESCUE_FLAGS:
        c.rescue(unpinned("Bestia", "Los Angeles", flag), [reel("Bestia", "p1", "la_eater", "Los Angeles")], sleep=0)
    assert asked.asked == []


@with_answers({
    "Bestia": [poi("Bestia", near(LA, 1))],
    "Din Tai Fung": [poi("Din Tai Fung", near(LA, -15)), poi("Din Tai Fung", near(LA, 20), 98.4, "Arcadia"),
                                  poi("Din Tai Fung", near(LA, 0, 10), 98.4, "Glendale")],
    "Howlin' Ray's": [poi("Howlin' Ray's", near(LA, 0.2)), poi("Howlin' Ray's", PAS, 98.4, "Pasadena")],
    "Starbucks": [poi("Starbucks", near(LA, i)) for i in range(10)],
    "Gjelina": [poi("Gjusta", near(LA, -20))],
    "Aki Boulangerie": [poi("La Boulangerie", near(LA, 3))],
    "He Cha Lou": [poi("Hechalou", near(LA, 2)), poi("Hechalou Xindian", near(LA, 0, 10))],
    "Melina": [poi("Melina", near(LA, 0, 55), city="Tepeji")],
})
def test_no_city_asks_in_the_creators_metro(asked) -> None:
    c = corpus()
    got = c.rescue(unpinned("Bestia"), [reel("Bestia", "p1", "la_eater")], sleep=0)
    assert got["source"] == "arcgis" and got["query"].startswith("Bestia @ 34.") and got["flag"] is None
    assert geocode.km(got["lat"], got["lon"], *near(LA, 1)) < 0.1
    assert asked.asked == ["Bestia"] and geocode.km(*asked.near[0], *LA) < 10, "the name, around the home"
    # a chain with branches in the metro stays AMBIGUOUS, now with the query that showed it
    for name in ("Din Tai Fung", "Howlin' Ray's", "Starbucks"):
        got = c.rescue(unpinned(name), [reel(name, "p1", "la_eater")], sleep=0)
        assert got["flag"] == "AMBIGUOUS" and got.get("lat") is None and got["query"].startswith(f"{name} @ "), got
    got = c.rescue(unpinned("Gjelina"), [reel("Gjelina", "p1", "la_eater")], sleep=0)
    assert got["flag"] == "AMBIGUOUS" and got.get("lat") is None, "Gjusta is not Gjelina"
    got = c.rescue(unpinned("Aki Boulangerie"), [reel("Aki Boulangerie", "p1", "la_eater")], sleep=0)
    assert got["flag"] == "AMBIGUOUS" and got.get("lat") is None, "nor La Boulangerie Aki Boulangerie"
    got = c.rescue(unpinned("He Cha Lou"), [reel("He Cha Lou", "p1", "la_eater")], sleep=0)
    assert got["flag"] == "AMBIGUOUS" and got.get("lat") is None, "Hechalou Xindian is a second branch"
    assert geocode._branch_of("He Cha Lou", "Hechalou Xindian") and not geocode.same_name("Sushi Gen", "Sushi Genesis")
    # one, by our name, but 55 km out: a home is a point, and the evidence thins
    got = c.rescue(unpinned("Melina"), [reel("Melina", "p1", "la_eater")], sleep=0)
    assert got["flag"] == "AMBIGUOUS" and got.get("lat") is None, got
    # a chain's reel is not asked about at all: the geocoder lists its branches under other labels
    n = len(asked.asked)
    assert c.rescue(unpinned("Bestia"), [dict(reel("Bestia", "p1", "la_eater"), content="fast_food")], sleep=0) is None
    assert len(asked.asked) == n
    # asked once: a place whose query is set is not asked again
    n = len(asked.asked)
    assert c.rescue(unpinned("Din Tai Fung", query="Din Tai Fung @ 34.0500,-118.2228"), [reel("Din Tai Fung", "p1", "la_eater")], sleep=0) is None
    assert len(asked.asked) == n
    # a creator's home places a reel dedicated to the place, not a round-up:
    # "20 must-eat restaurants in Philly" is no reason to look in New York
    assert c.rescue(unpinned("Bestia"), [reel("Bestia", "p9", "la_eater", kind="roundup")], sleep=0) is None
    assert len(asked.asked) == n


@with_answers({"Bestia": [poi("Bestia", near(LA, 1))]})
def test_no_city_and_no_one_metro_is_not_asked(asked) -> None:
    c = corpus()
    for reels in ([reel("Bestia", "p1", "stranger")],                                  # no home, no tag
                  [reel("Bestia", "p1", "la_eater"), reel("Bestia", "p2", "ny_eater")],  # two metros
                  [reel("Bestia", "p1", "la_eater"), reel("Bestia", "p2", "stranger")]):  # one we can't place
        assert c.rescue(unpinned("Bestia"), reels, sleep=0) is None
    assert asked.asked == []
    # a reel's tag places it, whoever posted it: a town's tag says which metro
    got = c.rescue(unpinned("Bestia"), [reel("Bestia", "p1", "stranger", at=LA, tag_name="Los Angeles, California", pk="9")], sleep=0)
    assert got["source"] == "arcgis" and asked.asked == ["Bestia"] and asked.near == [LA]


@with_answers({
    "Crab N Spice": [],
    "Pho 87": [poi("Pho 87", near(LA, 8))],
    "Kei Coffee House": [poi("Kei Coffee House", near(LA, 5, 0.2))],
    "Tsujita": [poi("Tsujita", near(LA, 5)), poi("Tsujita", near(LA, 9))],
})
def test_no_city_with_its_own_tag(asked) -> None:
    c = corpus()
    at = near(LA, 5)
    # the geocoder knows none: the tag is the only branch anyone knows of
    got = c.rescue(unpinned("Crab N Spice"), [reel("Crab N Spice", "p1", "ny_eater", at=at)], sleep=0)
    assert got["source"] == "instagram" and got["city"] is None and (got["lat"], got["lon"]) == at
    # it knows one, and it is the tagged one: its record, which has an address
    got = c.rescue(unpinned("Kei Coffee House"), [reel("Kei Coffee House", "p1", "la_eater", at=at)], sleep=0)
    assert got["source"] == "arcgis" and got["street_address"]
    # it knows one, somewhere else, or two: branches
    for name in ("Pho 87", "Tsujita"):
        got = c.rescue(unpinned(name), [reel(name, "p1", "la_eater", at=at)], sleep=0)
        assert got["flag"] == "AMBIGUOUS" and got.get("lat") is None, (name, got)
    # an untagged reel by a New Yorker could be another branch entirely
    n = len(asked.asked)
    assert c.rescue(unpinned("Crab N Spice"), [reel("Crab N Spice", "p1", "la_eater", at=at),
                                               reel("Crab N Spice", "p2", "ny_eater")], sleep=0) is None
    assert len(asked.asked) == n


def test_a_pin_without_a_city_must_fit_every_reel() -> None:
    # Its key has no city, so a later reel by the same name joins it from
    # anywhere. ingest geocode asks this of every such pin on every run.
    c = corpus()
    pin = {"lat": near(LA, 1)[0], "lon": near(LA, 1)[1]}
    assert c.holds("Bestia", pin, [reel("Bestia", "p1", "la_eater")])
    assert c.holds("Bestia", pin, [reel("Bestia", "p1", "la_eater"), reel("Bestia", "p2", "ny_eater", at=near(LA, 1))]), \
        "a New Yorker who tagged it in Los Angeles"
    assert not c.holds("Bestia", pin, [reel("Bestia", "p1", "la_eater"), reel("Bestia", "p2", "ny_eater")])
    assert not c.holds("Bestia", pin, [reel("Bestia", "p1", "la_eater"), reel("Bestia", "p2", "stranger")])
    # or a place by its name resolved since, somewhere else
    portland = {"place_key": "bestia|portland", "name": "Bestia", "city": "Portland", "lat": 45.52,
                "lon": -122.68, "flag": None, "query": None, "source": "arcgis"}
    assert not corpus([portland]).holds("Bestia", pin, [reel("Bestia", "p1", "la_eater")])


@with_answers({"Celeste": [poi("Celeste", near(NYC, 30), city="Little Neck")]})
def test_a_reel_is_where_it_says_it_is(asked) -> None:
    # A New Yorker in San Francisco: "...you can also find them Sunday mornings at Celeste."
    sf = (37.80, -122.41)
    bodega = {"place_key": "bodega|san francisco", "name": "Bodega", "city": "San Francisco",
              "lat": sf[0], "lon": sf[1], "flag": None, "query": None, "source": "arcgis"}
    said = reel("Bodega", "sf1", "ny_eater", "San Francisco")
    celeste = reel("Celeste", "sf1", "ny_eater", kind="roundup")
    got = corpus([bodega], [said, celeste]).rescue(unpinned("Celeste"), [celeste], sleep=0)
    assert asked.near == [sf] and got.get("lat") is None, (asked.near, got)
    # with the reel's city not pinned yet, or two cities named, it can't be placed at all
    for extra, mentions in (([], [said, celeste]),
                            ([bodega], [said, reel("Tartine", "sf1", "ny_eater", "Oakland"), celeste])):
        assert corpus(extra, mentions).rescue(unpinned("Celeste"), [celeste], sleep=0) is None
    assert asked.near == [sf]


@with_answers({"Bestia": [poi("Bestia", near(LA, 1))]})
def test_a_name_pinned_elsewhere_is_not_asked(asked) -> None:
    # the key is the name alone: a Bestia the corpus knows in Portland is one its reels could be
    portland = {"place_key": "bestia|portland", "name": "Bestia", "city": "Portland", "lat": 45.52,
                "lon": -122.68, "flag": None, "query": None, "source": "arcgis"}
    assert corpus([portland]).rescue(unpinned("Bestia"), [reel("Bestia", "p1", "la_eater")], sleep=0) is None
    assert asked.asked == []
    # one in Los Angeles itself is this one
    here = dict(portland, place_key="bestia|los angeles", city="Los Angeles", lat=near(LA, 1)[0], lon=near(LA, 1)[1])
    got = corpus([here]).rescue(unpinned("Bestia"), [reel("Bestia", "p1", "la_eater")], sleep=0)
    assert got["source"] == "arcgis" and got["lat"], got


def add_reel(conn, sc, handle, name, city=None, at=None, tag_name=None, kind="dedicated",
             content="restaurant_review", pk="1"):
    """A post, its extraction and one mention, as `ingest run` stores them."""
    loc = {"pk": pk, "name": tag_name or name, "lat": at[0], "lng": at[1]} if at else None
    pid = db.upsert_post(conn, url=f"https://www.instagram.com/reel/{sc}/", shortcode=sc,
                         reviewer_handle=handle, status="ok",
                         raw_metadata=json.dumps({"channel": handle, "ig": {"location": loc}}))
    eid = conn.execute("INSERT INTO extractions (post_id, content_type) VALUES (?, ?)",
                       (pid, content)).lastrowid
    conn.execute("INSERT INTO mentions (extraction_id, restaurant_name, city, mention_type) "
                 "VALUES (?, ?, ?, ?)", (eid, name, city, kind))
    conn.commit()


@with_answers({"Bestia": [poi("Bestia", near(LA, 1))]})
def test_ingest_geocode_rescues_and_takes_back(asked) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        at = "2026-10-20T00:00:00Z"
        for who, mid, city in (("la_eater", LA, "Los Angeles"), ("ny_eater", NYC, "New York")):
            for i in range(6):
                add_reel(conn, f"{who}{i}", who, f"{who} spot {i}", city)
                db.save_place(conn, geocode.place_key(f"{who} spot {i}", city), f"{who} spot {i}", city,
                              {"lat": near(mid, i)[0], "lon": near(mid, i)[1], "precision": "poi",
                               "source": "arcgis"}, at)
        add_reel(conn, "a1", "la_eater", "Crab N Spice", "Los Angeles", near(LA, 2), "Crab N Spice LA")
        db.save_place(conn, "crab n spice|los angeles", "Crab N Spice", "Los Angeles",
                      {"flag": "LOW_SCORE", "precision": "none", "query": "Crab N Spice, Los Angeles"}, at)
        add_reel(conn, "b1", "la_eater", "Bestia")
        db.save_place(conn, "bestia|", "Bestia", None, {"flag": "AMBIGUOUS", "precision": "none"}, at)
        # pinned by an earlier pass from an Angeleno's reel; a New Yorker's has joined it since
        add_reel(conn, "g1", "la_eater", "Gjelina")
        add_reel(conn, "g2", "ny_eater", "Gjelina")
        db.save_place(conn, "gjelina|", "Gjelina", None, {"lat": near(LA, -20)[0], "lon": near(LA, -20)[1],
                      "precision": "poi", "source": "arcgis", "query": "Gjelina, Los Angeles"}, at)
        # resolve()'s own pin under a key with no Latin city, which no rescue
        # made -- though its reels, re-extracted since, name no city now
        add_reel(conn, "f1", "ny_eater", "FamilyMart")
        add_reel(conn, "f2", "la_eater", "FamilyMart")
        db.save_place(conn, "familymart|", "FamilyMart", "台北", {"lat": 25.08, "lon": 121.55,
                      "precision": "poi", "source": "arcgis", "query": "FamilyMart, 台北"}, at)

        with contextlib.redirect_stdout(io.StringIO()):
            cli.rescue_unpinned(conn, sleep=0, metro_limit=None)
        row = lambda k: dict(conn.execute("SELECT * FROM places WHERE place_key = ?", (k,)).fetchone())
        crab, bestia, gjelina, fm = (row(k) for k in ("crab n spice|los angeles", "bestia|", "gjelina|", "familymart|"))
        assert crab["source"] == "instagram" and crab["flag"] is None and crab["lat"] is not None, crab
        assert bestia["source"] == "arcgis" and bestia["query"].startswith("Bestia @ ") and bestia["lat"], bestia
        assert bestia["city"] is None, "a pin with no city is the rescue's own, and is re-checked"
        assert gjelina["flag"] == "AMBIGUOUS" and gjelina["lat"] is None, gjelina
        assert gjelina["query"] == "Gjelina, Los Angeles", "kept, so it is not asked again"
        assert fm["lat"] == 25.08, "not a rescue pin, not the rescue's to take back"
        assert asked.asked == ["Bestia"]
        # a second run asks nothing and changes nothing
        with contextlib.redirect_stdout(io.StringIO()):
            cli.rescue_unpinned(conn, sleep=0, metro_limit=None)
        assert asked.asked == ["Bestia"] and row("bestia|") == bestia



def test_a_moved_pin_drops_the_contacts_found_at_the_old_one() -> None:
    # Contacts are looked up once (places_for_contacts wants contacts_at
    # empty), by the pin. A place re-geocoded somewhere else kept the phone
    # and website OSM had for whatever stood at its old, wrong spot.
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
        conn = db.connect()
        at = "2026-10-29T00:00:00Z"
        found = {"tel": "+15551234567", "web": "https://example.com/", "matched": "Somewhere Else"}

        def pinned(key, lat, lon):
            db.save_place(conn, key, key, "Los Angeles", {"lat": lat, "lon": lon, "precision": "poi",
                          "source": "arcgis", "street_address": "1 Main St, Los Angeles"}, at)
            db.save_contacts(conn, key, found, at)

        def contacts(key):
            return tuple(conn.execute("SELECT tel, web, contact_name, contacts_at FROM places WHERE place_key = ?",
                                      (key,)).fetchone())

        kept = ("+15551234567", "https://example.com/", "Somewhere Else", at)
        none = (None, None, None, None)
        pinned("moved", 34.0500, -118.2500)
        db.save_place(conn, "moved", "moved", "Los Angeles", {"lat": 34.0700, "lon": -118.2500, "precision": "poi",
                      "source": "arcgis", "street_address": "9 Far St, Los Angeles"}, at)   # 2.2 km north
        assert contacts("moved") == none, contacts("moved")
        pinned("same spot", 34.0500, -118.2500)
        db.save_place(conn, "same spot", "same spot", "Los Angeles", {"lat": 34.0505, "lon": -118.2502,
                      "precision": "rooftop", "source": "arcgis", "street_address": "1 Main St, Los Angeles"}, at)
        assert contacts("same spot") == kept, "a pin that stays within MOVED_KM keeps its contacts"
        pinned("unpinned", 34.0500, -118.2500)
        db.save_place(conn, "unpinned", "unpinned", "Los Angeles", {"flag": "AMBIGUOUS", "precision": "none"}, at)
        assert contacts("unpinned") == none, contacts("unpinned")
        conn.close()

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("geocode checks passed")

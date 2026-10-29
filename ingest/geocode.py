"""Stage 4: turn an extracted restaurant name into real coordinates.

The extractor gives a name, a `location_text` that is sometimes a street
address and often a neighbourhood or nothing, and a city. A map needs a
lat/lon. This closes that gap.

The governing rule is REJECT, DO NOT SETTLE. A pin in the middle of "Los
Angeles" looks like data and is not; a confidently-wrong pin sends someone to
the wrong restaurant, which is worse than an honest gap. So a candidate is
only taken when it is a real point on a real business, and everything else is
recorded as a flag explaining why we declined.

Name correction falls out of this for free: when the geocoder matches our
garbled transcription to a real record, we keep the record's spelling as
`display_name` -- that is what turns "mooscraft barbecue" into Moo's Craft
Barbecue. It is a side effect of matching, not a dictionary lookup.

Provider is ArcGIS's World Geocoder (no API key on the free anonymous
endpoint). It rate limits hard under parallel load, so this is strictly
sequential. Every place is committed the moment it resolves, so a killed run
loses at most the one in flight.
"""

import difflib
import json
import math
import re
import time
import unicodedata
import urllib.parse
import urllib.request

ARCGIS = ("https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer"
          "/findAddressCandidates")
UA = {"User-Agent": "reel-ingest/1.0 (personal research; github.com/choter88/tbd-social-food)"}

# Below this, ArcGIS is guessing. In practice the distribution is sharply
# bimodal -- it either nails a place (95+) or produces junk -- so this is a
# floor against the tail, not a fine-grained discriminator.
MIN_SCORE = 80.0

# A resolved point must land within this far of its own city, or it is not
# that city's restaurant. Generous on purpose -- city centroids are coarse and
# "Los Angeles" legitimately sprawls -- but it still catches the failure this
# exists for: a chain name matching a real branch on the wrong coast.
RADIUS_KM = 60.0

# ArcGIS Addr_type -> our precision. These are points on a thing you can walk
# into (or at least a specific building).
PRECISE_TYPES = {
    "POI": "poi",
    "PointAddress": "rooftop",
    "StreetAddress": "street",
    "StreetInt": "street",
    "StreetName": "street",
}
# A street with no building on it. Taken only when the query carried the
# post's own street address: asked "Twice Matcha, Sacramento", ArcGIS answers
# Match Ct, which is the name read as a street, not the restaurant.
BARE_STREET_TYPES = {"StreetName", "StreetInt"}
# ...and these are a centroid wearing a costume. A hit here is NOT a
# resolution, however high it scores.
CENTROID_TYPES = {
    "Locality", "City", "Neighborhood", "Subregion", "Region", "Country",
    "Postal", "PostalExt", "PostalLoc", "Zone", "Territory", "Block",
}

# Words too common in restaurant names to prove two names are the same place.
STOP = {"the", "a", "an", "and", "of", "cafe", "coffee", "kitchen", "restaurant",
        "bar", "grill", "house", "bakery", "deli", "shop", "co", "company",
        "llc", "inc", "food", "foods", "eatery", "tacos", "taco", "pizza",
        "pizzeria", "sushi", "bbq", "barbecue", "market", "club", "room",
        "place", "juice", "tea", "donuts", "donut"}


def normalize(s: str) -> str:
    """Casefold, strip accents, collapse punctuation and whitespace.

    Also the merge key: this is what makes "Nobu", "nobu" and "Nobu " one
    place rather than three.
    """
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", s.lower())).strip()


def place_key(name: str, city: str | None) -> str:
    return f"{normalize(name)}|{normalize(city or '')}"


def tokens(s: str) -> set[str]:
    return {t for t in normalize(s).split() if len(t) > 2 and t not in STOP}


# Two names spelled differently are one when, run together without their
# STOP words, one starts the other or they nearly match: at least JOINED_MIN
# letters each, and this similar by difflib's ratio. Below JOINED_LONG letters
# one letter more or less still agrees ("Eggbred", "Pachamama") but one letter
# changed does not ("Massara" is not "Massawa"), so the bar is higher there.
JOINED_MIN, JOINED_LONG = 6, 10
JOINED_RATIO, JOINED_RATIO_SHORT = 0.85, 0.9


def _joined(s: str) -> str:
    """A name's words run together in order, STOP words left out: "Bo.re.kas"
    and "Borekas" are both "borekas", "I Shanghai" is "ishanghai"."""
    return "".join(w for w in normalize(s).split() if w not in STOP)


def spelled_alike(ours: str, theirs: str) -> bool:
    """One name run together at the start of the other ("Ishanghai", "I
    Shanghai Delight"), or two spellings of it ("Taqueria El Pasorcito",
    "Taqueria El Pastorcito"). Inside the other is not enough: "The Nuttery"
    is not "Donuttery". Under JOINED_MIN letters it never agrees: "Vito's"
    and "Tito's" are two restaurants."""
    short, long_ = sorted((_joined(ours), _joined(theirs)), key=len)
    if len(short) < JOINED_MIN:
        return False
    need = JOINED_RATIO if len(short) >= JOINED_LONG else JOINED_RATIO_SHORT
    return long_.startswith(short) or difflib.SequenceMatcher(None, short, long_).ratio() >= need


def names_agree(ours: str, theirs: str) -> bool:
    """Do two names share a distinctive word, or are they spelled alike?
    Empty either side = can't tell."""
    a, b = tokens(ours), tokens(theirs)
    if not a or not b:
        return True          # nothing to contradict; let the score decide
    return bool(a & b) or spelled_alike(ours, theirs)


def km(a_lat, a_lon, b_lat, b_lon) -> float:
    """Flat-earth distance. Fine at city scale and avoids a dependency."""
    dy = (a_lat - b_lat) * 111.0
    dx = (a_lon - b_lon) * 111.0 * math.cos(math.radians(a_lat))
    return math.hypot(dx, dy)


US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI",
    "wyoming": "WY", "district of columbia": "DC", "dc": "DC", "d c": "DC",
}
STATE_ABBR = set(US_STATES.values()) - {"LA"}   # "Koreatown, LA" is Los Angeles, never Louisiana
# Countries a location text names at its end, as ArcGIS countryCode values
# (ISO 3166-1 alpha-3). Only the ones the corpus visits; anything else keeps
# the bare-city anchor it always had.
COUNTRIES = {
    "usa": "USA", "us": "USA", "united states": "USA", "united states of america": "USA",
    "canada": "CAN", "mexico": "MEX", "uk": "GBR", "united kingdom": "GBR", "england": "GBR",
    "scotland": "GBR", "wales": "GBR", "ireland": "IRL", "france": "FRA", "italy": "ITA",
    "italia": "ITA", "spain": "ESP", "espana": "ESP", "portugal": "PRT", "germany": "DEU",
    "netherlands": "NLD", "belgium": "BEL", "switzerland": "CHE", "austria": "AUT",
    "denmark": "DNK", "sweden": "SWE", "norway": "NOR", "greece": "GRC", "turkey": "TUR",
    "japan": "JPN", "south korea": "KOR", "korea": "KOR", "taiwan": "TWN", "china": "CHN",
    "hong kong": "HKG", "singapore": "SGP", "thailand": "THA", "vietnam": "VNM",
    "philippines": "PHL", "indonesia": "IDN", "malaysia": "MYS", "india": "IND",
    "australia": "AUS", "new zealand": "NZL", "costa rica": "CRI", "colombia": "COL",
    "peru": "PER", "argentina": "ARG", "brazil": "BRA", "chile": "CHL", "bahamas": "BHS",
    "the bahamas": "BHS", "egypt": "EGY", "morocco": "MAR", "israel": "ISR", "uae": "ARE",
}
CANADA = {"bc": "BC", "b c": "BC", "british columbia": "BC", "ontario": "ON", "quebec": "QC", "alberta": "AB"}
US_ZIP = re.compile(r"\b(?:[A-Z]{2}\s+)?\d{5}(?:-\d{4})?\s*(?:,?\s*(?:USA|United States|US))?\s*$", re.I)
POSTCODE = re.compile(
    r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b"           # UK: SE1 9AL
    r"|\b[A-Z]\d[A-Z]\s?\d[A-Z]\d\b")                # Canada: V6H 3R9
EU_POSTCODE = re.compile(
    r",\s*\d{4,5}\s+[^\W\d_]"                        # most of Europe, a later part, before the city: , 20121 Milano
    r"|,\s*\d{5}\s*(?:,|$)")                         # or a part of its own: Calle del Scaleter, 30125, Venezia


def region_of(location_text: str | None) -> tuple[str | None, str | None]:
    """(US state, ArcGIS countryCode) a location text states at its end, else (None, None).

    "2690 Union Ave, San Jose, CA" -> ("CA", "USA"); "Venice, Italy" ->
    (None, "ITA"); "Vancouver, BC" -> ("BC", "CAN"). Read from the end only:
    the middle of an address is full of words that look like states
    ("Washington Blvd") and are not.
    """
    parts = [p.strip() for p in (location_text or "").split(",") if p.strip()]
    # a trailing ZIP or "USA" is read past ("Seattle, Washington, 98101"); a
    # bare five-digit number names no country ("8 rue de Lévis, 75017")
    while parts and re.fullmatch(r"(?:\d{5}(?:-\d{4})?|usa|u\.s\.a\.|united states|us)", parts[-1], re.I):
        parts = parts[:-1]
    if not parts:
        return None, None
    last = parts[-1]
    m = re.fullmatch(r"([A-Za-z]{2})\s+\d{5}(?:-\d{4})?", last)
    if m and m.group(1).upper() in STATE_ABBR:
        return m.group(1).upper(), "USA"
    low = normalize(re.sub(r"[\s\d-]+$", "", last))     # "Italy 00186"
    if low in US_STATES:
        return US_STATES[low], "USA"
    if last.upper() in STATE_ABBR and len(last) == 2:
        return last.upper(), "USA"
    if low in CANADA:
        return CANADA[low], "CAN"
    if low in COUNTRIES:
        st = region_of(", ".join(parts[:-1]))[0] if COUNTRIES[low] == "USA" else None
        return st, COUNTRIES[low]
    return None, None


def has_postcode(location_text: str | None) -> bool:
    """A street address carrying a ZIP or postcode: precise enough that the
    geocoder's own match beats any city anchor."""
    t = location_text or ""
    m = US_ZIP.search(t) or POSTCODE.search(t) or EU_POSTCODE.search(t)
    return bool(m) and has_street_number(t[:m.start()] + ", " + t[m.end():])   # a number besides the postcode


HINT_MIN, HINT_SHARE = 5, 0.8


def region_hints(places) -> dict:
    """{normalized city: (state, countryCode)} where the corpus agrees what a
    city name means: of the places named after it whose location text states
    a region, HINT_MIN or more, and HINT_SHARE of them the same one. "San
    Jose" is California in every one of its 19 stated texts, so a bare "San
    Jose" is anchored there too; "Venice" (Italy 9, California 5) gets no
    hint and keeps the bare anchor. places: dicts with "city" and "loc", as
    db.places_to_geocode returns them."""
    seen: dict[str, dict] = {}
    for p in places:
        r = region_of(p.get("loc"))
        if p.get("city") and r != (None, None):
            c = seen.setdefault(normalize(p["city"]), {})
            c[r] = c.get(r, 0) + 1
    out = {}
    for city, c in seen.items():
        r, n = max(c.items(), key=lambda kv: kv[1])
        if sum(c.values()) >= HINT_MIN and n >= HINT_SHARE * sum(c.values()):
            out[city] = r
    return out


def city_anchor(city: str, cache: dict, location_text: str | None = None,
                hint: tuple[str | None, str | None] | None = None) -> tuple[float, float] | None:
    """Rough coordinates for a city, used only as a sanity anchor.

    A centroid is never good enough to publish as a pin, but it is exactly
    good enough to notice that a "Starbucks, Pasadena" match came back in
    Connecticut. Cached: a run has far fewer distinct cities than places.

    Asked with the state or country the location text names: a bare "San
    Jose" is San Jose, Costa Rica, a bare "Venice" is Venice, Italy, and
    "Cambridge" and "Vancouver" are in England and British Columbia, so
    every California, Massachusetts and Washington match was refused for
    being 60 km from the wrong anchor (and a same-named place there taken).
    A text that names no region takes the corpus's hint for the city, if
    there is one (region_hints).
    """
    state, country = region_of(location_text)
    if (state, country) == (None, None) and hint:
        state, country = hint
    query = f"{city}, {state}" if state else city
    key = f"{normalize(city)}|{state or ''}|{country or ''}"
    if key not in cache:
        try:
            cands = arcgis(query, country=country)
            loc = (cands[0].get("location") or {}) if cands else {}
            cache[key] = ((float(loc["y"]), float(loc["x"]))
                          if loc.get("x") is not None else None)
        except Exception:
            cache[key] = None
    return cache[key]


def has_street_number(location_text: str | None) -> bool:
    """A leading house number is the signal that location_text is an address
    rather than a neighbourhood."""
    return bool(re.search(r"\b\d{1,6}\b", location_text or ""))


def build_queries(name: str, location_text: str | None, city: str | None,
                  native: str | None = None) -> list[str]:
    """Best signal first, then one differently-shaped retry.

    Feeding the venue name alongside the location is deliberate: geocoders
    return POI matches, and a POI hit lands on the business rather than the
    middle of the street. The retry injects "restaurant" to push the gazetteer
    toward business records and away from streets and people -- that alone
    rescues places whose first match was a person's name in an office suite.
    """
    queries = []
    # A place with a name in its own script is listed under it locally, and
    # the romanization is the model's guess (猪一 came back "Tonichichi" for
    # "Inoichi"): ask with the native name first.
    if native and city:
        if has_street_number(location_text):
            queries.append(f"{native}, {location_text}")
        queries.append(f"{native}, {city}")
    if has_street_number(location_text):
        queries.append(f"{name}, {location_text}")
    if city:
        queries.append(f"{name}, {city}")
        queries.append(f"{name} restaurant {city}")
    elif location_text:
        queries.append(f"{name}, {location_text}")
    return list(dict.fromkeys(queries))   # dedupe, keep order


def arcgis(query: str, timeout: int = 25, country: str | None = None,
           max_locations: int = 3, near: tuple | None = None) -> list[dict]:
    params = {
        "SingleLine": query, "f": "json", "maxLocations": max_locations,
        # English labels where ArcGIS has them: "Shibuya, Tokyo", not 渋谷区.
        # No effect on US results, which are English already.
        "langCode": "EN",
        "outFields": "Match_addr,Place_addr,Addr_type,City",
    }
    if country:
        params["countryCode"] = country       # ISO 3166-1, limits the search to that country
    if near:
        # businesses only, nearest that point first: the branches around a
        # metro, where "name, town" would keep to the one town
        params["location"] = f"{near[1]},{near[0]}"
        params["category"] = "POI"
    url = ARCGIS + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return (json.load(r) or {}).get("candidates") or []


def evaluate(cand: dict, name: str) -> dict | None:
    """Turn one ArcGIS candidate into a resolution, or None to reject it."""
    attrs = cand.get("attributes") or {}
    addr_type = attrs.get("Addr_type") or ""
    if addr_type in CENTROID_TYPES:
        return None                      # a centroid is not a resolution
    precision = PRECISE_TYPES.get(addr_type)
    if precision is None:
        return None                      # unfamiliar type: decline rather than guess
    score = float(cand.get("score") or 0)
    if score < MIN_SCORE:
        return None

    loc = cand.get("location") or {}
    # ArcGIS returns x=longitude, y=latitude. Swapping them is the classic bug
    # and it silently puts Los Angeles in Antarctica, so assert rather than trust.
    lat, lon = float(loc.get("y", 0)), float(loc.get("x", 0))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    if lat == 0 and lon == 0:
        return None                      # null island

    matched = attrs.get("Match_addr") or cand.get("address") or ""
    # Match_addr holds a BUSINESS NAME only for a POI hit. For an address
    # match it holds the address itself, so taking it as a name gives you
    # "Langer's Deli" -> "704 S Alvarado St": a corrected name that is not a
    # name, and a spurious NAME_DIFFERS because an address shares no words
    # with a restaurant. An address match still gives good coordinates; it
    # just has no opinion about the name, so it offers neither.
    is_poi = addr_type == "POI"
    matched_name = matched.split(",")[0].strip() if is_poi else None
    return {
        "lat": lat, "lon": lon,
        "street_address": attrs.get("Place_addr") or matched,
        "display_name": matched_name,
        "city": attrs.get("City") or None,
        "precision": precision,
        "match_score": score,
        # NAME_DIFFERS is a needs-review bucket, not a verdict. The token
        # guard cannot separate "transcription garble, right restaurant"
        # ("melewa" -> Mei Lai Wah) from "wrong business entirely" ("Vito's
        # Tacos" -> Tito's Tacos); both are simply non-overlapping names.
        # Rejecting outright would throw away the garbled-name corrections
        # that are half the point of geocoding, so these are kept WITH
        # coordinates and flagged -- auditable, and drawable as
        # lower-confidence. Review them before trusting a pin.
        "flag": None if (matched_name is None or names_agree(name, matched_name))
                else "NAME_DIFFERS",
    }


def resolve(name: str, location_text: str | None, city: str | None,
            sleep: float = 1.1, anchors: dict | None = None,
            native: str | None = None, hint: tuple | None = None) -> dict:
    """Resolve one place. Never raises for a bad match -- records why instead."""
    if not city:
        # Without a city there is nothing to verify an answer against, and an
        # unverifiable answer is how you get a confidently wrong pin: "Taco
        # Bell" with no branch returns a real store at score 100 somewhere
        # arbitrary, and a bare street fragment like "Marlborough Ave, 4000"
        # matches a real Marlborough Ave two thousand miles away. Both looked
        # like data in testing. Decline before asking.
        return {"flag": "AMBIGUOUS", "precision": "none", "query": None}

    anchors = {} if anchors is None else anchors
    anchor = city_anchor(city, anchors, location_text, hint)
    # A query that carried a full street address with its ZIP or postcode is
    # trusted over the anchor: "2690 Union Ave, San Jose, CA 95124" leaves the
    # geocoder nothing to guess, and the anchor is the coarser of the two.
    sure = location_text if has_postcode(location_text) else None

    best_seen = 0.0
    for i, query in enumerate(build_queries(name, location_text, city, native)):
        if i:
            time.sleep(sleep)
        try:
            candidates = arcgis(query)
        except Exception as e:
            return {"flag": "NOT_FOUND", "precision": "none", "query": query,
                    "error": str(e)[:200]}
        for cand in candidates:
            best_seen = max(best_seen, float(cand.get("score") or 0))
            got = evaluate(cand, name)
            if not got:
                continue
            if ((cand.get("attributes") or {}).get("Addr_type") in BARE_STREET_TYPES
                    and not (location_text and location_text in query)):
                continue
            # The match must be in the city we asked about. A high score on
            # the right name in the wrong metro is still the wrong restaurant.
            if (anchor and not (sure and sure in query)
                    and km(anchor[0], anchor[1], got["lat"], got["lon"]) > RADIUS_KM):
                continue
            got["query"] = query
            got["source"] = "arcgis"
            # display_name replaces our spelling on the site, which is in
            # Latin letters: a POI that answered in its own script corrects
            # nothing there (the native name is kept on the mention).
            if got.get("display_name") and not re.search(r"[A-Za-z]", got["display_name"]):
                got["display_name"] = None
            return got
    # Distinguish "the geocoder had nothing" from "it had something we refused".
    return {"flag": "LOW_SCORE" if best_seen else "NOT_FOUND",
            "precision": "none", "query": query, "match_score": best_seen or None}


# ── Rescue: what the corpus already knows, for places resolve() left unpinned ──
#
# resolve() sees one name and one city. Two things it never reads say where a
# reel was: the Instagram location tag on the post itself, and where the rest
# of that creator's places are. Corpus.rescue() reads both for places flagged
# AMBIGUOUS, LOW_SCORE or NOT_FOUND, under the same rule as everything above:
# a pin is taken only when nothing the corpus knows contradicts it.

RESCUE_FLAGS = ("AMBIGUOUS", "LOW_SCORE", "NOT_FOUND")

# Two points this close are one branch. A Facebook place page and ArcGIS
# disagree by a building or two about the same restaurant.
SAME_SPOT_KM = 0.5

# A creator's home is the metro they were discovered for (creators.city),
# or, for one found before discovery recorded that, where most of their
# resolved places are: HOME_SHARE of them, and at least HOME_MIN, within
# RADIUS_KM of one another. Either way, a creator with HOME_MIN places of
# whom fewer than HOME_SHARE are there travels too much to have one.
HOME_MIN, HOME_SHARE = 5, 0.5

# A tag on SHARED_MIN or more reels, most of them dedicated to some other
# restaurant, stands for a city, a food hall or a night market, not one place.
SHARED_MIN = 3

# A point is in a city when one of the corpus's pins in that city is this near.
CITY_KM = 30.0

# Candidates asked for when the question is "is this the only one in the
# metro". resolve()'s three would hide a chain's fourth branch.
METRO_MAX = 10

# What the extractor calls a chain's reel: fast food, and a grocery find. The
# geocoder lists a chain's branches under labels of their own ("Checkers",
# where we asked for "Checkers & Rally's"), so "only one in the metro" is no
# test for one; a place with no city whose reels are these stays AMBIGUOUS.
CHAIN_TYPES = ("fast_food", "grocery_find")

# Words that say what kind of place, not which: "Kabuki Japanese Restaurant"
# is the "Kabuki Restaurant Huntington Beach" its creator tagged.
KIND = {"japanese", "korean", "thai", "chinese", "mexican", "indian", "italian",
        "vietnamese", "french", "filipino", "taiwanese", "asian", "fusion",
        "cuisine", "authentic", "famous", "original"}

# States and countries that are also a city: a tag of just "New York" is the city.
CITY_NAMED = {"new york", "washington", "hong kong", "singapore"}


def _words(s: str) -> set[str]:
    # singular, so "Little Skewers" and "Little Skewer" are one name
    return {t[:-1] if len(t) > 3 and t.endswith("s") else t
            for t in tokens(s) if t not in KIND}


def _compact(s: str | None) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", s or "").casefold())


def same_name(ours: str, theirs: str, native: str | None = None, exact: bool = False) -> bool:
    """Are two names one restaurant? Strict, where names_agree is lenient.

    names_agree asks only whether two names share a word, which is right for
    flagging a geocoder's answer and wrong for taking someone else's point as
    ours: "Crab N Spice" shares "crab" with "Crab N Grab", and a name in
    Japanese has no words to share, so it agrees with anything. Here all of
    one name's distinctive words must be in the other ("Baekjeong" is
    "Baekjeong Lynnwood"; "Crab N Spice" is not "Crab N Grab"), or the two
    are one string but for spaces ("Pas Joli", "Pasjoli"), or our name in its
    own script is inside theirs ("豊田屋" in "あんこう鍋・白子鍋 豊田屋"), or
    they are spelled alike (spelled_alike: "Ishanghai", "I Shanghai Delight").

    That fits a tag, which the creator chose for this reel. A geocoder's
    search hit has no such claim -- asked for "Aki Boulangerie" it offers "La
    Boulangerie", and for "John Baker" a dentist, "John Baker DDS" -- so to
    take one, `exact` wants the same distinctive words, none extra on
    either side.
    """
    nat = _compact(native)
    if len(nat) >= 2 and re.search(r"[^\x00-\u024f]", nat) and nat in _compact(theirs):
        return True
    a, b = normalize(ours).replace(" ", ""), normalize(theirs).replace(" ", "")
    if a and a == b:
        return True
    mine, other = _words(ours), _words(theirs)
    if exact:
        return bool(mine) and mine == other
    return bool(mine and other and (mine <= other or other <= mine)) or spelled_alike(ours, theirs)


def _branch_of(ours: str, theirs: str, native: str | None = None) -> bool:
    """Could a geocoder's business be a branch of ours? same_name, or their
    name is ours run together and then some: "Hechalou Xindian" is a branch
    of "He Cha Lou". Looser than same_name on purpose, and only ever used to
    count branches -- a second one keeps a place unpinned -- never to take
    one: by this test "Sushi Genesis" would be "Sushi Gen"."""
    a, b = normalize(ours).replace(" ", ""), normalize(theirs).replace(" ", "")
    return same_name(ours, theirs, native) or (len(a) >= 5 and b.startswith(a))


def ig_tag(location) -> dict | None:
    """A reel's Instagram location tag ($.ig.location in posts.raw_metadata)
    as {pk, name, lat, lon}, or None when it has no point to offer."""
    if isinstance(location, str):
        try:
            location = json.loads(location)
        except ValueError:
            return None
    loc = location if isinstance(location, dict) else {}
    if loc.get("lat") is None or loc.get("lng") is None or not (loc.get("name") or "").strip():
        return None
    lat, lon = float(loc["lat"]), float(loc["lng"])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return {"pk": str(loc.get("pk") or ""), "name": loc["name"].strip(), "lat": lat, "lon": lon}


def _region_word(p: str) -> bool:
    return p in US_STATES or p in COUNTRIES or p in CANADA or (len(p) == 2 and p.upper() in STATE_ABBR)


def tag_kind(name: str, towns: set[str]) -> str:
    """What a tag names: 'region' (a state or a country), 'town' (a city or a
    part of one) or 'poi' (a business, as far as anyone can tell).

    A tag is a name and a point and nothing else -- no type, no address -- and
    a city's page looks just like a restaurant's: "Pasadena, California" at
    (34.1467, -118.1488). So a tag is a town when its name is one: a city the
    corpus knows ("Venice", "Tokyo"), or anything ending in a state, a country
    or such a city ("Koreatown, Los Angeles"). That makes the odd business a
    town too ("Trader Joe's-San Dimas,CA"), which costs a pin, never a wrong
    one. towns: normalized city names, as towns() builds them.
    """
    parts = [p for p in (normalize(x) for x in re.split(r"[,|]", name or "")) if p]
    if not parts:
        return "poi"         # no Latin letters to judge by: only a native-script match takes it
    if all(_region_word(p) for p in parts) and parts[0] not in CITY_NAMED:
        return "region"
    if parts[0] in towns or (len(parts) > 1 and (_region_word(parts[-1]) or parts[-1] in towns)):
        return "town"
    return "poi"


def towns(cities) -> set[str]:
    """Normalized city names for tag_kind, from every city the corpus has
    seen: what creators said, and what the geocoder answered."""
    return {c for c in (normalize(x) for x in cities if x) if c}


def shared_tags(tagged) -> set[str]:
    """pks of tags that stand for many restaurants, not one: a city's page, a
    food hall, a night market, a fair. tagged: (tag, [(name, native), ...])
    per tagged reel, with the restaurants it is dedicated to."""
    seen: dict[str, list[int]] = {}
    for tag, names in tagged:
        s = seen.setdefault(tag["pk"], [0, 0])
        s[0] += 1
        s[1] += any(same_name(n, tag["name"], nat) for n, nat in names)
    return {pk for pk, (n, agree) in seen.items() if pk and n >= SHARED_MIN and agree < n / 2}


def home(points, at: tuple | None = None) -> dict | None:
    """Where a creator is based, {lat, lon, city}, or None. points: (lat,
    lon, city) per distinct place they resolved to. at: the middle of the
    metro they were discovered for; without one, the middle of whichever
    cluster holds the most of their places. The home is the middle of their
    places within RADIUS_KM of that, named for the city most of those are
    in -- or None when under HOME_SHARE of their places are there (with
    fewer than HOME_MIN, there is no telling)."""
    if at is None:
        if len(points) < HOME_MIN:
            return None
        step = max(1, len(points) // 200)        # any 200 of them find the cluster
        at = max(points[::step], key=lambda p: sum(
            km(p[0], p[1], q[0], q[1]) <= RADIUS_KM for q in points))
    near = [q for q in points if km(at[0], at[1], q[0], q[1]) <= RADIUS_KM]
    if len(points) >= HOME_MIN and len(near) < HOME_SHARE * len(points):
        return None
    if not near:
        return None
    lats, lons = sorted(q[0] for q in near), sorted(q[1] for q in near)
    return {"lat": lats[len(lats) // 2], "lon": lons[len(lons) // 2], "city": _most(q[2] for q in near)}


def homes(spots: dict, metros: dict | None = None) -> dict:
    """{handle: home()} for every creator who has one. spots: {handle:
    [(lat, lon, city), ...]}. metros: {handle: metro slug} (creators.city).
    A metro's middle is found from the places of every creator discovered
    for it, together: one creator's few places don't say where Tokyo is,
    ten creators' do."""
    metros = metros or {}
    middle = {}
    for slug in set(metros.values()) - {None, ""}:
        m = home([q for h, sl in metros.items() if sl == slug for q in spots.get(h, ())])
        if m:
            middle[slug] = m
    out = {}
    for h in set(spots) | set(metros):
        own, slug = spots.get(h, []), metros.get(h)
        if not slug:
            x = home(own)
        elif slug not in middle:
            x = None
        elif len(own) < HOME_MIN:
            x = middle[slug]                 # too few of their own to say otherwise
        else:
            x = home(own, (middle[slug]["lat"], middle[slug]["lon"]))
        if x:
            out[h] = x
    return out


def _most(names) -> str | None:
    """The most common of some city names, as one of them spells it."""
    counts: dict[str, list] = {}
    for n in names:
        if n and normalize(n):
            counts.setdefault(normalize(n), [0, n])[0] += 1
    return max(counts.values(), key=lambda c: c[0])[1] if counts else None


class Pins:
    """The corpus's resolved places, found by where they are. rows: (lat, lon,
    city, name) per place; name may be None for a pin that only says where a
    city is (a NAME_DIFFERS pin is somewhere real, just not ours)."""

    def __init__(self, rows):
        self.cells: dict[tuple, list] = {}
        self.named: dict[str, list] = {}
        for lat, lon, city, name in rows:
            self.cells.setdefault(self._cell(lat, lon), []).append((lat, lon, city))
            if name:
                self.named.setdefault(normalize(name), []).append((lat, lon))

    @staticmethod
    def _cell(lat, lon):
        return math.floor(lat * 10), math.floor(lon * 10)

    def near(self, lat, lon, within):
        dy = math.ceil(within / 11.1)
        dx = math.ceil(within / (11.1 * max(math.cos(math.radians(lat)), 0.1)))
        y, x = self._cell(lat, lon)
        for i in range(y - dy, y + dy + 1):
            for j in range(x - dx, x + dx + 1):
                for p in self.cells.get((i, j), ()):
                    if km(lat, lon, p[0], p[1]) <= within:
                        yield p

    def in_town(self, city, lat, lon) -> bool:
        """Is a point within CITY_KM of a pin in a city by this name? A city's
        own pins outline it, so this is the anchor's question -- is that
        point in this city -- asked of the corpus instead of the network."""
        want = normalize(city)
        return bool(want) and any(normalize(p[2]) == want for p in self.near(lat, lon, CITY_KM))

    def spots(self, name, lat=None, lon=None) -> list[tuple]:
        """The distinct spots where the corpus already has a pin by this name,
        one per branch it knows of: within RADIUS_KM of a point, or anywhere."""
        out = []
        for a, b in self.named.get(normalize(name), ()):
            if ((lat is None or km(lat, lon, a, b) <= RADIUS_KM)
                    and not any(km(a, b, *s) <= SAME_SPOT_KM for s in out)):
                out.append((a, b))
        return out


class Corpus:
    """What the corpus knows that a place's own row does not: which tags name
    a town, where each creator is based, and where its pins already are.

    pins: Pins. tagged: as shared_tags() takes it. homes: {handle: home()}.
    cities: every city name seen, for towns(). said: {post: [(city, pin or
    None), ...]} for the mentions of each reel that name a city, with their
    place's pin when it has one.
    """

    def __init__(self, pins: Pins, tagged, homes: dict, cities, said: dict | None = None):
        self.pins = pins
        self.homes = homes
        self.towns = towns(cities)
        self.shared = shared_tags(tagged)
        self.said = said or {}

    def metro(self, m: dict, homes: bool = True) -> dict | None:
        """Where one reel was, {lat, lon, via}: its tag, which says where
        the creator stood; else the city its other mentions name; else the
        creator's home. A state or a country is no metro, nor a tag that
        stands for many places but names no town (a creator's own page, a
        brand's).

        A reel that names a city is placed there or nowhere: a New Yorker's
        San Francisco breakfast-burrito reel, which names Bodega in San
        Francisco and, in passing, Celeste with no city, is no reason to
        look for Celeste in New York. So it is placed at its own pin for
        that city, and not at all if it names two cities or none of its
        places there is pinned yet.

        And the home places only a reel dedicated to the place. A round-up
        is as often a city guide from a trip that never says the city ("20
        must-eat restaurants in Philly" named Laser Wolf, and the New
        Yorker's home found the Brooklyn one).
        """
        tag = m.get("tag")
        if tag:
            kind = tag_kind(tag["name"], self.towns)
            if kind == "town" or (kind == "poi" and tag["pk"] not in self.shared):
                return {"lat": tag["lat"], "lon": tag["lon"], "via": "tag"}
        said = self.said.get(m.get("post"))
        if said:
            pins = [pin for _, pin in said if pin]
            if len({normalize(c) for c, _ in said}) > 1 or not pins:
                return None
            return {"lat": pins[0][0], "lon": pins[0][1], "via": "reel"}
        h = self.homes.get(m.get("handle")) if homes and m.get("type") == "dedicated" else None
        return dict(h, via="home") if h else None

    def tagged_spot(self, name: str, mentions: list[dict]) -> tuple[dict, set] | None:
        """(tag, posts): the one spot the place's own reels tagged it at, and
        the reels that did, or None.

        A reel dedicated to this restaurant that tagged a business by the
        same name (same_name, which "Crab N Grab" fails for "Crab N Spice")
        is the creator's own answer to where it is -- when the tag is a
        business, not a town (tag_kind) or a page many restaurants share
        (shared_tags), and every reel that tagged it so tagged the same spot.
        Two spots are two branches, and the place is one row.
        """
        mine = [m for m in mentions if m.get("type") == "dedicated" and m.get("tag")
                and m["tag"]["pk"] not in self.shared
                and tag_kind(m["tag"]["name"], self.towns) == "poi"
                and same_name(name, m["tag"]["name"], m.get("native"))]
        if not mine:
            return None
        spot = mine[0]["tag"]
        if any(km(spot["lat"], spot["lon"], m["tag"]["lat"], m["tag"]["lon"]) > SAME_SPOT_KM
               for m in mine):
            return None
        return spot, {m["post"] for m in mine}

    def tag_pin(self, name: str, city: str, mentions: list[dict]) -> dict | None:
        """For a place with a city: its own reels' tag (tagged_spot) as its
        pin, or None. Reads only the corpus, so it is asked every run.

        Taken only when nothing else says otherwise: the spot is in the
        place's city (Pins.in_town); every other reel of it that has a tag
        tagged somewhere within RADIUS_KM; and if any reel didn't tag this
        spot, the corpus knows no other branch of the name nearby, which
        that reel could as well have been.
        """
        hit = self.tagged_spot(name, mentions)
        if not hit:
            return None
        spot, posts = hit
        lat, lon = spot["lat"], spot["lon"]
        rest = [m for m in mentions if m["post"] not in posts]
        if rest and any(km(lat, lon, *s) > SAME_SPOT_KM for s in self.pins.spots(name, lat, lon)):
            return None
        for m in rest:
            # the city speaks for these reels; a creator's home does not
            where = self.metro(m, homes=False)
            if where and km(where["lat"], where["lon"], lat, lon) > RADIUS_KM:
                return None
        if not self.pins.in_town(city, lat, lon):
            return None
        return _from_tag(spot, city)

    def metro_pin(self, name: str, native: str | None, mentions: list[dict],
                  sleep: float = 1.1) -> dict | None:
        """For a place with no city: ask the geocoder for the name around the
        one metro its reels were in, and take an answer only when it is the
        only business by that name there. None when there is no one metro to
        ask in.

        Every reel of the place has to be placed -- by its tag of the place
        itself (tagged_spot), its other tag, the city it names, or its
        creator's home (metro) -- within RADIUS_KM of the others: "Taco Bell"
        posted from three cities is three restaurants under one name, and so
        is a name posted by someone whose home we don't know. Not asked
        either: a chain's reel (CHAIN_TYPES), or a name the corpus has pinned
        outside the metro. Then the geocoder is asked for the businesses by
        that name nearest the metro's middle, METRO_MAX deep. Asked for
        "Susie Cakes, Newport Beach" it lists one, the one in that town;
        asked for "Susie Cakes" around Newport Beach, ten, three of them in
        Orange County. Two by the name within RADIUS_KM (_branch_of) are
        branches we can't tell apart, so the place stays AMBIGUOUS, now with
        the query that showed it. The one business is taken only if its name
        is ours exactly (same_name's `exact`) and it is within CITY_KM. With a tagged spot, the one business
        must be at that spot (or there must be none, the tag being the only
        branch anyone knows of), and the geocoder's record is taken over the
        tag's when it clears evaluate(): it has a street address.
        """
        if any(m.get("content") in CHAIN_TYPES for m in mentions):
            return None
        hit = self.tagged_spot(name, mentions)
        spot, posts = hit if hit else (None, set())
        metros = [self.metro(m) for m in mentions if m["post"] not in posts]
        if spot:
            metros.insert(0, {"lat": spot["lat"], "lon": spot["lon"], "via": "tag"})
        if not metros or any(x is None for x in metros):
            return None
        mid = metros[0]
        if any(km(mid["lat"], mid["lon"], x["lat"], x["lon"]) > RADIUS_KM for x in metros):
            return None
        # The key is the name alone, so a pin by this name anywhere is
        # another branch, or another restaurant, that its reels could be.
        known = self.pins.spots(name)
        if len(known) > 1 or any(
                km(mid["lat"], mid["lon"], *k) > RADIUS_KM
                or (spot and km(spot["lat"], spot["lon"], *k) > SAME_SPOT_KM) for k in known):
            return None
        query = f"{name} @ {mid['lat']:.4f},{mid['lon']:.4f}"
        time.sleep(sleep)
        try:
            candidates = arcgis(name, max_locations=METRO_MAX, near=(mid["lat"], mid["lon"]))
        except Exception:
            return None                  # asked nothing: the next run asks again
        spots, best = [], None
        for cand in candidates:
            attrs = cand.get("attributes") or {}
            if attrs.get("Addr_type") != "POI":
                continue
            if not _branch_of(name, (attrs.get("Match_addr") or "").split(",")[0], native):
                continue
            loc = cand.get("location") or {}
            lat, lon = float(loc.get("y", 0)), float(loc.get("x", 0))
            if km(mid["lat"], mid["lon"], lat, lon) > RADIUS_KM:
                continue
            if not any(km(lat, lon, *s) <= SAME_SPOT_KM for s in spots):
                spots.append((lat, lon))      # a branch, by the loose test...
            if not best and same_name(name, (attrs.get("Match_addr") or "").split(",")[0], native, exact=True):
                best = evaluate(cand, name)   # ...and ours, by the exact one
        unsure = {"flag": "AMBIGUOUS", "precision": "none", "query": query}
        if len(spots) > 1:
            return unsure
        if spot and spots and km(spot["lat"], spot["lon"], *spots[0]) > SAME_SPOT_KM:
            return unsure                # the geocoder's one is another branch than the tag's
        if best:
            # no city: resolve() never pins without one, so a pin with none
            # is this pass's own, which is how holds() is asked of it later
            best.update(query=query, source="arcgis", city=None)
            if best.get("display_name") and not re.search(r"[A-Za-z]", best["display_name"]):
                best["display_name"] = None
            got = best
        elif spot:
            got = _from_tag(spot, None)
        else:
            return unsure
        # Branches are counted out to RADIUS_KM, but the one taken has to be
        # within CITY_KM of where the reels were: a home or a town's tag is a
        # point, and the evidence thins with distance. Measured: of the pins
        # this took past 30 km, three of four were another restaurant or a
        # branch the geocoder didn't list (a "Melina" in Hidalgo for Mexico
        # City's Melina Bistrot; Yama's in Westminster, where the reel's
        # fries are Huntington Beach's).
        if km(mid["lat"], mid["lon"], got["lat"], got["lon"]) > CITY_KM:
            return unsure
        # as holds() will ask of it on every later run
        return got if self.holds(name, got, mentions) else unsure

    def holds(self, name: str, pin: dict, mentions: list[dict]) -> bool:
        """Does a pin on a place with no city fit every reel of it, and is it
        the only pin by its name? Its key has no city, so a reel posted later
        from another metro joins it on the name alone, and a place of the
        same name resolved later elsewhere is one its reels could as well
        be; once either happens, or a reel joins that we can't place, the
        pin no longer speaks for all of them. Asked of every such pin on
        every run: every pin with no city, since resolve() never makes one.
        """
        if any(km(pin["lat"], pin["lon"], *s) > SAME_SPOT_KM for s in self.pins.spots(name)):
            return False
        for m in mentions:
            where = self.metro(m)
            if where is None or km(where["lat"], where["lon"], pin["lat"], pin["lon"]) > RADIUS_KM:
                return False
        return True

    def rescue(self, place: dict, mentions: list[dict], ask: bool = True,
               sleep: float = 1.1) -> dict | None:
        """A better answer for a place resolve() left unpinned, or None for
        no change.

        place: {name, city, flag, query}, as the places table has it.
        mentions: its mentions in each post's latest extraction, each {post,
        type (mention_type), content (content_type), handle, native, tag
        (ig_tag())}, as db.mention_evidence reads them. ask: whether
        the geocoder may be asked. A place with a city is never asked again
        (resolve() did); one with none is asked once, and its query, kept
        whatever the answer, is what says it was.
        """
        if place.get("flag") not in RESCUE_FLAGS or not mentions:
            return None
        if place.get("city"):
            return self.tag_pin(place["name"], place["city"], mentions)
        if not ask or place.get("query"):
            return None
        native = next((m["native"] for m in mentions if m.get("native")), None)
        return self.metro_pin(place["name"], native, mentions, sleep)


def _from_tag(spot: dict, city: str | None) -> dict:
    """A resolution at an Instagram tag's point. Precision 'poi': the tag is a
    business's own page. It has no address, and its name is the creator's
    choice of page, so it corrects nothing."""
    return {
        "lat": spot["lat"], "lon": spot["lon"], "precision": "poi", "source": "instagram",
        "display_name": None, "street_address": None, "match_score": None,
        "city": city, "flag": None,
        "query": f"instagram location {spot['pk']}: {spot['name']}"[:200],
    }


def corpus(places: list[dict], mentions: list[dict], metros: dict | None = None) -> Corpus:
    """The Corpus for a rescue pass. places: every places row (db.all_places);
    mentions: every mention with its reel's handle and tag
    (db.mention_evidence); metros: {handle: creators.city}."""
    by_key = {p["place_key"]: p for p in places}
    # a NAME_DIFFERS pin is somewhere real, so it says where a city is; it is
    # just not a branch of the name we asked for
    pins = Pins((p["lat"], p["lon"], p["city"], None if p["flag"] else p["name"])
                for p in places if p["lat"] is not None)
    # a creator's places: the distinct places their reels resolved to
    spots: dict[str, dict] = {}
    for m in mentions:
        p = by_key.get(m["key"])
        if p and p["lat"] is not None and not p["flag"] and m.get("handle"):
            spots.setdefault(m["handle"], {})[m["key"]] = (p["lat"], p["lon"], p["city"])
    based = homes({h: list(s.values()) for h, s in spots.items()}, metros)
    tagged: dict = {}
    for m in mentions:
        if m.get("tag"):
            names = tagged.setdefault(m["post"], (m["tag"], []))[1]
            if m.get("type") == "dedicated":
                names.append((m["name"], m.get("native")))
    cities = [m.get("city") for m in mentions] + [p["city"] for p in places]
    said: dict = {}
    for m in mentions:
        if m.get("city"):
            p = by_key.get(m["key"])
            pin = (p["lat"], p["lon"]) if p and p["lat"] is not None and not p["flag"] else None
            said.setdefault(m["post"], []).append((m["city"], pin))
    return Corpus(pins, tagged.values(), based, cities, said)

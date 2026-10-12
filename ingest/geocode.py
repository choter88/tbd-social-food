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


def names_agree(ours: str, theirs: str) -> bool:
    """Do two names share a distinctive word? Empty either side = can't tell."""
    a, b = tokens(ours), tokens(theirs)
    if not a or not b:
        return True          # nothing to contradict; let the score decide
    return bool(a & b)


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


def arcgis(query: str, timeout: int = 25, country: str | None = None) -> list[dict]:
    params = {
        "SingleLine": query, "f": "json", "maxLocations": 3,
        # English labels where ArcGIS has them: "Shibuya, Tokyo", not 渋谷区.
        # No effect on US results, which are English already.
        "langCode": "EN",
        "outFields": "Match_addr,Place_addr,Addr_type,City",
    }
    if country:
        params["countryCode"] = country       # ISO 3166-1, limits the search to that country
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

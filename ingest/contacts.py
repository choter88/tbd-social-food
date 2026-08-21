"""Stage 5 (optional): real phone numbers and websites from OpenStreetMap.

We carry no contact details of our own and inventing them is not an option --
a wrong number on a real restaurant sends real calls to a stranger. OSM
publishes phone/website tags for many POIs, so this asks Nominatim for them
and keeps only what it can defend.

Two guards, because a plausible-but-wrong match is worse than no match:
  1. only places geocoded to an exact street address are looked up at all
  2. the OSM feature's own name must share a distinctive token with ours, so
     a query that drifts onto the shop next door is discarded, not trusted

The result is deliberately sparse. That is the guards working, not a bug.

Nominatim's usage policy: max 1 request/second and a real User-Agent. This is
a one-time enrichment over a local database, which is the intended use of
their free tier -- not a per-visitor runtime call.
"""

import json
import time
import urllib.parse
import urllib.request

from .geocode import tokens

NOMINATIM = "https://nominatim.openstreetmap.org/search"
UA = {"User-Agent": "reel-ingest/1.0 (one-time contact enrichment for a personal "
                    "research project; github.com/choter88/tbd-social-food)"}
SLEEP = 1.05


def same_place(ours: str, theirs: str) -> bool:
    """Require a shared distinctive word. "Joe's Pizza" vs "Joe's Pizza NY"
    passes; "Joe's Pizza" vs "Chase Bank" does not.

    Stricter than the geocoding stage on purpose: there, a non-matching name
    is kept and flagged because it might be a garbled-name correction. Here,
    an unverifiable match means publishing someone else's phone number, so
    the tie goes to recording nothing.
    """
    a, b = tokens(ours), tokens(theirs)
    return bool(a and b and (a & b))


def lookup(query: str, timeout: int = 20) -> dict | None:
    url = NOMINATIM + "?" + urllib.parse.urlencode({
        "q": query, "format": "jsonv2", "limit": 1,
        "extratags": 1, "addressdetails": 0})
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        res = json.load(r)
    return res[0] if res else None


def pick(extratags: dict | None, *keys) -> str:
    """First present tag, first value. OSM multi-values are ';'-separated and
    publishing "555-1234;555-9999" as a phone number helps nobody."""
    for k in keys:
        v = (extratags or {}).get(k)
        if v:
            return v.split(";")[0].strip()
    return ""


def contacts_for(name: str, street_address: str) -> dict | None:
    """Returns {'tel', 'web', 'matched'} or None when nothing is defensible."""
    hit = lookup(f"{name}, {street_address}")
    if not hit:
        return None
    extra = hit.get("extratags") or {}
    tel = pick(extra, "phone", "contact:phone", "telephone")
    web = pick(extra, "website", "contact:website", "url")
    if not (tel or web):
        return None
    osm_name = hit.get("name") or hit.get("display_name", "")
    if not same_place(name, osm_name):
        return None
    return {"tel": tel, "web": web, "matched": osm_name}

"""One restaurant, one pin: find the look-alikes the site's canon() misses.

canon() (the site repo's src/canon.py) folds spellings that are the same
letters once spacing, "&"/"and" and plurals are set aside. A misheard or
misread name is not: "Jumunjin" and "Jumin Jin" sat side by side in Buena
Park, as did "Seoul Stop" and "Seoul Stop at The Source OC". This finds such
pairs inside one city and has Claude decide each one, once. Every decision
is a row in the site's src/pipeline/reference/place_merges.tsv, which
merge_dupes() reads; a row a person writes there overrules Claude's.

Candidates (same city, after the site's own merge):
  prefix -- one name is the other plus words ("Jinsol" / "Jinsol Gukbap")
  fuzzy  -- near-identical letters ("jumunjin" / "juminjin")
  point  -- two exact pins on one spot with names that overlap at all
Two exact pins more than FAR_KM apart are two places whatever they are
called (branches, namesakes), so they are never asked about.

Reject, do not settle: a merge Claude is unsure of is "different". A
duplicate left split costs a second pin; a wrong merge sends someone to
another restaurant's reviews.
"""

import csv
import difflib
import importlib.util
import json
import math
import os
import re
import sys
import unicodedata
from pathlib import Path

import anthropic

from . import usage
from .discover import FALLBACK_BETA

# Sonnet 5.5: the call reads names, addresses and dish lists, no images.
DEFAULT_MODEL = "claude-sonnet-5-5"
PER_CALL = 20          # pairs per request
FAR_KM = 0.3           # two exact pins further apart than this are two places
POINT_KM = 0.04        # "the same spot", for the point rule
FUZZY = 0.85           # SequenceMatcher ratio on the joined keys
HEADER = ["city", "a", "b", "verdict", "by", "note"]
PREAMBLE = """\
# Which look-alike places in one city are one restaurant (src/canon.py folds every `same` pair).
# a and b are canon() keys; city is canon.city_key(). `ingest place-dupes` (tbd-social-food)
# appends Claude's decisions (by = claude). To overrule one, add a row for the same pair with
# your name in `by`: a person's row always wins, whatever comes after it.
"""


def model_id() -> str:
    return os.environ.get("PLACE_DUPES_MODEL", DEFAULT_MODEL)


def load_canon(site: Path):
    """The site's own canon module, so the keys here are the keys there.
    Loaded with the site's src first on the path, as the site's scripts run:
    canon.py imports its neighbours (musts, since 2026-10-14), and without
    this every nightly's place-dupes stopped at that import."""
    src = str(site / "src")
    spec = importlib.util.spec_from_file_location("site_canon", site / "src" / "canon.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, src)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(src)
    return mod


def merges_path(site: Path) -> Path:
    return site / "src" / "pipeline" / "reference" / "place_merges.tsv"


def decided(path: Path) -> set[tuple]:
    """(city, a, b) of every pair anyone has ruled on, a < b."""
    if not path.exists():
        return set()
    out = set()
    with open(path, newline="") as f:
        for row in csv.reader(f, delimiter="\t"):
            if len(row) >= 5 and not row[0].startswith("#") and row[0] != "city":
                out.add((row[0], *sorted((row[1], row[2]))))
    return out


def words(name: str) -> list[str]:
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    w = re.findall(r"[a-z0-9]+", s.replace("'", "").replace("’", ""))
    return [x for x in w if x not in ("and", "the")]


def km(a: dict, b: dict) -> float | None:
    if a.get("lat") is None or b.get("lat") is None:
        return None
    return math.hypot((a["lat"] - b["lat"]) * 111.0,
                      (a["lon"] - b["lon"]) * 111.0 * math.cos(math.radians(a["lat"])))


def rule(a: dict, b: dict) -> str | None:
    """Why a and b (same city) might be one place, or None."""
    wa, wb = words(a["name"]), words(b["name"])
    ja, jb = "".join(wa), "".join(wb)
    if not ja or not jb or ja == jb:
        return None
    d = km(a, b)
    if a.get("exact") and b.get("exact") and d is not None and d > FAR_KM:
        return None
    short, long_ = sorted((wa, wb), key=len)
    if long_[:len(short)] == short and len("".join(short)) >= 4:
        return "prefix"
    ratio = difflib.SequenceMatcher(None, ja, jb).ratio()
    if min(len(ja), len(jb)) >= 6 and ratio >= FUZZY:
        return "fuzzy"
    if (a.get("exact") and b.get("exact") and d is not None and d <= POINT_KM
            and (ratio >= 0.6 or set(wa) & set(wb) - {"cafe", "coffee", "restaurant", "kitchen", "bar"})):
        return "point"
    return None


def candidates(places: list[dict], canon_mod, done: set[tuple]) -> list[dict]:
    """Pairs worth asking about, in the order the site lists places. `places`
    is the site's raw index (src/places.json); it is merged here first, with
    the decisions so far, so a pair already folded is never asked again."""
    merged, _ = canon_mod.merge_dupes(places)
    by_city: dict[str, list[dict]] = {}
    for p in merged:
        by_city.setdefault(canon_mod.city_key(p), []).append(p)
    out, seen = [], set()
    for city, ps in by_city.items():
        if not city:
            continue
        for i, a in enumerate(ps):
            for b in ps[i + 1:]:
                why = rule(a, b)
                if not why:
                    continue
                ka, kb = sorted((canon_mod.canon(a["name"]), canon_mod.canon(b["name"])))
                key = (city, ka, kb)
                if ka == kb or key in done or key in seen:
                    continue
                seen.add(key)
                out.append({"city": city, "a": ka, "b": kb, "rule": why, "km": km(a, b),
                            "pa": a if canon_mod.canon(a["name"]) == ka else b,
                            "pb": b if canon_mod.canon(a["name"]) == ka else a})
    return out


SCHEMA = {
    "type": "object",
    "properties": {"pairs": {"type": "array", "items": {
        "type": "object",
        "properties": {"i": {"type": "integer"}, "same": {"type": "boolean"},
                       "why": {"type": "string"}},
        "required": ["i", "same", "why"], "additionalProperties": False}}},
    "required": ["pairs"], "additionalProperties": False,
}

SYSTEM = """You decide whether two entries on a restaurant map are the same restaurant.

Each entry was read from food creators' videos by a model, so names carry
misspellings, romanization variants, an added cuisine or location word, or a
mall or food hall appended ("Seoul Stop at The Source OC"). Both entries are
in the same city.

same = true only when they are one business at one location: a spelling or
romanization variant, a name with or without a descriptor, a typo. Use the
addresses, the dishes, the cuisine and the distance.

same = false when they are two businesses: different restaurants with similar
names, a restaurant and a different concept by the same owners (e.g. a
sit-down place and its sandwich shop next door), two stalls in one food hall
or mall, a venue and an event or a business inside it, or two branches at
different addresses. "Approximate" means the pin is only a guess at the city,
so its distance says nothing.

When you are unsure, answer false: a wrong merge sends people to the wrong
restaurant; a missed one only leaves a second pin.

why: one short sentence."""


def describe(p: dict) -> str:
    clips = p.get("clips") or []
    cu = sorted({c.get("cu") for c in clips if c.get("cu")})
    dishes = []
    for c in clips:
        for d in c.get("ds") or []:
            if d.get("n") and d["n"] not in dishes:
                dishes.append(d["n"])
    verdict = next((c.get("v") for c in clips if c.get("v")), "")
    where = p.get("addr") or "(no street address)"
    return (f"name: {p['name']}\n  address: {where} ({'exact pin' if p.get('exact') else 'approximate'})\n"
            f"  cuisine: {', '.join(cu) or '?'}\n  dishes: {'; '.join(dishes[:8]) or '?'}\n"
            f"  creators: {', '.join(sorted({c.get('h') for c in clips if c.get('h')}))}; "
            f"{len(clips)} video(s)\n  a creator said: {verdict[:160]}")


def prompt(pairs: list[dict]) -> str:
    out = []
    for i, c in enumerate(pairs):
        d = "unknown" if c["km"] is None else f"{c['km'] * 1000:.0f} m"
        out.append(f"[{i}] city: {c['city']}; pins {d} apart\n A {describe(c['pa'])}\n B {describe(c['pb'])}")
    return "\n\n".join(out)


def judge(pairs: list[dict], *, client=None, model: str | None = None) -> list[dict]:
    """Claude's verdict on each pair: [{i, same, why}] in pairs' order. A pair
    the answer leaves out is left undecided (asked again next run)."""
    client = client or anthropic.Anthropic()
    resp = client.beta.messages.create(
        betas=[FALLBACK_BETA], fallbacks="default",
        model=model or model_id(), max_tokens=8000, system=SYSTEM,
        messages=[{"role": "user", "content": prompt(pairs)}],
        output_config={"format": {"type": "json_schema", "schema": SCHEMA}, "effort": "low"})
    usage.record("place-dupes", resp.model, resp.usage)
    if resp.stop_reason == "refusal":
        raise RuntimeError("place-dupes judging declined")
    got = json.loads(next(b.text for b in resp.content if b.type == "text"))["pairs"]
    return [v for v in got if 0 <= v["i"] < len(pairs)]


def append(path: Path, rows: list[list[str]]) -> None:
    new = not path.exists()
    with open(path, "a", newline="") as f:
        if new:
            f.write(PREAMBLE)
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        if new:
            w.writerow(HEADER)
        w.writerows(rows)


def row(c: dict, v: dict) -> list[str]:
    note = " ".join(f"{c['pa']['name']} / {c['pb']['name']}: {v['why']}".split())
    return [c["city"], c["a"], c["b"], "same" if v["same"] else "different", "claude", note]

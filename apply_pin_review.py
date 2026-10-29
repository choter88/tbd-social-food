"""Apply the pin review: places Peter chose Google's record for take Google's pin and address.

The review page shows each place where Google's record (bought from Bright Data) and ours
disagree: a city pin Google has an address for, a pin with nothing of its name nearby but one
farther away, a doubtful name. Each choice is "theirs" (use Google's), "ours", "multi" (the place
has several locations, so no one branch's pin), "skip", or "" (undone). Only "theirs" changes
anything here: the place's reels.db rows get Google's spot and
address, precision 'poi', source 'brightdata:google_maps', and a query naming the snapshot and
Google's place id. The phone, website and contact lookup made at the old pin are cleared, so
`ingest contacts` looks again at the new one. A "theirs" that carries a `name` (the page's Misspelled: same
place, our spelling wrong) also sets display_name and name_source 'review', so the site shows that spelling. "addr" (the
page's Correct address: ours and Google's both wrong) carries the address Peter typed: it is looked up with
ArcGIS, as `ingest geocode` does, and only a building, a street address or a named business there is taken; the
row gets that spot, the typed address, source 'review'. An address the lookup can't place is listed and skipped.
"name" (the page's Misspelled, since it searches again) carries the corrected spelling: with --respelled (the
Bright Data lookup under that name, scratch/brightdata-test/respell.py) a match is taken as Google's record for the
place, spelling and all; without one only the spelling is corrected and the pin stays.
"ours", "multi" and "skip" leave the row as it is.

Inputs:
  REVIEW     pin_review.jsonl from the Bright Data run: each row's kind, the app's place id,
             and Google's record (name, addr, lat, lon, id)
  INDEX      the app's places index (places.idx): a place's name, city and reels, to find its
             reels.db rows. By name and city first; else by the mentions in its reels that
             carry its name (a city spelled two ways is two rows, and both move)
  DECISIONS  the review page's saved choices, exported as JSON: one file, or a folder of them.
             Each holds {"<kind>:<place id>": {"v": ..., "at": ...}}, bare or under "data";
             the latest `at` wins

  python apply_pin_review.py DB REVIEW INDEX DECISIONS                       dry run: reads, writes nothing
  python apply_pin_review.py DB REVIEW INDEX DECISIONS --apply --backup F.json   saves the rows, then writes
  python apply_pin_review.py DB --restore F.json                             puts those rows back exactly

DB is a path, required: there is no default, so it never lands on reels.db by accident. A dry
run opens it read-only.
"""
import argparse
import json
import os
import re
import sqlite3
import time
from pathlib import Path

from ingest import db, geocode

SOURCE = "brightdata:google_maps"
REVIEW_SOURCE = "review"
PLACED_TYPES = ("POI", "PointAddress", "StreetAddress")   # a building or a business, never a bare street
FAR_KM = 60   # Google's answer this far from where the app has the place is another branch (a chain's shared phone)
PLUS_CODE = re.compile(r"^[23456789CFGHJMPQRVWX]{4,8}\+[23456789CFGHJMPQRVWX]{2,3}\b[\s,]*")


US_TOWN = re.compile(r",\s*([^,]+?),\s*[A-Z]{2}\s+\d{5}(?:-\d{4})?,\s*(?:United States|USA)\s*$")


def town_in(addr):
    """The town of a US address in Google's form ("..., Venice, CA 90292, United States" -> "Venice"), or None."""
    m = US_TOWN.search(addr or "")
    return m.group(1).strip() if m else None


MOVED_FAR_KM = 500


def city_for(row, lat, lon, addr):
    """The row's city once it takes Google's spot and address. A city that came with an old pin far away belongs
    to that wrong place (Venice, CA rows once pinned in Italy kept "Venezia"): Google's town replaces it, when
    the old city is not in Google's address. Otherwise the city stays, since the export matches rows to posts by it
    (a row labelled "Arizona" answers posts that say Arizona)."""
    old, town = row["city"], town_in(addr)
    far = row["lat"] is not None and geocode.km(row["lat"], row["lon"], lat, lon) > MOVED_FAR_KM
    if far and town and geocode.normalize(old or "") not in geocode.normalize(addr):
        return town
    return old


def clean_addr(addr):
    """Google's address without a leading Plus Code ("WG6P+QP, 10347 Magnolia Ave, ..." -> "10347 Magnolia Ave, ...")."""
    return PLUS_CODE.sub("", addr or "") or None


def latest(path: str) -> dict:
    """{"<kind>:<place id>": choice}, the latest saved choice for each place."""
    p = Path(path)
    files = sorted(p.rglob("*.json")) if p.is_dir() else [p]
    latest = {}
    for f in files:
        doc = json.loads(f.read_text())
        body = doc["data"] if isinstance(doc.get("data"), dict) and "version" in doc else doc
        for key, c in body.items():
            if isinstance(c, dict) and (key not in latest or (c.get("at") or "") > (latest[key].get("at") or "")):
                latest[key] = c
    return latest


def choices(path: str) -> dict:
    """{"<kind>:<place id>": verdict}, the latest choice for each place."""
    return {k: c.get("v") or "" for k, c in latest(path).items()}


def spellings(path: str) -> dict:
    """{"<kind>:<place id>": the spelling Peter typed}, for the places he marked misspelled."""
    return {k: c["name"].strip() for k, c in latest(path).items()
            if (c.get("name") or "").strip() and c.get("v") in ("theirs", "name")}


def respelled(path, review: str, chosen: dict, spelled: dict) -> tuple:
    """Misspelled places: ([review row with the lookup's record, to apply as Google's], [review row whose spelling
    alone is corrected: no match under the new name, or no lookup yet])."""
    found = {}
    if path:
        for line in open(path):
            j = json.loads(line)
            if j.get("matched"):
                found[j["key"]] = j
    take, spell_only = [], []
    for r in map(json.loads, open(review)):
        k = f"{r['kind']}:{r['id']}"
        if chosen.get(k) != "name":
            continue
        if k in found:
            take.append(dict(r, theirs=found[k]["theirs"], snapshot=found[k]["snapshot"], spelling=spelled.get(k)))
        else:
            spell_only.append(dict(r, spelling=spelled.get(k)))
    return take, spell_only


def addresses(path: str) -> dict:
    """{"<kind>:<place id>": the address Peter typed}, for the places he gave an address."""
    return {k: c["addr"].strip() for k, c in latest(path).items() if c.get("v") == "addr" and (c.get("addr") or "").strip()}


def locate(name: str, addr: str, sleep: float = 1.1):
    """ArcGIS's answer for a typed address, as geocode.evaluate() shapes it, or None."""
    for i, query in enumerate((f"{name}, {addr}", addr)):
        if i:
            time.sleep(sleep)
        try:
            candidates = geocode.arcgis(query)
        except Exception:
            return None
        for cand in candidates:
            got = geocode.evaluate(cand, name)
            if got and (cand.get("attributes") or {}).get("Addr_type") in PLACED_TYPES:
                return got
    return None


def placed(review: str, typed: dict, sleep: float = 1.1) -> tuple:
    """([review row carrying the typed address's spot], [review rows whose address couldn't be placed])."""
    out, lost = [], []
    for r in map(json.loads, open(review)):
        addr = typed.get(f"{r['kind']}:{r['id']}")
        if not addr:
            continue
        got = locate(r["name"], addr, sleep)
        time.sleep(sleep)
        if not got:
            lost.append(dict(r, typed=addr))
            continue
        out.append(dict(r, theirs={"lat": got["lat"], "lon": got["lon"], "addr": addr, "id": None},
                        source=REVIEW_SOURCE, precision=got["precision"], query=f"review address: {addr}",
                        score=got.get("match_score")))
    return out, lost


def accepted(review: str, chosen: dict) -> list:
    rows = [json.loads(line) for line in open(review)]
    return [r for r in rows if chosen.get(f"{r['kind']}:{r['id']}") == "theirs"]


def keys_for(conn, place: dict) -> list:
    """The reels.db rows of one app place: by its name and city, else by its reels' mentions."""
    key = geocode.place_key(place["name"], place.get("city"))
    if conn.execute("SELECT 1 FROM places WHERE place_key = ?", (key,)).fetchone():
        return [key]
    codes = [c["sc"] for c in place.get("clips") or [] if c.get("sc")]
    if not codes:
        return []
    found = conn.execute(
        f"""SELECT DISTINCT m.restaurant_name, m.city
              FROM mentions m JOIN extractions e ON e.id = m.extraction_id JOIN posts p ON p.id = e.post_id
             WHERE p.shortcode IN ({",".join("?" * len(codes))})
               AND e.id = (SELECT MAX(id) FROM extractions WHERE post_id = e.post_id)""", codes).fetchall()
    name = geocode.normalize(place["name"])
    keys = {geocode.place_key(n or "", c) for n, c in found if geocode.normalize(n or "") == name}
    return sorted(k for k in keys if conn.execute("SELECT 1 FROM places WHERE place_key = ?", (k,)).fetchone())


SAME_SPOT_KM = 0.2


def plan(conn, rows: list, index: dict) -> tuple:
    """([(review row, place key)], [review rows with no reels.db row], [shared keys left alone]).

    One reels.db row can stand for several app places: a chain's no-city row ("mcdonald s|") carries reels
    from many cities. Such a row is changed only when every place that claims it took the same spot
    (within SAME_SPOT_KM); otherwise each branch would overwrite the last, so it is left alone and listed."""
    out, missing = [], []
    for r in rows:
        place = index.get(r["id"])
        keys = keys_for(conn, place) if place and r["theirs"].get("lat") is not None else []
        if keys and r.get("source") != REVIEW_SOURCE and place.get("lat") is not None and geocode.km(
                place["lat"], place["lon"], float(r["theirs"]["lat"]), float(r["theirs"]["lon"])) > FAR_KM:
            keys = []          # another branch, far from where the app has it: not this place's spot
        if not keys:
            missing.append(r)
        out += [(r, k) for k in keys]
    spots = {}
    for r, k in out:
        spots.setdefault(k, []).append((float(r["theirs"]["lat"]), float(r["theirs"]["lon"])))
    shared = {k for k, v in spots.items() if any(geocode.km(*v[0], *x) > SAME_SPOT_KM for x in v)}
    return [(r, k) for r, k in out if k not in shared], missing, sorted(shared)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="path to the SQLite file (no default)")
    ap.add_argument("review", nargs="?", help="pin_review.jsonl")
    ap.add_argument("index", nargs="?", help="the app's places index (places.idx)")
    ap.add_argument("decisions", nargs="?", help="the review page's choices: a JSON file or a folder of them")
    ap.add_argument("--respelled", help="respell.py's lookup of the misspelled places (JSONL)")
    ap.add_argument("--apply", action="store_true", help="write the changes (needs --backup)")
    ap.add_argument("--backup", help="JSON file to save the touched rows to before --apply")
    ap.add_argument("--restore", help="put back the rows saved in this JSON file, and nothing else")
    a = ap.parse_args()

    if a.restore:
        saved = json.load(open(a.restore))
        conn = sqlite3.connect(a.db)
        with conn:
            for row in saved["rows"]:
                cols = list(row)
                conn.execute(f"UPDATE places SET {', '.join(c + ' = ?' for c in cols)} WHERE place_key = ?",
                             [row[c] for c in cols] + [row["place_key"]])
        print(f"restored {len(saved['rows'])} rows from {a.restore}")
        return
    if not (a.review and a.index and a.decisions):
        ap.error("REVIEW, INDEX and DECISIONS are needed unless --restore")
    if a.apply and not a.backup:
        ap.error("--apply needs --backup FILE: every row it changes is saved there first")

    chosen, spelled = choices(a.decisions), spellings(a.decisions)
    data = json.load(open(a.index))
    index = {p["id"]: p for p in (data if isinstance(data, list) else data.values())}
    rows = [dict(r, spelling=spelled.get(f"{r['kind']}:{r['id']}")) for r in accepted(a.review, chosen)]
    fixed, lost = placed(a.review, addresses(a.decisions))
    rows += fixed
    retaken, spell_only = respelled(a.respelled, a.review, chosen, spelled)
    rows += retaken
    tally = {}
    for v in chosen.values():
        tally[v or "undone"] = tally.get(v or "undone", 0) + 1
    print(f"choices: {tally or 'none yet'}")

    ro = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    changes, missing, shared = plan(ro, rows, index)
    print(f"Google's record taken for {len(rows) - len(fixed)} places, a typed address for {len(fixed)} "
          f"({len(lost)} typed addresses not found): {len(set(k for _, k in changes))} reels.db rows to change, "
          f"{len(missing)} places with no row to change, {len(shared)} rows shared by places with different spots (left alone)")
    for r, key in changes:
        old = ro.execute("SELECT lat, lon, street_address FROM places WHERE place_key = ?", (key,)).fetchone()
        was = f"{old['lat']:.5f},{old['lon']:.5f}" if old["lat"] is not None else "no pin"
        print(f"  {'typed address' if r.get('source') == REVIEW_SOURCE else r['kind']:<14} {key:<45} {was:<22} -> {r['theirs']['lat']:.5f},{r['theirs']['lon']:.5f}  "
              f"{r['theirs'].get('addr') or ''}" + (f"  named {r['spelling']!r}" if r.get('spelling') else ''))
    for r in missing:
        print(f"  no row        {r['id']}")
    for key in shared:
        print(f"  shared row    {key}")
    for r in lost:
        print(f"  not found     {r['id']}: {r['typed']!r}")
    spell_keys = []
    for r in spell_only:
        place = index.get(r["id"])
        for key in (keys_for(ro, place) if place else []):
            spell_keys.append((r, key))
            print(f"  spelling only {key:<45} named {r['spelling']!r} (nothing found under it)")
    ro.close()
    if not a.apply:
        print("\ndry run: nothing written. Add --apply --backup FILE to write these rows.")
        return

    os.environ["REELS_DB"] = a.db
    conn = db.connect()                 # brings an older file up to the schema the write needs (name_source, v17)
    keys = list(dict.fromkeys([k for _, k in changes] + [k for _, k in spell_keys]))
    saved = [dict(conn.execute("SELECT * FROM places WHERE place_key = ?", (k,)).fetchone()) for k in keys]
    with open(a.backup, "w") as f:
        json.dump({"db": a.db, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "rows": saved}, f, ensure_ascii=False, indent=1)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn:
        for r, key in changes:
            t = r["theirs"]
            conn.execute(
                """UPDATE places SET lat = ?, lon = ?, street_address = ?, precision = ?, source = ?,
                          match_score = ?, flag = NULL, query = ?, resolved_at = ?,
                          tel = NULL, web = NULL, contact_name = NULL, contacts_at = NULL,
                          display_name = COALESCE(?, display_name), city = ?,
                          name_source = CASE WHEN ? IS NULL THEN name_source ELSE 'review' END
                    WHERE place_key = ?""",
                (float(t["lat"]), float(t["lon"]), clean_addr(t.get("addr")), r.get("precision", "poi"), r.get("source", SOURCE),
                 r.get("score"), r.get("query") or f"{SOURCE} {r['snapshot']} {t.get('id') or ''}".strip(), now,
                 r.get("spelling"), city_for(conn.execute("SELECT city, lat, lon FROM places WHERE place_key = ?", (key,)).fetchone(),
                                            float(t["lat"]), float(t["lon"]), clean_addr(t.get("addr"))),
                 r.get("spelling"), key))
        for r, key in spell_keys:
            conn.execute("UPDATE places SET display_name = ?, name_source = 'review' WHERE place_key = ?",
                         (r["spelling"], key))
    print(f"\nwrote {len(keys)} rows; the old rows are in {a.backup}. "
          f"Undo: python apply_pin_review.py {a.db} --restore {a.backup}")


if __name__ == "__main__":
    main()

"""One-time repair for places geocoded against a bare-city anchor.

Before the fix in ingest/geocode.py, every answer was checked against the
city name alone ("San Jose" is San José, Costa Rica; "Venice" is Venice,
Italy; "Cambridge" and "Vancouver" are in England and British Columbia), so:

  wrong-country rows  a same-named place abroad passed the check and was
                      kept: a California restaurant pinned in Costa Rica.
  refused rows        the real match, in the state the video named, was
                      refused for being 60 km from the wrong anchor, and
                      the place was left unresolved.

Only places whose location text names a state or country, or whose city
name the corpus agrees on (geocode.region_hints: "San Jose" is California in
every text that says), can be affected; for the rest the fixed code asks the
same bare anchor as before. For each distinct city and region the script asks
ArcGIS for the anchor the fixed code uses and the bare one the old code used
(one anonymous call each, --sleep apart, nothing else). Where the two are
within RADIUS_KM of each other the check never changed and the row is left
alone. Where they are not:

  a resolved row whose pin is more than RADIUS_KM from the fixed anchor is a
  wrong-country row. It is reset to unresolved: its pin, address, matched
  name, score, flag and query are cleared, and so are tel, web and the
  contact lookup, which were made for the wrong business.
  an unresolved row was refused against the wrong anchor: its resolved_at is
  cleared.

Either way `ingest geocode` picks the row up again on its next run and
resolves it with the fixed code. This script geocodes nothing itself.

  python fix_anchor_rows.py DB                          dry run (the default): reads, writes nothing
  python fix_anchor_rows.py DB --cities "San Jose,Venice"   the same, for those city names only
  python fix_anchor_rows.py DB --apply --backup F.json  saves every row it touches to F.json, then resets them
  python fix_anchor_rows.py DB --restore F.json         puts those rows back exactly as they were

DB is a path, required: there is no default, so it never lands on reels.db
by accident. A dry run opens it read-only.
"""

import argparse
import json
import sqlite3
import sys
import time

from ingest import geocode
from ingest.db import places_to_geocode

RESET_COLUMNS = ("display_name", "street_address", "lat", "lon", "precision", "source",
                 "match_score", "flag", "query", "resolved_at",
                 "tel", "web", "contact_name", "contacts_at")


def candidates(conn, cities=None, skip=()):
    """Every place row whose longest location text names a state or country,
    or whose city has a corpus hint: [(row, city, location_text, hint)]. The
    city is the one the videos named (the row's own city column holds the
    geocoder's, "Pozos" for a San Jose place). cities: only these city
    names; skip: these place keys."""
    places = places_to_geocode(conn, redo=True)
    hints = geocode.region_hints(places)
    said = {p["place_key"]: (p["city"], p["loc"]) for p in places}
    out = []
    for r in conn.execute("SELECT * FROM places WHERE resolved_at IS NOT NULL ORDER BY place_key"):
        city, text = said.get(r["place_key"], (None, None))
        hint = hints.get(geocode.normalize(city or ""))
        if (city and (geocode.region_of(text) != (None, None) or hint) and r["place_key"] not in skip
                and (not cities or geocode.normalize(city) in cities)):
            out.append((r, city, text, hint))
    return out


def plan(conn, sleep: float, cities=None, skip=()):
    """[(kind, row, location_text, km)] for the rows the fix changes."""
    cache, out = {}, []
    todo = candidates(conn, cities, skip)
    asks = {(geocode.normalize(c), geocode.region_of(t) if geocode.region_of(t) != (None, None) else h)
            for _, c, t, h in todo}
    print(f"{len(todo)} geocoded places name a state or country; "
          f"{len(asks)} distinct city and region pairs to anchor", file=sys.stderr)

    def anchor(city, text, hint=None):
        before = len(cache)
        got = geocode.city_anchor(city, cache, text, hint)
        if len(cache) > before:
            time.sleep(sleep)
        return got

    for r, city, text, hint in todo:
        fixed = anchor(city, text, hint)
        bare = fixed and anchor(city, None)
        # only where the fix moves the anchor: elsewhere the old check was the new one
        if not (fixed and bare) or geocode.km(fixed[0], fixed[1], bare[0], bare[1]) <= geocode.RADIUS_KM:
            continue
        if r["lat"] is not None:
            d = geocode.km(fixed[0], fixed[1], r["lat"], r["lon"])
            if d > geocode.RADIUS_KM:
                out.append(("wrong-country", r, text, d))
        else:
            out.append(("refused", r, text, geocode.km(fixed[0], fixed[1], bare[0], bare[1])))
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="path to the SQLite file (no default)")
    ap.add_argument("--apply", action="store_true", help="write the changes (needs --backup)")
    ap.add_argument("--backup", help="JSON file to save the touched rows to before --apply")
    ap.add_argument("--restore", help="put back the rows saved in this JSON file, and nothing else")
    ap.add_argument("--sleep", type=float, default=1.1, help="seconds between ArcGIS calls (default: %(default)s)")
    ap.add_argument("--cities", help="only these city names, comma-separated (\"San Jose,Venice\"); default every city")
    ap.add_argument("--skip", default="", help="place keys to leave alone, comma-separated (\"mott 32|vancouver\")")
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
    if a.apply and not a.backup:
        ap.error("--apply needs --backup FILE: every row it changes is saved there first")

    ro = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    cities = {geocode.normalize(c) for c in a.cities.split(",")} if a.cities else None
    changes = plan(ro, a.sleep, cities, {k.strip() for k in a.skip.split(",") if k.strip()})
    for kind in ("wrong-country", "refused"):
        rows = [c for c in changes if c[0] == kind]
        print(f"\n{kind}: {len(rows)}")
        for _, r, text, d in sorted(rows, key=lambda c: c[1]["place_key"]):
            pin = f"{r['lat']:.4f},{r['lon']:.4f}" if r["lat"] is not None else "no pin"
            print(f"  {r['place_key']:<45} {pin:<20} {d:6.0f} km  | {text}")
    ro.close()
    if not a.apply:
        print("\ndry run: nothing written. Add --apply --backup FILE to reset these rows.")
        return

    conn = sqlite3.connect(a.db)
    conn.row_factory = sqlite3.Row
    keys = [r["place_key"] for _, r, _, _ in changes]
    saved = [dict(conn.execute("SELECT * FROM places WHERE place_key = ?", (k,)).fetchone()) for k in keys]
    with open(a.backup, "w") as f:
        json.dump({"db": a.db, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "rows": saved}, f, ensure_ascii=False, indent=1)
    with conn:
        for kind, r, _, _ in changes:
            cols = RESET_COLUMNS if kind == "wrong-country" else ("resolved_at",)
            conn.execute(f"UPDATE places SET {', '.join(c + ' = NULL' for c in cols)} WHERE place_key = ?",
                         (r["place_key"],))
    print(f"\nreset {len(changes)} rows; the old rows are in {a.backup}. Next: REELS_DB={a.db} ingest geocode")


if __name__ == "__main__":
    main()

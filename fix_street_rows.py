"""One-time repair for places pinned on a street named like the place.

Before the fix in ingest/geocode.py, a bare street (ArcGIS StreetName or
StreetInt) was taken as a "street" match whatever was asked. Asked "Twice
Matcha, Sacramento", ArcGIS answered Match Ct, and the place was pinned on it;
so were Kalbi Social Club on Social Ct, Komal on Komar Dr in Tarzana and
Prince Street Pizza on Prince St in Flushing. The site took these as exact
pins.

A row is one of these when it is a "street" match from ArcGIS whose address
has no house number and whose query had none either: build_queries() puts the
post's own street in a query only when it has a number, so such a query was
the name and the city alone. Those rows are reset to unresolved: pin,
address, matched name, score, flag and query, and tel, web and the contact
lookup, which were made for the street. `ingest geocode` picks them up again
on its next run and resolves them with the fixed code. This script asks
nothing of ArcGIS.

  python fix_street_rows.py DB                          dry run (the default): reads, writes nothing
  python fix_street_rows.py DB --apply --backup F.json  saves every row it touches to F.json, then resets them
  python fix_street_rows.py DB --restore F.json         puts those rows back exactly as they were

DB is a path, required: there is no default, so it never lands on reels.db
by accident. A dry run opens it read-only.
"""
import argparse
import json
import re
import sqlite3
import time

from fix_anchor_rows import RESET_COLUMNS
from ingest import geocode


def bare_street_rows(conn) -> list:
    """The rows pinned on a street the query never named."""
    return [r for r in conn.execute(
                "SELECT * FROM places WHERE precision = 'street' AND source = 'arcgis' ORDER BY place_key")
            if not re.match(r"\s*\d", r["street_address"] or "") and not geocode.has_street_number(r["query"])]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="path to the SQLite file (no default)")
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
    if a.apply and not a.backup:
        ap.error("--apply needs --backup FILE: every row it changes is saved there first")

    ro = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    rows = bare_street_rows(ro)
    print(f"pinned on a street the query never named: {len(rows)}")
    for r in rows:
        print(f"  {r['place_key']:<45} {r['street_address']:<50} | {r['query']}")
    ro.close()
    if not a.apply:
        print("\ndry run: nothing written. Add --apply --backup FILE to reset these rows.")
        return

    conn = sqlite3.connect(a.db)
    conn.row_factory = sqlite3.Row
    saved = [dict(r) for r in rows]
    with open(a.backup, "w") as f:
        json.dump({"db": a.db, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "rows": saved}, f, ensure_ascii=False, indent=1)
    with conn:
        for r in rows:
            conn.execute(f"UPDATE places SET {', '.join(c + ' = NULL' for c in RESET_COLUMNS)} WHERE place_key = ?",
                         (r["place_key"],))
    print(f"\nreset {len(rows)} rows; the old rows are in {a.backup}. Next: REELS_DB={a.db} ingest geocode")


if __name__ == "__main__":
    main()

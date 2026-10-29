"""apply_pin_review.py: Peter's "use Google's" choices from the review page move the pin
and address in reels.db; "keep ours", "skip" and an undone choice change nothing.
Run with: python test_apply_pin_review.py"""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import apply_pin_review as apr
from ingest import db

AT = "2026-10-29T00:00:00Z"


def review_row(kind, pid, lat, lon, addr, snap="sd_test"):
    return {"kind": kind, "id": pid, "snapshot": snap, "name": pid,
            "theirs": {"name": pid, "addr": addr, "lat": lat, "lon": lon, "id": f"ChIJ{pid}"}}


def add_reel(conn, sc, name, city):
    pid = db.upsert_post(conn, url=f"https://www.instagram.com/reel/{sc}/", shortcode=sc,
                         reviewer_handle="eater", status="ok", raw_metadata="{}")
    eid = conn.execute("INSERT INTO extractions (post_id, content_type) VALUES (?, 'restaurant_review')",
                       (pid,)).lastrowid
    conn.execute("INSERT INTO mentions (extraction_id, restaurant_name, city, mention_type) VALUES (?, ?, ?, 'dedicated')",
                 (eid, name, city))
    conn.commit()


def setup(tmp):
    path = os.environ["REELS_DB"] = os.path.join(tmp, "r.db")
    conn = db.connect()
    # a city pin; a wrong street pin (with a phone found there); one kept; one under another city spelling
    db.save_place(conn, "lille bakery|seattle", "Lille Bakery", "Seattle", {"flag": "LOW_SCORE", "precision": "none"}, AT)
    db.save_place(conn, "komal|los angeles", "Komal", "Los Angeles",
                  {"lat": 34.1622, "lon": -118.5516, "street_address": "Komar Dr, Tarzana, California, 91356",
                   "precision": "street", "source": "arcgis", "query": "Komal, Los Angeles"}, AT)
    db.save_contacts(conn, "komal|los angeles", {"tel": "+18185550100", "web": "https://example.com"}, AT)
    db.save_place(conn, "in n out|los angeles", "In-N-Out", "Los Angeles", {"flag": "AMBIGUOUS", "precision": "none"}, AT)
    db.save_place(conn, "sun tea|montebello", "Sun Tea", "Montebello", {"flag": "NOT_FOUND", "precision": "none"}, AT)
    add_reel(conn, "SC1", "Sun Tea", "Montebello")
    conn.close()
    index = [{"id": "lille-bakery-seattle", "name": "Lille Bakery", "city": "Seattle", "clips": [], "lat": 47.61, "lon": -122.33},
             {"id": "komal-los-angeles", "name": "Komal", "city": "Los Angeles", "clips": [], "lat": 34.16, "lon": -118.55},
             {"id": "in-n-out-los-angeles", "name": "In-N-Out", "city": "Los Angeles", "clips": [], "lat": 34.05, "lon": -118.25},
             {"id": "sun-tea-la", "name": "Sun Tea", "city": "LA", "clips": [{"sc": "SC1"}], "lat": 34.02, "lon": -118.11}]
    rows = [review_row("city_pin", "lille-bakery-seattle", 47.6681, -122.3866, "7708 Seaview Ave NW, Seattle, WA 98117, United States"),
            review_row("far_same_name", "komal-los-angeles", 34.0459, -118.2559, "1000 S Grand Ave, Los Angeles, CA 90015, United States"),
            review_row("city_pin", "in-n-out-los-angeles", 34.0983, -118.3417, "7009 Sunset Blvd, Hollywood, CA 90028, United States"),
            review_row("city_pin", "sun-tea-la", 34.0165, -118.1137, "2408 W Beverly Blvd, Montebello, CA 90640, United States")]
    Path(tmp, "review.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    Path(tmp, "index.json").write_text(json.dumps(index))
    # two bucket documents as the page saves them; Komal was kept, then changed to Google's
    dec = Path(tmp, "decisions")
    dec.mkdir()
    (dec / "b01.json").write_text(json.dumps({"id": "b01", "version": 3, "data": {
        "city_pin:lille-bakery-seattle": {"v": "theirs", "at": "2026-10-29T18:00:00Z"},
        "far_same_name:komal-los-angeles": {"v": "ours", "at": "2026-10-29T18:01:00Z"},
        "city_pin:in-n-out-los-angeles": {"v": "ours", "at": "2026-10-29T18:02:00Z"}}}))
    (dec / "b02.json").write_text(json.dumps({
        "far_same_name:komal-los-angeles": {"v": "theirs", "at": "2026-10-29T18:05:00Z"},
        "city_pin:sun-tea-la": {"v": "theirs", "at": "2026-10-29T18:06:00Z"},
        "city_pin:not-in-index": {"v": "", "at": "2026-10-29T18:07:00Z"},
        "city_pin:in-n-out-los-angeles": {"v": "multi", "at": "2026-10-29T18:08:00Z"}}))
    return path, [str(Path(tmp, f)) for f in ("review.jsonl", "index.json", "decisions")]


def run(*argv):
    old = sys.argv
    sys.argv = ["apply_pin_review.py", *argv]
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            apr.main()
        return out.getvalue()
    finally:
        sys.argv = old


def rows(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    got = {r["place_key"]: dict(r) for r in conn.execute("SELECT * FROM places")}
    conn.close()
    return got


def test_choices_take_the_latest() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _, (_, _, dec) = setup(tmp)
        got = apr.choices(dec)
        assert got["far_same_name:komal-los-angeles"] == "theirs", got
        assert got["city_pin:in-n-out-los-angeles"] == "multi" and got["city_pin:not-in-index"] == "", got


def test_dry_run_writes_nothing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path, args = setup(tmp)
        before = rows(path)
        out = run(path, *args)
        assert "3 reels.db rows to change" in out and "dry run" in out, out
        assert rows(path) == before


def test_apply_moves_only_the_chosen_and_restore_puts_them_back() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path, args = setup(tmp)
        before = rows(path)
        backup = os.path.join(tmp, "backup.json")
        run(path, *args, "--apply", "--backup", backup)
        after = rows(path)
        lille, komal, sun = after["lille bakery|seattle"], after["komal|los angeles"], after["sun tea|montebello"]
        assert (lille["lat"], lille["lon"], lille["precision"], lille["source"]) == (47.6681, -122.3866, "poi", apr.SOURCE), lille
        assert lille["street_address"].startswith("7708 Seaview Ave NW") and lille["query"] == f"{apr.SOURCE} sd_test ChIJlille-bakery-seattle", lille
        assert komal["lat"] == 34.0459 and komal["flag"] is None, komal
        assert komal["tel"] is None and komal["web"] is None and komal["contacts_at"] is None, "the old pin's contacts go"
        assert sun["lat"] == 34.0165, "found through its reel: the index spells the city LA"
        assert after["in n out|los angeles"] == before["in n out|los angeles"], "multiple locations: no one pin"
        assert len(json.load(open(backup))["rows"]) == 3
        run(path, "--restore", backup)
        assert rows(path) == before


def test_a_row_two_places_share_is_left_alone() -> None:
    # a chain's no-city row carries reels from two cities; each city's review took a different branch
    with tempfile.TemporaryDirectory() as tmp:
        path, args = setup(tmp)
        conn = db.connect()
        db.save_place(conn, "kfc|", "KFC", None, {"flag": "AMBIGUOUS", "precision": "none"}, AT)
        add_reel(conn, "K1", "KFC", None)
        add_reel(conn, "K2", "KFC", None)
        conn.close()
        index = json.loads(Path(args[1]).read_text()) + [
            {"id": "kfc-london", "name": "KFC", "city": "London", "clips": [{"sc": "K1"}]},
            {"id": "kfc-bangkok", "name": "KFC", "city": "Bangkok", "clips": [{"sc": "K2"}]}]
        Path(args[1]).write_text(json.dumps(index))
        with open(args[0], "a") as f:
            f.write(json.dumps(review_row("city_pin", "kfc-london", 51.5, -0.12, "1 Oxford St, London")) + "\n")
            f.write(json.dumps(review_row("city_pin", "kfc-bangkok", 13.75, 100.5, "1 Sukhumvit Rd, Bangkok")) + "\n")
        Path(args[2], "b03.json").write_text(json.dumps({
            "city_pin:kfc-london": {"v": "theirs", "at": "2026-10-29T19:00:00Z"},
            "city_pin:kfc-bangkok": {"v": "theirs", "at": "2026-10-29T19:00:00Z"}}))
        before = rows(path)["kfc|"]
        out = run(path, *args, "--apply", "--backup", os.path.join(tmp, "b.json"))
        assert "shared row    kfc|" in out, out
        assert rows(path)["kfc|"] == before, "two branches, one row: neither branch's spot is written"


def test_a_misspelled_name_is_corrected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path, args = setup(tmp)
        Path(args[2], "b04.json").write_text(json.dumps({
            "city_pin:lille-bakery-seattle": {"v": "theirs", "name": "Lille Bakery & Cafe", "at": "2026-10-29T19:30:00Z"}}))
        run(path, *args, "--apply", "--backup", os.path.join(tmp, "b.json"))
        got = rows(path)
        assert got["lille bakery|seattle"]["display_name"] == "Lille Bakery & Cafe", got["lille bakery|seattle"]
        assert got["lille bakery|seattle"]["name_source"] == "review", got["lille bakery|seattle"]
        assert got["komal|los angeles"]["display_name"] is None, "no spelling, no change"
        assert got["komal|los angeles"]["name_source"] is None
        from ingest import cli
        conn = db.connect()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cli.cmd_export_places(conn)
        lines = [l.split("\t") for l in out.getvalue().splitlines()]
        col = lines[0].index("name_by")
        assert [l[col] for l in lines[1:] if l[0] == "lille bakery"] == ["review"], "export-places says the name was reviewed"


def test_a_typed_address_is_looked_up_and_pinned() -> None:
    from ingest import geocode
    answers = {"1000 S Grand Ave, Los Angeles, CA": [{"score": 98.0, "location": {"x": -118.2601, "y": 34.0412},
               "attributes": {"Addr_type": "PointAddress", "Match_addr": "1000 S Grand Ave, Los Angeles, California, 90015",
                              "Place_addr": "1000 S Grand Ave, Los Angeles, California, 90015", "City": "Los Angeles"}}],
               "Nowhere Rd": [{"score": 90.0, "location": {"x": -122.3, "y": 47.6},
               "attributes": {"Addr_type": "StreetName", "Match_addr": "Nowhere Rd, Seattle", "City": "Seattle"}}]}
    real, nap = geocode.arcgis, apr.time.sleep
    geocode.arcgis = lambda q, timeout=25, country=None, max_locations=3, near=None: answers.get(q, [])
    apr.time.sleep = lambda s: None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path, args = setup(tmp)
            Path(args[2], "b05.json").write_text(json.dumps({
                "far_same_name:komal-los-angeles": {"v": "addr", "addr": "1000 S Grand Ave, Los Angeles, CA", "at": "2026-10-29T20:00:00Z"},
                "city_pin:lille-bakery-seattle": {"v": "addr", "addr": "Nowhere Rd", "at": "2026-10-29T20:00:00Z"}}))
            out = run(path, *args, "--apply", "--backup", os.path.join(tmp, "b.json"))
            komal = rows(path)["komal|los angeles"]
            assert (komal["lat"], komal["lon"], komal["source"], komal["precision"]) == (34.0412, -118.2601, "review", "rooftop"), komal
            assert komal["street_address"] == "1000 S Grand Ave, Los Angeles, CA" and komal["tel"] is None, komal
            assert "not found     lille-bakery-seattle" in out, "a bare street is not a place: listed, skipped"
            assert rows(path)["lille bakery|seattle"]["lat"] is None
    finally:
        geocode.arcgis, apr.time.sleep = real, nap


def test_a_far_branch_is_not_taken_and_plus_codes_go() -> None:
    assert apr.clean_addr("WG6P+QP, 10347 Magnolia Ave, Riverside, CA") == "10347 Magnolia Ave, Riverside, CA"
    assert apr.clean_addr("PGQX+J5V CRC Tower, Witthayu Rd, Bangkok") == "CRC Tower, Witthayu Rd, Bangkok"
    assert apr.clean_addr("1 Main St, Seattle") == "1 Main St, Seattle"
    with tempfile.TemporaryDirectory() as tmp:
        path, args = setup(tmp)
        index = json.loads(Path(args[1]).read_text())
        for p in index:
            p.update(lat=47.61, lon=-122.33) if p["id"] == "lille-bakery-seattle" else p.update(lat=34.05, lon=-118.25)
        index[0]["lat"], index[0]["lon"] = 40.7, -74.0      # the app has Lille Bakery in New York: Google's Seattle spot is far
        Path(args[1]).write_text(json.dumps(index))
        before = rows(path)["lille bakery|seattle"]
        out = run(path, *args)
        assert "no row        lille-bakery-seattle" in out, out
        run(path, *args, "--apply", "--backup", os.path.join(tmp, "b.json"))
        assert rows(path)["lille bakery|seattle"] == before


def test_the_city_follows_googles_address() -> None:
    italy = {"city": "Venezia", "lat": 45.44, "lon": 12.33}
    assert apr.city_for(italy, 33.99, -118.47, "23 Windward Ave, Venice, CA 90291, United States") == "Venice"
    near = {"city": "Arizona", "lat": 33.42, "lon": -111.94}
    assert apr.city_for(near, 33.41, -111.92, "1310 E Broadway Rd #103, Tempe, AZ 85282, United States") == "Arizona", \
        "a city the posts use stays: the export matches rows to posts by it"
    unpinned = {"city": "Venezia", "lat": None, "lon": None}
    assert apr.city_for(unpinned, 33.99, -118.47, "23 Windward Ave, Venice, CA 90291, United States") == "Venezia"


def test_a_misspelled_place_takes_the_lookup_under_its_new_name() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path, args = setup(tmp)
        Path(args[2], "b06.json").write_text(json.dumps({
            "far_same_name:komal-los-angeles": {"v": "name", "name": "Komal Indian", "at": "2026-10-29T21:00:00Z"},
            "city_pin:in-n-out-los-angeles": {"v": "name", "name": "In-N-Out Burger", "at": "2026-10-29T21:00:00Z"}}))
        looked = Path(tmp, "respelled.jsonl")
        looked.write_text(json.dumps({"key": "far_same_name:komal-los-angeles", "name": "Komal Indian", "snapshot": "sd_re",
                                      "matched": True, "theirs": {"name": "Komal Indian", "lat": 34.05, "lon": -118.26,
                                      "addr": "1000 S Grand Ave, Los Angeles, CA 90015, United States", "id": "ChIJk"}}) + "\n"
                          + json.dumps({"key": "city_pin:in-n-out-los-angeles", "name": "In-N-Out Burger",
                                        "snapshot": "sd_re", "matched": False}) + "\n")
        before = rows(path)["in n out|los angeles"]
        run(path, *args, "--respelled", str(looked), "--apply", "--backup", os.path.join(tmp, "b.json"))
        got = rows(path)
        komal = got["komal|los angeles"]
        assert (komal["lat"], komal["display_name"], komal["name_source"]) == (34.05, "Komal Indian", "review"), komal
        assert komal["query"] == "brightdata:google_maps sd_re ChIJk", komal
        inno = got["in n out|los angeles"]
        assert inno["display_name"] == "In-N-Out Burger" and inno["name_source"] == "review", inno
        assert (inno["lat"], inno["precision"]) == (before["lat"], before["precision"]), "nothing found: the pin stays"


def test_apply_needs_a_backup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path, args = setup(tmp)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                run(path, *args, "--apply")
        except SystemExit as e:
            assert e.code == 2
        else:
            raise AssertionError("--apply without --backup ran")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("apply-pin-review checks passed")

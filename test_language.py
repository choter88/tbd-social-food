"""Checks for the language layer: whisper detects the spoken language instead
of forcing English, extraction keeps the creator's own words and adds
English alongside, and the database stores both.

Run with: python test_language.py  (no API keys, network or whisper needed)
"""

import os
import sqlite3
import tempfile
from pathlib import Path

from ingest import db, extract, transcribe


def test_whisper_detects_language() -> None:
    args = transcribe.whisper_args(Path("x.wav"), Path("x"))
    # whisper-cli's default is English: a Japanese song came back as English
    # "lyrics" and was stored as if the creator had said them (2026-10-01)
    assert args[args.index("-l") + 1] == "auto", args
    os.environ["WHISPER_LANGUAGE"] = "es"
    try:
        args = transcribe.whisper_args(Path("x.wav"), Path("x"))
        assert args[args.index("-l") + 1] == "es"
    finally:
        del os.environ["WHISPER_LANGUAGE"]
    assert transcribe.whisper_language({"result": {"language": "ja"}}) == "ja"
    assert transcribe.whisper_language({"transcription": []}) is None
    assert transcribe.whisper_language({}) is None


def test_a_letter_split_by_whisper_costs_one_letter() -> None:
    """whisper.cpp can end a segment partway through a multi-byte letter
    (Thai, Korean). That used to fail the reel's whole transcript."""
    import stat
    import sys
    # the bytes whisper wrote for Dd1Fh28B1JQ: two bytes of a three-byte
    # Thai letter, then the next segment starts on a whole one
    bad = b"\xe0\xb8\xb2\xe0\xb9\x80\xe0\xb8"
    doc = (b'{"result": {"language": "th"}, "transcription": ['
           b'{"offsets": {"from": 0, "to": 1000}, "text": "' + bad + b'"},'
           b'{"offsets": {"from": 1000, "to": 2000}, "text": "\xe0\xb8\xaa\xe0\xb9\x88"}]}')
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "doc.json").write_bytes(doc)
        fake = tmp / "whisper-cli"   # writes -of <base>.json and prints it raw, as -np does
        fake.write_text(f"""#!{sys.executable}
import sys, shutil
base = sys.argv[sys.argv.index("-of") + 1]
shutil.copy({str(tmp / "doc.json")!r}, base + ".json")
sys.stdout.buffer.write({bad!r})
""")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        (tmp / "model.bin").write_bytes(b"")
        saved = os.environ.get("PATH"), os.environ.get("WHISPER_MODEL")
        os.environ["PATH"] = f"{tmp}:{saved[0]}"
        os.environ["WHISPER_MODEL"] = str(tmp / "model.bin")
        try:
            text, engine, segs, lang = transcribe.transcribe(tmp / "x.wav")
        finally:
            os.environ["PATH"] = saved[0]
            if saved[1] is None:
                del os.environ["WHISPER_MODEL"]
            else:
                os.environ["WHISPER_MODEL"] = saved[1]
        assert lang == "th" and len(segs) == 2, (lang, segs)
        assert segs[0][2] == "\u0e32\u0e40\ufffd" and segs[1][2] == "\u0e2a\u0e48", segs
        assert not (tmp / "x.json").exists()   # cleaned up, not left beside the video


def test_user_text_names_the_language() -> None:
    t = extract.user_text("cap", "今日は", "ja")
    assert "SPOKEN LANGUAGE: ja" in t and "CAPTION:\ncap" in t and "TRANSCRIPT:\n今日は" in t
    # unknown language: the block reads exactly as it always has
    assert extract.user_text("cap", "tr", None) == "CAPTION:\ncap\n\nTRANSCRIPT:\ntr"


def test_native_quotes_survive_with_english_alongside() -> None:
    tr = "このラーメンは本当に最高です。また来たい。"
    d = extract.normalize({"mentions": [{
        "restaurant_name": "Menya Inoichi", "restaurant_name_native": "麺屋 猪一",
        "location_source": "video", "city": "Kyoto", "confidence": 0.9,
        "cuisine": "Japanese",
        "notable_quote": "このラーメンは本当に最高です。",
        "notable_quote_en": "This ramen is truly the best.",
        "overall_verdict": "また来たい。", "overall_verdict_en": "I want to come back.",
        "items": [
            {"item": "ラーメン", "item_en": "ramen", "stance": "must_order",
             "verbatim_quote": "このラーメンは本当に最高です。",
             "verbatim_quote_en": "This ramen is truly the best.",
             "evidence": [{"span": "本当に最高", "marker": "superlative"}]},
            # a paraphrase in the source language is still a paraphrase
            {"item": "餃子", "item_en": "gyoza", "stance": "recommended",
             "verbatim_quote": "餃子も美味しかった", "verbatim_quote_en": "The gyoza was good too",
             "evidence": []},
        ]}], "honesty_score": 0.8}, None, tr)
    m = d["mentions"][0]
    assert m["restaurant_name_native"] == "麺屋 猪一" and m["cuisine"] == "Japanese"
    assert m["notable_quote_en"] == "This ramen is truly the best."
    assert [i["item_en"] for i in m["items"]] == ["ramen"]
    assert m["items"][0]["verbatim_quote_en"] == "This ramen is truly the best."


def test_translation_follows_its_quote() -> None:
    d = extract.normalize({"mentions": [{
        "restaurant_name": "Bar Luce", "location_source": "none", "confidence": 0.5,
        # dropped as a paraphrase: its translation must go with it
        "notable_quote": "un posto magico", "notable_quote_en": "a magical place",
        # an "English translation" of English is no translation
        "overall_verdict": "Best pizza in town", "overall_verdict_en": "Best pizza in town",
        "items": [{"item": "Pizza", "item_en": "pizza", "stance": "mentioned",
                   "verbatim_quote": "Best pizza in town",
                   "verbatim_quote_en": " Best pizza in town ", "evidence": []}],
    }], "honesty_score": 0.5}, "Best pizza in town", None)
    m = d["mentions"][0]
    assert m["notable_quote"] is None and m["notable_quote_en"] is None
    assert m["overall_verdict_en"] is None
    assert m["items"][0]["verbatim_quote_en"] is None


def test_schema_asks_for_the_english_layer() -> None:
    ms, it = extract.MENTION_SCHEMA, extract.ITEM_SCHEMA
    for f in ("restaurant_name_native", "cuisine", "notable_quote_en", "overall_verdict_en"):
        assert f in ms["properties"] and f in ms["required"], f
    for f in ("item_en", "verbatim_quote_en"):
        assert f in it["properties"] and f in it["required"], f


def test_schema_fits_the_api_union_limit() -> None:
    # the API rejects a structured-output schema with more than 16 nullable
    # (union-typed) parameters; the language layer first took it to 18
    def unions(x):
        if isinstance(x, dict):
            return (isinstance(x.get("type"), list) or "anyOf" in x) + sum(
                unions(v) for v in x.values())
        return sum(unions(v) for v in x) if isinstance(x, list) else 0
    assert unions(extract.SCHEMA) <= 16, unions(extract.SCHEMA)


def test_empty_means_none() -> None:
    d = extract.normalize({"mentions": [{
        "restaurant_name": "Joe's", "restaurant_name_native": "", "cuisine": " ",
        "location_source": "none", "confidence": 0.5, "notable_quote_en": "",
        "overall_verdict_en": "",
        "items": [{"item": None, "item_en": "", "verbatim_quote_en": "",
                   "stance": "mentioned", "verbatim_quote": None, "evidence": []}],
    }], "honesty_score": 0.5})
    m = d["mentions"][0]
    assert m["restaurant_name_native"] is None and m["cuisine"] is None
    assert m["items"][0]["item_en"] is None and m["items"][0]["verbatim_quote_en"] is None


def test_a_name_with_no_latin_letters_never_becomes_a_place_key() -> None:
    from ingest.geocode import place_key
    assert place_key("麺屋 猪一", "Tokyo") == "|tokyo"   # why: every such name collides
    d = extract.normalize({"mentions": [{
        "restaurant_name": "麺屋 猪一", "restaurant_name_native": "", "name_source": "video",
        "location_source": "video", "city": "Tokyo", "confidence": 0.9, "items": [],
    }], "honesty_score": 0.5})
    m = d["mentions"][0]
    assert m["restaurant_name"] is None and m["restaurant_name_native"] == "麺屋 猪一"
    assert m["name_source"] == "none"
    # a Latin name with accents or digits is fine
    d = extract.normalize({"mentions": [{"restaurant_name": "Café 1886",
                                         "location_source": "none", "confidence": 1}],
                           "honesty_score": 1})
    assert d["mentions"][0]["restaurant_name"] == "Café 1886"


def test_geocoding_tries_the_native_name_first() -> None:
    from ingest import geocode
    qs = geocode.build_queries("Menya Tonichichi", None, "Tokyo", native="麺屋 猪一")
    assert qs[0] == "麺屋 猪一, Tokyo" and "Menya Tonichichi, Tokyo" in qs, qs
    # no native name: exactly the queries it always built
    assert geocode.build_queries("Shirin", None, "Woodland Hills") == \
        geocode.build_queries("Shirin", None, "Woodland Hills", native=None)

    # a POI answered in its own script corrects nothing on an English page
    calls = []
    poi = {"score": 98.0, "location": {"x": 139.70, "y": 35.66},
           "attributes": {"Addr_type": "POI", "Match_addr": "麺屋 猪一, 渋谷区",
                          "Place_addr": "渋谷区", "City": "Shibuya"}}
    orig_arcgis, orig_anchor = geocode.arcgis, geocode.city_anchor
    geocode.arcgis = lambda q, timeout=25: calls.append(q) or [poi]
    geocode.city_anchor = lambda city, cache, location_text=None, hint=None: (35.68, 139.69)
    try:
        got = geocode.resolve("Menya Tonichichi", None, "Tokyo", sleep=0, native="麺屋 猪一")
    finally:
        geocode.arcgis, geocode.city_anchor = orig_arcgis, orig_anchor
    assert calls[0] == "麺屋 猪一, Tokyo"
    assert got["lat"] == 35.66 and got["display_name"] is None, got


def test_places_to_geocode_carries_the_native_name() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        try:
            conn = db.connect()
            pid = db.upsert_post(conn, url="u", shortcode="sc", status="ok")
            db.insert_extraction(conn, pid, "m", {"mentions": [{
                "restaurant_name": "Menya Tonichichi", "restaurant_name_native": "麺屋 猪一",
                "city": "Tokyo", "location_text": None, "items": []}]}, "{}", "now")
            todo = db.places_to_geocode(conn, False)
            assert todo[0]["native"] == "麺屋 猪一", todo
        finally:
            del os.environ["REELS_DB"]


def _columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


NEW = {"posts": {"language"},
       "mentions": {"restaurant_name_native", "cuisine", "notable_quote_en",
                    "overall_verdict_en"},
       "items": {"item_en", "verbatim_quote_en"}}


def test_database_stores_both_languages() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        try:
            conn = db.connect()
            for table, cols in NEW.items():
                assert cols <= _columns(conn, table), (table, cols - _columns(conn, table))
            pid = db.upsert_post(conn, url="u", shortcode="sc", status="ok",
                                 transcript="t", language="ja")
            assert conn.execute("SELECT language FROM posts").fetchone()[0] == "ja"
            db.insert_extraction(conn, pid, "m", {"mentions": [{
                "restaurant_name": "Menya Inoichi", "restaurant_name_native": "麺屋 猪一",
                "cuisine": "Japanese", "notable_quote": "最高", "notable_quote_en": "the best",
                "overall_verdict": "また来たい", "overall_verdict_en": "I want to come back",
                "items": [{"item": "ラーメン", "item_en": "ramen", "stance": "mentioned",
                           "verbatim_quote": "最高", "verbatim_quote_en": "the best"}]}]},
                "{}", "now")
            r = conn.execute("SELECT * FROM mentions").fetchone()
            assert (r["restaurant_name_native"], r["cuisine"], r["notable_quote_en"],
                    r["overall_verdict_en"]) == ("麺屋 猪一", "Japanese", "the best",
                                                 "I want to come back")
            i = conn.execute("SELECT * FROM items").fetchone()
            assert (i["item_en"], i["verbatim_quote_en"]) == ("ramen", "the best")
            conn.close()

            # an existing v13 file gains the columns, and a second open is a no-op
            raw = sqlite3.connect(os.environ["REELS_DB"])
            for table, cols in NEW.items():
                for c in cols:
                    raw.execute(f"ALTER TABLE {table} DROP COLUMN {c}")
            raw.execute("PRAGMA user_version = 13")
            raw.commit()
            raw.close()
            for _ in range(2):
                conn = db.connect()
                for table, cols in NEW.items():
                    assert cols <= _columns(conn, table), table
                assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
                conn.close()
        finally:
            del os.environ["REELS_DB"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("language checks passed")

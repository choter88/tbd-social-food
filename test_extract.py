"""Smallest checks that fail if the pipeline's pure logic breaks.

Run with: python test_extract.py  (no API keys or network needed)
"""

from ingest.collect import KNOWN_RUN_TO_STOP
from ingest.geocode import (build_queries, evaluate, has_street_number,
                            names_agree, place_key)
from ingest.extract import normalize
from ingest.fetch import frame_times, parse_shortcode
from ingest.transcribe import is_low_content


def main() -> None:
    # never-guess-a-city rule: location_source=none nulls the location fields
    d = normalize({"mentions": [{"location_source": "none", "location_text": "somewhere",
                                 "city": "NYC", "confidence": 1.5}],
                   "honesty_score": 1.5})
    assert d["mentions"][0]["location_text"] is None and d["mentions"][0]["city"] is None
    assert d["mentions"][0]["confidence"] == 1.0  # clamped into [0, 1]
    assert d["honesty_score"] == 1.0  # clamped into [0, 1]

    d = normalize({"mentions": [{"location_source": "caption", "location_text": "5th Ave",
                                 "city": "New York", "confidence": 0.9}],
                   "honesty_score": 0.8})
    assert d["mentions"][0]["city"] == "New York"

    # a null restaurant name means name_source must be none, whatever the model said
    d = normalize({"mentions": [{"restaurant_name": None, "name_source": "video",
                                 "location_source": "caption", "confidence": 0.5}],
                   "honesty_score": 0.5})
    assert d["mentions"][0]["name_source"] == "none"

    # a round-up with several mentions normalizes each one independently
    d = normalize({"mentions": [
        {"location_source": "video", "location_text": "A St", "city": "LA", "confidence": 0.9},
        {"location_source": "none", "location_text": "junk", "city": "junk", "confidence": 2},
    ], "honesty_score": 0.7})
    assert d["mentions"][0]["city"] == "LA"
    assert d["mentions"][1]["city"] is None
    assert d["mentions"][1]["confidence"] == 1.0

    # a reel that names no restaurant is a valid, empty mentions list
    assert normalize({"mentions": [], "honesty_score": 0.1})["mentions"] == []

    # per-item stance enforcement: quotes and evidence spans must appear
    # character-for-character in the caption or transcript
    cap = "Best chicken I had all year."
    tr = "You have to get the pastrami. The fries were fine. We also got a burger."
    d = normalize({"mentions": [{"location_source": "none", "confidence": 0.5, "items": [
        # exact quote + exact evidence span: survives untouched
        {"item": "pastrami", "stance": "must_order",
         "verbatim_quote": "You have to get the pastrami.",
         "evidence": [{"span": "You have to get", "marker": "imperative"}]},
        # exact quote but fabricated evidence span: demoted to mentioned
        {"item": "fries", "stance": "recommended",
         "verbatim_quote": "The fries were fine.",
         "evidence": [{"span": "fries were AMAZING", "marker": "superlative"}]},
        # paraphrased quote: whole row dropped, never displayed
        {"item": "burger", "stance": "recommended",
         "verbatim_quote": "the burger was great",
         "evidence": [{"span": "We also got a burger.", "marker": "reaction"}]},
        # bare mention with no quote: fine as-is
        {"item": "soda", "stance": "mentioned", "verbatim_quote": None,
         "evidence": []},
    ]}], "honesty_score": 0.5}, cap, tr)
    items = d["mentions"][0]["items"]
    assert [i["item"] for i in items] == ["pastrami", "fries", "soda"]
    assert items[0]["stance"] == "must_order"
    assert items[1]["stance"] == "mentioned" and items[1]["evidence"] == []
    # a quote from the CAPTION (not transcript) also counts as verbatim
    d = normalize({"mentions": [{"location_source": "none", "confidence": 0.5, "items": [
        {"item": None, "item_type": "venue", "stance": "must_order",
         "verbatim_quote": "Best chicken I had all year.",
         "evidence": [{"span": "Best chicken", "marker": "superlative"}]},
    ]}], "honesty_score": 0.5}, cap, tr)
    assert d["mentions"][0]["items"][0]["stance"] == "must_order"

    # shortcode parsing across the URL forms Instagram hands out
    assert parse_shortcode("https://www.instagram.com/reel/ABC12_xyz-/?igsh=1") == "ABC12_xyz-"
    assert parse_shortcode("https://www.instagram.com/reels/DEF456/") == "DEF456"
    assert parse_shortcode("https://www.instagram.com/p/GHI789/") == "GHI789"
    assert parse_shortcode("https://www.instagram.com/share/reel/opaque") is None

    # frame sampling: dense at both ends (overlay text lives there), sparse
    # middle, bounded count, valid timestamps
    ts = frame_times(179.4)
    assert ts == sorted(ts) and len(ts) <= 14
    assert ts[0] <= 3 and ts[-1] >= 175
    assert all(0 <= t < 179.4 for t in ts)
    ts = frame_times(12)
    assert ts and all(0 <= t <= 11.5 for t in ts)
    assert frame_times(0.8) == [0.0]  # degenerate clip still yields one frame

    # low-content flag threshold
    assert is_low_content("")
    assert is_low_content("   la la la  ")
    assert not is_low_content(
        "This tonkotsu ramen at the new spot downtown is genuinely incredible, 9/10.")

    # incremental collection: a run of already-known reels ends the scroll,
    # but pinned posts (Instagram allows 3 at the top of a grid) must not.
    def walk(grid, known):
        run, out = 0, []
        for code in grid:
            if code in known:
                run += 1
                if run >= KNOWN_RUN_TO_STOP:
                    return out, True
            else:
                run, _ = 0, out.append(code)
        return out, False

    seen = {f"S{i}" for i in range(20)} | {"PIN1", "PIN2", "PIN3"}
    got, stopped = walk(["PIN1", "PIN2", "PIN3", "NEW1", "NEW2"]
                        + [f"S{i}" for i in range(KNOWN_RUN_TO_STOP)], seen)
    assert got == ["NEW1", "NEW2"], got   # pinned posts didn't end it early
    assert stopped                        # but the known backlog did
    # a creator with nothing new yields nothing and still stops
    got, stopped = walk([f"S{i}" for i in range(KNOWN_RUN_TO_STOP)], seen)
    assert got == [] and stopped
    # an all-new profile is never cut short
    got, stopped = walk([f"N{i}" for i in range(30)], seen)
    assert len(got) == 30 and not stopped

    # --- geocoding: the reject-don't-settle rules ---
    # normalization is the merge key: same place, spelled differently, once
    assert place_key("Nobu", "Malibu") == place_key("  NOBU  ", "malibu")
    assert place_key("Cafe Bohme", "LA") == place_key("Caf\u00e9 B\u00f6hme", "la")

    # a street number picks the strong query shape
    assert has_street_number("885 E California Blvd") and not has_street_number("Silver Lake")
    assert build_queries("Loli Farms", "885 E California Blvd", "Pasadena")[0] == \
        "Loli Farms, 885 E California Blvd"
    # no address: name+city, then the "restaurant" retry that pushes the
    # gazetteer toward business records and away from streets and people
    assert build_queries("Shirin", None, "Woodland Hills") == \
        ["Shirin, Woodland Hills", "Shirin restaurant Woodland Hills"]

    poi = {"score": 98.0, "location": {"x": -118.13, "y": 34.13},
           "attributes": {"Addr_type": "POI", "Match_addr": "Loli Farms, Pasadena",
                          "Place_addr": "885 E California Blvd", "City": "Pasadena"}}
    got = evaluate(poi, "Loli Farms")
    # ArcGIS gives x=lon, y=lat; swapping them puts Los Angeles in Antarctica
    assert (got["lat"], got["lon"]) == (34.13, -118.13)
    assert got["precision"] == "poi" and got["flag"] is None

    # a centroid is not a resolution, however well it scores
    centroid = dict(poi, score=100.0)
    centroid["attributes"] = dict(poi["attributes"], Addr_type="Locality")
    assert evaluate(centroid, "Loli Farms") is None
    assert evaluate(dict(poi, score=61.0), "Loli Farms") is None      # below the floor
    assert evaluate(dict(poi, location={"x": 0, "y": 0}), "Loli Farms") is None  # null island

    # a differently-named record is KEPT and flagged, not dropped: that is how
    # a garbled transcription gets corrected to the real name
    diff = dict(poi)
    diff["attributes"] = dict(poi["attributes"], Match_addr="Mei Lai Wah, New York")
    assert evaluate(diff, "Melewa")["flag"] == "NAME_DIFFERS"
    assert names_agree("Joe\'s Pizza", "Joe\'s Pizza NY")
    assert not names_agree("Vito\'s Tacos", "Tito\'s Tacos")   # the bad-match case

    # pacing: right-skewed, in-band most of the time, with a real long tail
    from ingest.pace import jitter
    ds = [jitter(8, 12) for _ in range(4000)]
    assert all(d >= 8 for d in ds)                     # never faster than the floor
    inband = [d for d in ds if d <= 12]
    assert 0.85 < len(inband) / len(ds) < 0.95         # long breaks are occasional
    assert max(ds) > 20                                # ...but they really happen
    mid = (8 + 12) / 2
    assert sum(d < mid for d in inband) / len(inband) > 0.6   # skewed low, not flat
    assert jitter(12, 8) >= 8                          # swapped bounds still sane

    # bout chunking: no duplicates (the caller drains the pool by
    # membership), biased toward the bout's own finds, and it must always
    # take something while the pool is non-empty or the run never ends
    from ingest.cli import next_chunk
    pool = [f"u{i}" for i in range(50)]
    fresh = pool[:6]
    for _ in range(200):
        c = next_chunk(pool, fresh, 20)
        assert len(c) == len(set(c))               # no url fetched twice
        assert len(c) == 20 and set(c) <= set(pool)
        assert len(set(c) & set(fresh)) == 6       # all 6, under the 20//2 cap
    assert next_chunk([], [], 20) == []
    small = ["a", "b"]
    assert sorted(next_chunk(small, [], 20)) == small   # drains what is left
    # a url can be in both lists; it must still appear once
    assert len(next_chunk(["a"], ["a"], 20)) == 1

    test_haiku_5_5_request()
    print("all checks passed")


def test_haiku_5_5_request() -> None:
    """Extraction runs on Haiku 5.5: effort is explicit (it thinks by
    default, and thinking counts against max_tokens), the system prompt is
    still the one cache breakpoint, and a refusal -- Haiku 5.5 has
    classifiers and no server-side fallback -- fails loudly instead of being
    read as an empty extraction. Haiku 4.5 rejects `effort`, so a request
    for it (the eval's reference variants) carries none."""
    import os
    from types import SimpleNamespace as NS
    from ingest import extract

    os.environ.pop("EXTRACT_MODEL", None)
    os.environ.pop("EXTRACT_EFFORT", None)
    assert extract.model_id() == extract.DEFAULT_MODEL == "claude-haiku-5-5"
    p = extract.request_params("cap", "said things")
    assert p["model"] == "claude-haiku-5-5"
    assert p["output_config"]["effort"] == extract.DEFAULT_EFFORT
    assert p["max_tokens"] >= 16000
    assert p["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert extract.request_params("c", "t", effort="medium")["output_config"]["effort"] == "medium"
    os.environ["EXTRACT_EFFORT"] = "high"
    try:
        assert extract.request_params("c", "t")["output_config"]["effort"] == "high"
    finally:
        os.environ.pop("EXTRACT_EFFORT")
    assert "effort" not in extract.request_params("c", "t", model="claude-haiku-4-5")["output_config"]

    refused = NS(stop_reason="refusal", stop_details=NS(category="general_harms"), content=[])
    try:
        extract.finish(refused, "c", "t")
        raise AssertionError("a refusal must raise")
    except RuntimeError as e:
        assert "declined" in str(e), e


if __name__ == "__main__":
    main()

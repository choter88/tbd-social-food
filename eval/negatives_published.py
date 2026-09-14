#!/usr/bin/env python3
"""Mixed/negative takes among what the site actually publishes.

    python3 eval/negatives_published.py [path/to/places.json]

Reads the built index, so it inherits the site's roster, KEEP_TYPES,
MIN_PLACES and centroid fallbacks instead of approximating them in SQL
(eval/negatives.sql is the whole-database view).
"""
import json, sys
from pathlib import Path

path = Path(sys.argv[1] if len(sys.argv) > 1 else "../nomnom/src/places.json")
places = json.loads(path.read_text())["places"]

neg_rec = {"mixed", "not_recommend"}; neg_dish = {"mixed", "avoid"}
clips = dishes = avoid = 0
p_rec = p_dish = 0
for p in places:
    hit_rec = hit_dish = False
    for c in p["clips"]:
        if c.get("rec") in neg_rec: clips += 1; hit_rec = True
        for d in c.get("ds") or []:
            if d.get("s") in neg_dish:
                dishes += 1; hit_dish = True
                avoid += d["s"] == "avoid"
    p_rec += hit_rec; p_dish += hit_dish

n = len(places)
print(f"published places                          {n}")
print(f"dish stances mixed/avoid                  {dishes}   (avoid {avoid})")
print(f"  places with >=1                         {p_dish}   ({p_dish/n:.0%})")
print(f"clip verdicts mixed/not_recommend         {clips}")
print(f"  places with >=1                         {p_rec}   ({p_rec/n:.0%})")

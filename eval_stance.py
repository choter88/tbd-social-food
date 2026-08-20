"""Stance evaluation harness for the per-item extractor.

Workflow:
  1. python eval_stance.py sample     # extract a fixed ~12-post sample, write
                                      # eval/predictions.tsv + eval/sample_labels.tsv
  2. hand-fill your_stance (and invented) in eval/sample_labels.tsv
  3. python eval_stance.py score      # kappa, confusion, fidelity, invention,
                                      # distribution, items per post

The sample is seeded, so `sample` re-extracts the SAME posts every iteration
and your labels stay valid. sample_labels.tsv is never overwritten once it
exists; predictions.tsv is rewritten every run. Labels join to predictions on
(post_id, item), case-insensitive — if a prompt change renames an item, the
orphaned label shows up in the unmatched count rather than silently vanishing.

Cohen's kappa instead of accuracy on purpose: with 80%+ of items in one
stance bucket, always-guess-the-majority scores high accuracy and ~0 kappa.
"""

import csv
import random
import sys
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv

from ingest import cli, db, fetch

EVAL_DIR = Path("eval")
LABELS = EVAL_DIR / "sample_labels.tsv"
PREDICTIONS = EVAL_DIR / "predictions.tsv"
STANCES = ["must_order", "recommended", "mentioned", "mixed", "avoid"]
SEED = 42
N_POSTS = 12


def sampled_post_ids(conn, n=N_POSTS):
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM posts WHERE status = 'ok' ORDER BY id")]
    random.seed(SEED)  # fixed sample: labels survive re-runs
    return sorted(random.sample(ids, min(n, len(ids))))


def latest_items(conn, post_id):
    """(url, restaurant, item-rows) for the latest extraction of a post."""
    return conn.execute(
        """SELECT p.url, m.restaurant_name, i.item, i.item_type, i.stance,
                  i.verbatim_quote, i.evidence
           FROM posts p
           JOIN extractions e ON e.post_id = p.id
           JOIN mentions m ON m.extraction_id = e.id
           JOIN items i ON i.mention_id = m.id
           WHERE p.id = ?
             AND e.id = (SELECT MAX(id) FROM extractions WHERE post_id = p.id)
           ORDER BY m.id, i.id""", (post_id,)).fetchall()


def item_key(post_id, item):
    return (int(post_id), (item or "(venue)").strip().casefold())


def print_run_stats(conn, post_ids):
    stances, quotes_ok, quotes_total, food_items = Counter(), 0, 0, 0
    for pid in post_ids:
        src = conn.execute(
            "SELECT caption, transcript FROM posts WHERE id = ?", (pid,)).fetchone()
        sources = [s for s in (src["caption"], src["transcript"]) if s]
        for r in latest_items(conn, pid):
            stances[r["stance"]] += 1
            if r["item"]:
                food_items += 1
            if r["verbatim_quote"] is not None:
                quotes_total += 1
                quotes_ok += any(r["verbatim_quote"] in s for s in sources)
    total = sum(stances.values()) or 1
    dist = ", ".join(f"{s} {100 * stances[s] / total:.0f}%"
                     for s in STANCES if stances[s])
    print(f"stance distribution ({total} items): {dist}")
    biggest = max(stances.values(), default=0) / total
    print(f"largest bucket: {100 * biggest:.0f}% (acceptance: <= 60%)")
    print(f"items per post (non-venue): {food_items / len(post_ids):.1f} "
          f"(acceptance: well above 1.0)")
    fid = 100 * quotes_ok / quotes_total if quotes_total else 100.0
    print(f"quote fidelity: {fid:.1f}% ({quotes_ok}/{quotes_total}) (target: 100%)")


def cmd_sample():
    load_dotenv()
    conn = db.connect()
    post_ids = sampled_post_ids(conn)
    print(f"sample: posts {post_ids}")
    for pid in post_ids:
        row = conn.execute(
            "SELECT id, shortcode, caption, transcript, duration_seconds "
            "FROM posts WHERE id = ?", (pid,)).fetchone()
        print(f"-> post {pid}")
        video = fetch.video_path(row["shortcode"])
        frames = fetch.sample_frames(video, row["duration_seconds"] or 0) if video else []
        cli.run_extraction(conn, pid, row["caption"], row["transcript"], frames)

    EVAL_DIR.mkdir(exist_ok=True)
    rows = [(pid, r) for pid in post_ids for r in latest_items(conn, pid)]

    with open(PREDICTIONS, "w", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["post_id", "restaurant", "item", "item_type", "stance",
                    "verbatim_quote"])
        for pid, r in rows:
            w.writerow([pid, r["restaurant_name"] or "", r["item"] or "(venue)",
                        r["item_type"] or "", r["stance"], r["verbatim_quote"] or ""])

    if LABELS.exists():
        print(f"\n{LABELS} already exists — NOT overwriting your labels.")
    else:
        with open(LABELS, "w", newline="") as f:
            w = csv.writer(f, delimiter="\t")
            # model stance deliberately left out: labeling with the model's
            # answer visible would anchor you toward agreeing with it
            w.writerow(["post_id", "url", "restaurant", "item", "verbatim_quote",
                        "your_stance", "invented", "notes"])
            for pid, r in rows:
                w.writerow([pid, r["url"], r["restaurant_name"] or "",
                            r["item"] or "(venue)", r["verbatim_quote"] or "",
                            "", "", ""])
        print(f"\nwrote {LABELS} ({len(rows)} items to label)")
    print(f"wrote {PREDICTIONS}\n")
    print_run_stats(conn, post_ids)
    conn.close()


def kappa(pairs):
    n = len(pairs)
    po = sum(a == b for a, b in pairs) / n
    ca = Counter(a for a, _ in pairs)
    cb = Counter(b for _, b in pairs)
    pe = sum(ca[s] * cb[s] for s in STANCES) / (n * n)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def cmd_score():
    conn = db.connect()
    preds = {}
    with open(PREDICTIONS, newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            preds[item_key(r["post_id"], r["item"])] = r["stance"]

    pairs, invented, unlabeled, unmatched = [], 0, 0, 0
    labeled_total = 0
    with open(LABELS, newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            key = item_key(r["post_id"], r["item"])
            inv = (r.get("invented") or "").strip().upper().startswith("Y")
            stance = (r.get("your_stance") or "").strip().casefold()
            if not inv and stance not in STANCES:
                unlabeled += 1
                continue
            labeled_total += 1
            if inv:
                invented += 1
                continue
            if key not in preds:
                unmatched += 1  # item renamed/removed since labeling
                continue
            pairs.append((stance, preds[key]))

    print("== stance eval ==")
    if not pairs:
        print("no labeled+matched items yet — fill your_stance in "
              f"{LABELS} first")
        return
    k = kappa(pairs)
    print(f"kappa: {k:.2f} on {len(pairs)} items (target >= 0.60)")

    print("\nconfusion (rows = you, cols = model):")
    short = {"must_order": "must", "recommended": "reco", "mentioned": "ment",
             "mixed": "mix", "avoid": "avoid"}
    conf = Counter(pairs)
    print("            " + "".join(f"{short[s]:>7}" for s in STANCES))
    for a in STANCES:
        print(f"{a:>11} " + "".join(f"{conf[(a, s)]:>7}" for s in STANCES))

    rate = 100 * invented / labeled_total if labeled_total else 0.0
    print(f"\ninvention rate: {rate:.1f}% ({invented}/{labeled_total}) (target <= 2%)")
    if unlabeled:
        print(f"unlabeled rows skipped: {unlabeled}")
    if unmatched:
        print(f"labels with no matching prediction (item renamed since "
              f"labeling?): {unmatched}")
    print()
    print_run_stats(conn, sampled_post_ids(conn))
    conn.close()


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("sample", "score"):
        print(__doc__)
        sys.exit(1)
    (cmd_sample if sys.argv[1] == "sample" else cmd_score)()

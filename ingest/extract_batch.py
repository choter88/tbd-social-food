"""Reel extraction through the Batch API: half price, results usually inside
the hour.

A transcribed reel is queued here instead of extracted on the spot
(cli.finish_one, unless EXTRACT_BATCH=0). tick() -- run between the daily
run's bouts -- submits what is queued, in batches small enough for this
machine's uplink (batch.MAX_BYTES), and collects every batch that has ended.
drain() does the same and waits, so the nightly publish starts with every
reel of the day extracted.

The request is extract.request_params, the same one a direct call sends, and
a result is stored by the same db.insert_extraction. A post sits at status
'ok' with no extraction while it is queued -- exactly the state a reel whose
extraction failed is left in, which `ingest reextract` already covers.
"""

import time

import anthropic

from . import batch, db, extract, fetch
from .frames import archive_source

TABLE = """CREATE TABLE IF NOT EXISTS extract_queue (
    post_id      INTEGER PRIMARY KEY REFERENCES posts(id),
    queued_at    TEXT NOT NULL,
    batch_id     TEXT,             -- NULL until submitted
    submitted_at TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    error        TEXT
)"""
MAX_ATTEMPTS = 3


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure(conn):
    conn.execute(TABLE)


def enqueue(conn, post_id: int) -> None:
    ensure(conn)
    conn.execute("INSERT OR REPLACE INTO extract_queue (post_id, queued_at) VALUES (?, ?)",
                 (post_id, _now()))
    conn.commit()


def counts(conn) -> tuple[int, int]:
    """(waiting to be submitted, submitted and not yet collected)."""
    ensure(conn)
    q, s = conn.execute("SELECT SUM(batch_id IS NULL), SUM(batch_id IS NOT NULL) "
                        "FROM extract_queue").fetchone()
    return q or 0, s or 0


def _request(conn, post_id):
    row = conn.execute("SELECT shortcode, caption, transcript, duration_seconds, language "
                       "FROM posts WHERE id = ?", (post_id,)).fetchone()
    if row is None:
        return None
    # the archive keeps every second once the video is gone
    video = fetch.video_path(row["shortcode"]) or archive_source(row["shortcode"])
    frames = fetch.sample_frames(video, row["duration_seconds"] or 0) if video else []
    return {"custom_id": f"p{post_id}",
            "params": extract.request_params(row["caption"], row["transcript"], frames,
                                             language=row["language"])}


def submit(conn, client, say=print, limit=None) -> int:
    """Submit every queued, unsubmitted reel. Returns how many went."""
    ensure(conn)
    ids = [r[0] for r in conn.execute(
        "SELECT post_id FROM extract_queue WHERE batch_id IS NULL ORDER BY queued_at"
        + (f" LIMIT {int(limit)}" if limit else ""))]
    reqs = [r for r in (_request(conn, p) for p in ids) if r]
    if not reqs:
        return 0
    sent = 0
    for bid, cids in batch.submit(client, reqs):
        conn.executemany("UPDATE extract_queue SET batch_id = ?, submitted_at = ? WHERE post_id = ?",
                         [(bid, _now(), int(c[1:])) for c in cids])
        conn.commit()
        sent += len(cids)
    say(f"   extraction: {sent} reel(s) submitted to the Batch API")
    return sent


def collect(conn, client, say=print) -> int:
    """Store the results of every ended batch. Returns how many were stored."""
    ensure(conn)
    stored = 0
    for (bid,) in conn.execute("SELECT DISTINCT batch_id FROM extract_queue "
                               "WHERE batch_id IS NOT NULL").fetchall():
        if not batch.ended(client, bid):
            continue
        for cid, msg, err in batch.results(client, bid, "extract",
                                           refs=None):
            post_id = int(cid[1:])
            post = conn.execute("SELECT caption, transcript FROM posts WHERE id = ?",
                                (post_id,)).fetchone()
            if post is None:
                continue
            if msg is not None:
                try:
                    data, raw = extract.finish(msg, post["caption"], post["transcript"])
                except Exception as e:
                    msg, err = None, str(e)
            if msg is not None:
                # claim the row first: two collectors (the run and the publish)
                # must not both store the same result
                if conn.execute("DELETE FROM extract_queue WHERE post_id = ? AND batch_id = ?",
                                (post_id, bid)).rowcount != 1:
                    conn.rollback()
                    continue
                db.insert_extraction(conn, post_id, msg.model, data, raw, _now())
                conn.execute("UPDATE posts SET status = 'ok', error = NULL WHERE id = ?", (post_id,))
                conn.commit()
                stored += 1
                summary = ", ".join(f"{m.get('restaurant_name') or '?'} ({m.get('city') or 'no city'})"
                                    for m in data.get("mentions") or [])
                say(f"   [batch] post {post_id}: {summary or 'no restaurant identified'}")
                continue
            # failed: back into the queue, or give up after MAX_ATTEMPTS
            row = conn.execute("SELECT attempts FROM extract_queue WHERE post_id = ? AND batch_id = ?",
                               (post_id, bid)).fetchone()
            if row is None:
                continue
            if row["attempts"] + 1 >= MAX_ATTEMPTS:
                conn.execute("DELETE FROM extract_queue WHERE post_id = ?", (post_id,))
                conn.execute("UPDATE posts SET status = 'extract_failed', error = ? WHERE id = ?",
                             (f"batch: {err}"[:1000], post_id))
            else:
                conn.execute("UPDATE extract_queue SET batch_id = NULL, submitted_at = NULL, "
                             "attempts = attempts + 1, error = ? WHERE post_id = ?", (err, post_id))
            conn.commit()
        # results from a batch whose rows are all settled leave nothing behind
    return stored


def tick(conn, client=None, say=print) -> None:
    """Collect what has ended, submit what is queued. Never raises: the run
    must not stop over a batch hiccup; whatever failed is tried next tick."""
    try:
        client = client or anthropic.Anthropic()
        collect(conn, client, say)
        submit(conn, client, say)
    except Exception as e:
        say(f"   extraction batch: {batch.why(e)} -- retrying next bout")


def drain(conn, client=None, timeout_s=3600, say=print) -> tuple[int, int]:
    """Submit everything queued and wait for it, up to timeout_s. Returns
    counts() at the end: (still unsubmitted, still running)."""
    client = client or anthropic.Anthropic()
    start = time.monotonic()
    while True:
        tick(conn, client, say)
        q, s = counts(conn)
        if not q and not s:
            return 0, 0
        if time.monotonic() - start > timeout_s:
            say(f"   extraction: {q} unsubmitted, {s} still running after {timeout_s}s "
                "-- they finish on a later run")
            return q, s
        time.sleep(batch.POLL_S)

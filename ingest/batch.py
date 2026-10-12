"""The Message Batches API: half price on every token, for work no one waits
on -- results usually inside the hour, at most 24.

Requests are packed into batches under a byte budget rather than sent as one:
this machine's uplink stalls on multi-megabyte uploads (2026-10-03: a 3 MB
database statement and a 1.4 MB git push both hung), and a batch that never
finishes uploading is worse than several that do. One request over the
budget goes alone.

Every succeeded result's usage is logged to api_calls at batch prices.
"""

import json
import os
import queue
import threading
import time

import anthropic

from . import usage

MAX_BYTES = int(os.environ.get("BATCH_MAX_BYTES", "1500000"))
POLL_S = 30


def size(req) -> int:
    return len(json.dumps(req, separators=(",", ":")))


def pack(requests, max_bytes=MAX_BYTES):
    """Split [{custom_id, params}] into lists each under max_bytes, in order."""
    out, cur, n = [], [], 0
    for r in requests:
        s = size(r)
        if cur and n + s > max_bytes:
            out.append(cur)
            cur, n = [], 0
        cur.append(r)
        n += s
    if cur:
        out.append(cur)
    return out


def submit(client, requests, max_bytes=None):
    """Create one batch per pack, yielding (batch id, its custom ids) as each
    is created. A short timeout and retries: an upload that stalls is cut and
    sent again, not waited on.

    A generator so the caller records each batch before the next upload
    starts. It returned a finished list once, and when a later pack failed
    to upload the exception took the earlier, already-created batches' ids
    with it: on 2026-10-05 every tick re-sent the same first pack, about 50
    paid batches whose results nothing ever collected."""
    c = client.with_options(timeout=180.0, max_retries=4)
    for p in pack(requests, max_bytes or MAX_BYTES):
        yield c.messages.batches.create(requests=p).id, [r["custom_id"] for r in p]


def why(e: BaseException) -> str:
    """An exception and what caused it: the SDK's "Connection error." alone
    says nothing about whether the uplink reset, DNS failed, or TLS broke."""
    out, seen = str(e) or type(e).__name__, e
    while (seen := seen.__cause__ or seen.__context__) is not None:
        out += f" <- {type(seen).__name__}: {seen}"
    return out[:400]


def ended(client, batch_id) -> bool:
    return client.messages.batches.retrieve(batch_id).processing_status == "ended"


# How far back the listing is read before falling back to one retrieve per
# batch still unseen.
LIST_DEPTH = 2000


def ended_of(client, ids) -> set:
    """Which of these batches have ended, from the batch listing (newest
    first, 100 to a page) rather than a retrieve per batch. A 1 fps frames
    chunk is ~75 batches -- two requests fit in BATCH_MAX_BYTES -- and with
    four chunks in flight a retrieve each meant ~300 calls every POLL_S, an
    invitation to rate limits that would fail a chunk already paid for. The
    rare id the listing does not reach is retrieved on its own."""
    want, done, seen = set(ids), set(), 0
    for b in client.messages.batches.list(limit=100):
        seen += 1
        if b.id in want:
            want.discard(b.id)
            if b.processing_status == "ended":
                done.add(b.id)
            if not want:
                break
        if seen >= LIST_DEPTH:
            break
    return done | {b for b in want if ended(client, b)}


def results(client, batch_id, kind, refs=None):
    """(custom_id, message or None, error text or None) for each result of an
    ended batch, logging each success's usage at batch prices."""
    refs = refs or {}
    for r in client.messages.batches.results(batch_id):
        res = r.result
        if res.type == "succeeded":
            m = res.message
            usage.record(kind, m.model, m.usage, batch=True, ref=refs.get(r.custom_id))
            yield r.custom_id, m, None
        elif res.type == "errored":
            yield r.custom_id, None, f"errored: {getattr(res.error, 'type', '')} {getattr(getattr(res.error, 'error', None), 'message', '')}".strip()
        else:
            yield r.custom_id, None, res.type          # canceled / expired


def run(requests, kind, refs=None, *, client=None, timeout_s=24 * 3600, log=print):
    """Submit and wait: {custom_id: (message or None, error or None)}."""
    client = client or anthropic.Anthropic()
    ids = []
    try:
        for b, _ in submit(client, requests):
            ids.append(b)
    except Exception as e:
        # the batches already created are paid for: wait for those, and
        # the requests that never went out come back missing
        if not ids:
            raise
        log(f"{kind}: upload stopped after {len(ids)} batch(es): {why(e)}")
    log(f"{kind}: {len(requests)} requests in {len(ids)} batch(es)")
    out, pending, start = {}, list(ids), time.monotonic()
    while pending:
        for b in ended_of(client, pending):
            for cid, msg, err in results(client, b, kind, refs):
                out[cid] = (msg, err)
            pending.remove(b)
        if pending:
            if time.monotonic() - start > timeout_s:
                raise TimeoutError(f"{len(pending)} {kind} batch(es) still running: {pending}")
            time.sleep(POLL_S)
    return out


def overlapped(chunks, run, done, limit=4):
    """run(chunk) on worker threads, at most `limit` at a time, while the
    caller's `chunks` generator prepares the next one; done(chunk, result)
    is called on THIS thread as each finishes, so it may use the caller's
    sqlite connection. A chunk whose run raised comes back with the
    exception as its result rather than ending the others.

    Waiting on one batch at a time is mostly waiting: a backfill of ~17k
    reels is ~115 chunks, each idle for its batch's turnaround (minutes to
    an hour) while nothing else happens. With a few in flight the run takes
    about as long as preparing the chunks.

    Daemon threads on purpose: Ctrl+C ends the run now instead of waiting on
    batches that can take hours. What was in flight is abandoned -- already
    paid for, and asked again by the next run, since nothing was stored.
    """
    finished = queue.Queue()
    inflight = 0

    def work(chunk):
        try:
            out = run(chunk)
        except Exception as e:          # handed back, never lost on a thread
            out = e
        finished.put((chunk, out))

    def take():
        nonlocal inflight
        chunk, out = finished.get()
        inflight -= 1
        done(chunk, out)

    for chunk in chunks:
        while inflight >= limit:
            take()
        threading.Thread(target=work, args=(chunk,), daemon=True).start()
        inflight += 1
        while not finished.empty():
            take()
    while inflight:
        take()

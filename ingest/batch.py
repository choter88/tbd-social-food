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


def submit(client, requests, max_bytes=MAX_BYTES) -> list[tuple[str, list[str]]]:
    """Create one batch per pack: [(batch id, its custom ids)]. A short
    timeout and retries: an upload that stalls is cut and sent again, not
    waited on."""
    c = client.with_options(timeout=180.0, max_retries=4)
    return [(c.messages.batches.create(requests=p).id, [r["custom_id"] for r in p])
            for p in pack(requests, max_bytes)]


def ended(client, batch_id) -> bool:
    return client.messages.batches.retrieve(batch_id).processing_status == "ended"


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
    ids = [b for b, _ in submit(client, requests)]
    log(f"{kind}: {len(requests)} requests in {len(ids)} batch(es)")
    out, pending, start = {}, list(ids), time.monotonic()
    while pending:
        for b in list(pending):
            if ended(client, b):
                for cid, msg, err in results(client, b, kind, refs):
                    out[cid] = (msg, err)
                pending.remove(b)
        if pending:
            if time.monotonic() - start > timeout_s:
                raise TimeoutError(f"{len(pending)} {kind} batch(es) still running: {pending}")
            time.sleep(POLL_S)
    return out

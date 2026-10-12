"""What every Claude API call cost: tokens from the response's `usage`,
priced at list rates, one row per call in reels.db's api_calls table.

Before this (2026-10-05) spend was estimated from count_tokens samples; now
`ingest usage` reads it back. Logging must never break the call it measures,
so record() swallows its own failures.

Rates are USD per million tokens, from the Pricing page
(platform.claude.com/docs/en/about-claude/pricing, fetched 2026-10-05;
Haiku 5.5 added 2026-10-10): base input, 5-minute cache write, cache read,
output. A 1-hour cache write is twice the base input price on every model.
The Batch API halves every token price; web search is $10 per 1,000
searches either way. Haiku 5.5's rates are for prompts up to 100K tokens
(5x beyond); nothing here sends one that long.
"""

import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

PRICES = {
    "claude-haiku-4-5": (1.00, 1.25, 0.10, 5.00),
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50),
    "claude-sonnet-5": (2.00, 2.50, 0.20, 10.00),
    "claude-sonnet-5-5": (2.00, 2.50, 0.20, 10.00),
    "claude-opus-5": (5.00, 6.25, 0.50, 25.00),
    "claude-opus-5-5": (4.00, 5.00, 0.20, 20.00),
}
WEB_SEARCH_USD = 0.01

TABLE = """CREATE TABLE IF NOT EXISTS api_calls (
    id                 INTEGER PRIMARY KEY,
    at                 TEXT NOT NULL,   -- ISO timestamp, UTC
    kind               TEXT NOT NULL,   -- extract, score, discover_search, discover_parse, prefilter, frames
    model              TEXT NOT NULL,
    batch              INTEGER NOT NULL DEFAULT 0,
    input_tokens       INTEGER,         -- uncached input
    cache_write_tokens INTEGER,
    cache_read_tokens  INTEGER,
    output_tokens      INTEGER,
    web_searches       INTEGER,
    cost_usd           REAL,            -- at list rates; NULL for a model not in PRICES
    ref                TEXT             -- what the call was for: a shortcode, a handle, a metro
)"""


def _n(u, field):
    return int(getattr(u, field, 0) or 0)


def _searches(u):
    stu = getattr(u, "server_tool_use", None)
    return int(getattr(stu, "web_search_requests", 0) or 0) if stu else 0


def base_model(model):
    """'claude-haiku-4-5-20251001' -> 'claude-haiku-4-5': responses (batch
    results especially) name the dated snapshot the request's alias served."""
    return re.sub(r"-\d{8}$", "", model or "")


def cost(model, u, batch=False):
    """USD for one call's usage at list rates, or None for an unpriced model."""
    p = PRICES.get(base_model(model))
    if p is None or u is None:
        return None
    # cache_creation_input_tokens counts both TTLs; the breakdown says how
    # many were the 1-hour kind, which costs 2x base input rather than 1.25x
    written = _n(u, "cache_creation_input_tokens")
    hour = _n(getattr(u, "cache_creation", None), "ephemeral_1h_input_tokens")
    tokens = (_n(u, "input_tokens") * p[0] + (written - hour) * p[1] + hour * 2 * p[0]
              + _n(u, "cache_read_input_tokens") * p[2] + _n(u, "output_tokens") * p[3]) / 1e6
    return tokens * (0.5 if batch else 1.0) + _searches(u) * WEB_SEARCH_USD


def _db():
    conn = sqlite3.connect(os.environ.get("REELS_DB", "reels.db"), timeout=30)
    conn.execute(TABLE)
    return conn


def record(kind, model, u, batch=False, ref=None):
    """One row for one call. Never raises: a logging failure is not a failed call."""
    if u is None:
        return
    try:
        conn = _db()
        with conn:
            conn.execute(
                "INSERT INTO api_calls (at, kind, model, batch, input_tokens, cache_write_tokens,"
                " cache_read_tokens, output_tokens, web_searches, cost_usd, ref)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), kind, base_model(model), int(batch),
                 _n(u, "input_tokens"), _n(u, "cache_creation_input_tokens"),
                 _n(u, "cache_read_input_tokens"), _n(u, "output_tokens"), _searches(u),
                 cost(model, u, batch), ref))
        conn.close()
    except Exception:
        pass


def summary(days=7):
    """Spend by kind and model over the last `days`, as text."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    conn = _db()
    rows = conn.execute(
        """SELECT kind, model, batch, COUNT(*), SUM(input_tokens), SUM(cache_write_tokens),
                  SUM(cache_read_tokens), SUM(output_tokens), SUM(web_searches), SUM(cost_usd)
             FROM api_calls WHERE at >= ? GROUP BY kind, model, batch
            ORDER BY SUM(cost_usd) DESC""", (since,)).fetchall()
    conn.close()
    if not rows:
        return f"no API calls logged in the last {days} days"
    out = [f"API spend, last {days} days (list prices):",
           f"{'kind':<16}{'model':<20}{'batch':<6}{'calls':>7}{'input':>11}{'c.write':>10}"
           f"{'c.read':>11}{'output':>10}{'$':>10}{'$/call':>9}"]
    total = 0.0
    for kind, model, batch, n, i, w, r, o, s, c in rows:
        c = c or 0.0
        total += c
        out.append(f"{kind:<16}{model:<20}{'yes' if batch else '':<6}{n:>7}{i or 0:>11,}{w or 0:>10,}"
                   f"{r or 0:>11,}{o or 0:>10,}{c:>10.2f}{c / n:>9.4f}")
    reads, uncached = sum(r[6] or 0 for r in rows), sum((r[4] or 0) + (r[5] or 0) for r in rows)
    if reads + uncached:
        out.append(f"cache: {reads / (reads + uncached):.0%} of input tokens read from cache")
    out.append(f"total: ${total:.2f}")
    return "\n".join(out)

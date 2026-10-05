"""Checks for API usage logging and pricing (no API calls).

Run with: python test_usage.py
"""
import os
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

from ingest import usage


def u(**kw):
    base = dict(input_tokens=0, output_tokens=0, cache_read_input_tokens=0,
                cache_creation_input_tokens=0, server_tool_use=None)
    base.update(kw)
    return NS(**base)


def test_cost() -> None:
    # Haiku 4.5: $1 in, $1.25 5-minute write, $0.10 read, $5 out per MTok
    c = usage.cost("claude-haiku-4-5", u(input_tokens=4000, cache_read_input_tokens=6000,
                                          cache_creation_input_tokens=0, output_tokens=600))
    assert abs(c - (4000 * 1 + 6000 * 0.10 + 600 * 5) / 1e6) < 1e-12, c
    # batch halves every token price; web search is $10 per 1,000 and not halved
    b = usage.cost("claude-opus-5-5", u(input_tokens=1000, output_tokens=100,
                                         server_tool_use=NS(web_search_requests=3)), batch=True)
    assert abs(b - ((1000 * 4 + 100 * 20) / 1e6 / 2 + 3 * 0.01)) < 1e-12, b
    assert usage.cost("claude-unknown-model", u(input_tokens=5)) is None
    # batch results name the dated snapshot; it prices as its alias
    assert usage.cost("claude-haiku-4-5-20251001", u(input_tokens=1000)) == 1000 / 1e6


def test_record_and_summary() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["REELS_DB"] = str(Path(tmp) / "r.db")
        try:
            usage.record("extract", "claude-haiku-4-5", u(input_tokens=4000, output_tokens=600), ref="p1")
            usage.record("score", "claude-opus-5-5", u(input_tokens=5000, output_tokens=900), batch=True)
            rows = sqlite3.connect(os.environ["REELS_DB"]).execute(
                "SELECT kind, model, batch, input_tokens, output_tokens, cost_usd FROM api_calls ORDER BY id").fetchall()
            assert rows[0][:5] == ("extract", "claude-haiku-4-5", 0, 4000, 600), rows
            assert rows[1][2] == 1 and rows[1][5] > 0
            text = usage.summary(days=7)
            assert "extract" in text and "score" in text and "$" in text, text
            # usage logging must never break the call it is measuring
            usage.record("extract", "claude-haiku-4-5", None)
        finally:
            del os.environ["REELS_DB"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("usage checks passed")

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
    # Haiku 5.5: $0.10 in, $0.125 5-minute write, $0.01 read, $0.50 out per MTok
    h = usage.cost("claude-haiku-5-5", u(input_tokens=5000, cache_read_input_tokens=1000,
                                          output_tokens=800))
    assert abs(h - (5000 * 0.10 + 1000 * 0.01 + 800 * 0.50) / 1e6) < 1e-12, h
    # a 1-hour cache write costs twice the base input price, not the 5-minute 1.25x
    one_h = u(cache_creation_input_tokens=1000,
              cache_creation=NS(ephemeral_1h_input_tokens=1000, ephemeral_5m_input_tokens=0))
    assert abs(usage.cost("claude-sonnet-5-5", one_h) - 1000 * 4.00 / 1e6) < 1e-12
    mixed = u(cache_creation_input_tokens=1000,
              cache_creation=NS(ephemeral_1h_input_tokens=400, ephemeral_5m_input_tokens=600))
    assert abs(usage.cost("claude-sonnet-5-5", mixed) - (400 * 4.00 + 600 * 2.50) / 1e6) < 1e-12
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

"""SQLite layer: plain sqlite3 + schema.sql, no ORM."""

import json
import os
import sqlite3
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")

# Every column of posts except id. upsert_post() nulls out anything the caller
# doesn't pass, so a --force redo can never mix old and new data in one row.
POST_COLUMNS = (
    "url", "shortcode", "reviewer_handle", "upload_date", "duration_seconds",
    "caption", "transcript", "transcript_engine", "low_content", "status",
    "error", "fetched_at", "raw_metadata",
)


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(os.environ.get("REELS_DB", "reels.db"))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # user_version 0 means a fresh file; schema.sql creates the tables and
    # stamps the current version. posts migrations must be additive
    # (ALTER TABLE); extractions may be rebuilt, it's re-derivable.
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        conn.executescript(SCHEMA.read_text())
    elif version in (1, 2, 3, 4, 5):
        # v2 widened extractions.location_source; v3 added name_source;
        # v4 added recommendation + total_price_if_stated; v5 split
        # extractions into a per-run parent and a per-restaurant child
        # (mentions), so one reel can name several restaurants; v6 added
        # rank for countdown-style round-ups. SQLite can't alter a CHECK
        # constraint or restructure a table in place, so rebuild the
        # derived layer and run `ingest reextract`.
        conn.executescript(
            "DROP TABLE IF EXISTS items; DROP TABLE IF EXISTS mentions; "
            "DROP TABLE IF EXISTS extractions;\n" + SCHEMA.read_text()
        )
    elif version in (6, 7):
        # v7 adds the items table, v8 adds extractions.content_type — both
        # purely additive, so no rebuild: existing extractions keep working,
        # they just predate the new fields. Re-extracting a post fills them.
        conn.execute("ALTER TABLE extractions ADD COLUMN content_type TEXT")
        conn.executescript(SCHEMA.read_text())
    return conn


def upsert_post(conn: sqlite3.Connection, **fields) -> int:
    """Insert a post, or replace the existing row with the same shortcode.

    Returns the post id.
    """
    row = {col: fields.get(col) for col in POST_COLUMNS}
    row["low_content"] = int(bool(row["low_content"]))
    cols = ", ".join(row)
    placeholders = ", ".join(f":{c}" for c in row)
    updates = ", ".join(f"{c} = excluded.{c}" for c in row if c != "shortcode")
    post_id = conn.execute(
        f"INSERT INTO posts ({cols}) VALUES ({placeholders}) "
        f"ON CONFLICT(shortcode) DO UPDATE SET {updates} RETURNING id",
        row,
    ).fetchone()[0]
    conn.commit()
    return post_id


def post_ok(conn: sqlite3.Connection, shortcode: str) -> bool:
    """True if this shortcode was already ingested successfully (batch skip)."""
    return conn.execute(
        "SELECT 1 FROM posts WHERE shortcode = ? AND status = 'ok'", (shortcode,)
    ).fetchone() is not None


def insert_extraction(conn: sqlite3.Connection, post_id: int, model: str,
                      data: dict, raw_response: str, extracted_at: str) -> int:
    """Append a new extraction run and its restaurant mentions (0 or more).
    Old runs are kept on purpose — they let you compare results across
    prompt/model versions after `ingest reextract`. Returns the extraction id."""
    extraction_id = conn.execute(
        """INSERT INTO extractions
           (post_id, model, honesty_score, sponsorship_disclosed, content_type,
            raw_response, extracted_at)
           VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
        (post_id, model, data.get("honesty_score"),
         int(bool(data.get("sponsorship_disclosed"))), data.get("content_type"),
         raw_response, extracted_at),
    ).fetchone()[0]
    for m in data.get("mentions") or []:
        items = m.get("items") or []
        # dishes JSON is kept in sync from items so the tracker exports and
        # older queries keep working; items is the richer source of truth
        dishes = [{"name": i.get("item"),
                   "verdict": i.get("verbatim_quote") or i.get("stance"),
                   "price_if_stated": i.get("price_if_stated")}
                  for i in items if i.get("item")]
        mention_id = conn.execute(
            """INSERT INTO mentions
               (extraction_id, restaurant_name, location_text, city, dishes,
                overall_verdict, rating_if_stated, notable_quote, location_source,
                name_source, recommendation, total_price_if_stated, mention_type,
                rank, confidence)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (extraction_id, m.get("restaurant_name"), m.get("location_text"),
             m.get("city"), json.dumps(dishes),
             m.get("overall_verdict"), m.get("rating_if_stated"),
             m.get("notable_quote"), m.get("location_source"), m.get("name_source"),
             m.get("recommendation"), m.get("total_price_if_stated"),
             m.get("mention_type"), m.get("rank"), m.get("confidence")),
        ).fetchone()[0]
        for i in items:
            conn.execute(
                """INSERT INTO items
                   (mention_id, item, item_type, stance, verbatim_quote,
                    evidence, price_if_stated, named, actionable, condition)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (mention_id, i.get("item"), i.get("item_type"), i.get("stance"),
                 i.get("verbatim_quote"), json.dumps(i.get("evidence") or []),
                 i.get("price_if_stated"), int(bool(i.get("named"))),
                 int(bool(i.get("actionable"))), i.get("condition")),
            )
    conn.commit()
    return extraction_id

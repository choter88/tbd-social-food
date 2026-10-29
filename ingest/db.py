"""SQLite layer: plain sqlite3 + schema.sql, no ORM."""

import json
import os
import sqlite3
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")

# v16: the raw_metadata fields something reads, as posts columns (see
# meta_fields), with their declared types for the migration.
META_COLUMNS = (
    ("username", "TEXT"), ("full_name", "TEXT"), ("location_pk", "TEXT"),
    ("location_name", "TEXT"), ("location_lat", "REAL"), ("location_lng", "REAL"),
)

# Every column of posts except id. upsert_post() nulls out anything the caller
# doesn't pass, so a --force redo can never mix old and new data in one row.
POST_COLUMNS = (
    "url", "shortcode", "reviewer_handle", "upload_date", "duration_seconds",
    "caption", "transcript", "transcript_engine", "low_content", "status",
    "error", "fetched_at", "raw_metadata", "segments", "language",
    *(c for c, _ in META_COLUMNS),
)


# Reconstruct per-creator collection state from the posts we already have.
# The watermark is the newest reel by upload date, which is what a fresh
# collection run would have recorded.
BACKFILL_CREATORS = """
INSERT OR IGNORE INTO creators
  (handle, first_seen_at, last_run_at, latest_shortcode, last_run_found, total_found)
SELECT p.reviewer_handle,
       MIN(p.fetched_at),
       MAX(p.fetched_at),
       (SELECT p2.shortcode FROM posts p2
         WHERE p2.reviewer_handle = p.reviewer_handle
         ORDER BY p2.upload_date DESC, p2.id DESC LIMIT 1),
       0,
       COUNT(*)
  FROM posts p
 WHERE p.reviewer_handle IS NOT NULL AND p.reviewer_handle != ''
 GROUP BY p.reviewer_handle
"""


LANGUAGE_COLUMNS = (
    ("posts", "language"),
    ("mentions", "restaurant_name_native"), ("mentions", "cuisine"),
    ("mentions", "notable_quote_en"), ("mentions", "overall_verdict_en"),
    ("items", "item_en"), ("items", "verbatim_quote_en"),
)


def _add_column(conn: sqlite3.Connection, table: str, col: str, decl: str) -> None:
    if col not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def connect() -> sqlite3.Connection:
    from .geocode import place_key

    conn = sqlite3.connect(os.environ.get("REELS_DB", "reels.db"))
    conn.row_factory = sqlite3.Row
    # places are keyed by geocode.place_key, which strips accents and
    # punctuation; SQL that rebuilt it with lower(trim()) missed one pinned
    # mention in five ("Moo's Café" is stored as "moo s cafe"). Join with
    # place_key(m.restaurant_name, m.city) instead.
    conn.create_function("place_key", 2, place_key, deterministic=True)
    conn.execute("PRAGMA foreign_keys = ON")
    # A run writes for hours while you query the same file to watch it. On
    # SQLite's defaults that is a race: readers block the writer and the
    # writer fails INSTANTLY, which killed an eight-hour run mid-extraction.
    # WAL lets readers and the writer coexist; busy_timeout covers the brief
    # exclusive moments WAL still needs (checkpoints).
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    # user_version 0 means a fresh file; schema.sql creates the tables and
    # stamps the current version. posts migrations must be additive
    # (ALTER TABLE); extractions may be rebuilt, it's re-derivable.
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if 0 < version < 14:
        # v14 is the language layer: one column on posts, four on mentions,
        # two on items. Added first, for every older file -- each branch
        # below ends by stamping the current version, and CREATE TABLE IF
        # NOT EXISTS never adds a column to a table that already exists.
        # Idempotent, so a run killed halfway starts again cleanly.
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table, col in LANGUAGE_COLUMNS:
            if table in tables:
                _add_column(conn, table, col, "TEXT")
    if 0 < version < 16:
        # v16 promotes raw_metadata's handle, display name and location tag
        # to posts columns, the same way: for every older file, idempotent.
        # Only the columns -- filling them parses every stored blob, which
        # is `ingest slim-metadata`'s job, in batches, not every connect's.
        for col, decl in META_COLUMNS:
            _add_column(conn, "posts", col, decl)
    if 0 < version < 17 and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'places'").fetchone():
        # v17: who set a place's display name ('review': the pin review). The same way, idempotent.
        _add_column(conn, "places", "name_source", "TEXT")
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
    elif version == 9:
        # v10 adds the places table; CREATE TABLE IF NOT EXISTS covers it.
        conn.executescript(SCHEMA.read_text())
    elif version == 10:
        # v11 adds posts.attempts. Additive, and CREATE TABLE IF NOT EXISTS
        # will not add a column to a table that already exists.
        conn.execute("ALTER TABLE posts ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        conn.executescript(SCHEMA.read_text())
    elif version in (11, 12):
        # v12 adds posts.segments plus the two frames tables; v13 adds the
        # candidates table plus two creators columns. Additive, and CREATE
        # TABLE IF NOT EXISTS will not add a column to an existing table.
        # Column adds are idempotent: ALTER TABLE is not part of the version
        # stamp's transaction, so a run killed between them must be able to
        # start again without hitting "duplicate column".
        if version == 11:
            _add_column(conn, "posts", "segments", "TEXT")
        # A real v11/v12 file has creators (v9); the schema script creates
        # it, columns included, if a stripped-down one does not.
        conn.executescript(SCHEMA.read_text())
        _add_column(conn, "creators", "city", "TEXT")
        _add_column(conn, "creators", "avatar_path", "TEXT")
    elif version == 13:
        # v14, the language layer: its columns are added above.
        conn.executescript(SCHEMA.read_text())
    elif version == 14:
        # v15 adds the embeds table; CREATE TABLE IF NOT EXISTS covers it.
        conn.executescript(SCHEMA.read_text())
    elif version in (15, 16):
        # v16, the promoted metadata fields, and v17, places.name_source: their columns are added above.
        conn.executescript(SCHEMA.read_text())
    elif version == 8:
        # v9 adds the creators table; CREATE TABLE IF NOT EXISTS covers it.
        conn.executescript(SCHEMA.read_text())
        # Seed it from posts already ingested, so creators harvested before
        # this table existed are treated as known (incremental) rather than
        # brand new (deep re-scrape of 200 reels each).
        conn.execute(BACKFILL_CREATORS)
        conn.commit()
    # url_ok() runs once per pending URL, thousands of times a run.
    conn.execute("CREATE INDEX IF NOT EXISTS posts_url ON posts(url)")
    # The latest extraction of a post, its mentions, their items: asked once
    # per reel by frames_todo (latest_items, frame_state) and the exports.
    # Without these each lookup scanned the table -- `frames_todo` ran for
    # more than fifteen minutes on 14k posts without finishing.
    conn.execute("CREATE INDEX IF NOT EXISTS extractions_post ON extractions(post_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS mentions_extraction ON mentions(extraction_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS items_mention ON items(mention_id)")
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


# What raw_metadata leaves out (v16): the parts that are big and that nothing
# reads. Measured 2026-10-15 they made raw_metadata 80% of reels.db. Most are
# signed CDN URLs, dead within days of the fetch: every rendition of the video
# and its thumbnail, and the DASH manifest that lists them again. The rest is
# the creator's own profile timeline -- other posts, with their media -- which
# the reel page inlines into the post's user object, so every post repeated it.
BULKY_META = ("formats", "thumbnails", "requested_formats", "requested_downloads")  # yt-dlp's
BULKY_IG = ("image_versions2", "video_versions", "video_dash_manifest", "display_uri")
BULKY_IG_USER = ("polaris_ordered_timeline_connection", "profile_pic_url",
                 "profile_image_uri")


def slim_meta(meta: dict) -> dict:
    """`meta` without the BULKY_* keys. Everything else stays as fetched --
    caption, tags, coauthors, location, music, counts -- in the same order,
    so slimming a slimmed blob changes nothing."""
    out = {k: v for k, v in meta.items() if k not in BULKY_META}
    ig = out.get("ig")
    if isinstance(ig, dict):
        out["ig"] = ig = {k: v for k, v in ig.items() if k not in BULKY_IG}
        if isinstance(ig.get("user"), dict):
            ig["user"] = {k: v for k, v in ig["user"].items() if k not in BULKY_IG_USER}
    return out


def meta_fields(meta: dict) -> dict:
    """The posts columns that come from a reel's metadata: the v16 fields read
    out of it, and raw_metadata itself, slimmed. Both the fetch and
    slim_posts write through this, so a backfilled row reads like a new one."""
    ig = meta.get("ig") if isinstance(meta.get("ig"), dict) else {}
    loc = ig.get("location") if isinstance(ig.get("location"), dict) else {}
    pk = loc.get("pk")
    return {
        # yt-dlp's names, which reelpage.to_meta kept: 'channel' is the
        # @username, 'uploader' the display name
        "username": meta.get("channel"),
        "full_name": meta.get("uploader"),
        # Text, as Instagram sends the newer ones: 18 digits is past what a
        # JavaScript number holds exactly (122097386270017030)
        "location_pk": None if pk is None else str(pk),
        "location_name": loc.get("name"),
        "location_lat": loc.get("lat"),
        "location_lng": loc.get("lng"),
        "raw_metadata": json.dumps(slim_meta(meta)),
    }


def slim_posts(conn: sqlite3.Connection, batch: int = 200, dry_run: bool = False,
               say=None) -> dict:
    """Bring rows written before v16 in line with new ones: fill the v16
    columns from raw_metadata and drop its bulky parts.

    Safe beside a live `ingest run`. Each batch is read and rewritten inside
    one short write transaction, so a row the run rewrites meanwhile is never
    put back to what it held before, and the run's busy_timeout covers the
    wait. Resumable: a row that is already slim compares equal and is left
    alone, so a rerun -- after a kill, or for rows an older checkout wrote
    since -- rewrites only what still needs it.

    Returns {rows, changed, unreadable, before, after}: before/after are the
    bytes of raw_metadata across the rows read.
    """
    if batch < 1:
        raise ValueError(f"batch must be at least 1, not {batch}")
    stats = {"rows": 0, "changed": 0, "unreadable": 0, "before": 0, "after": 0}
    cols = [c for c, _ in META_COLUMNS] + ["raw_metadata"]
    sets = ", ".join(f"{c} = :{c}" for c in cols)
    # Without secure_delete a freed page keeps its old bytes, and the nightly
    # snapshot (backup.sh: the backup API copies every page, free or not,
    # then gzips) stays as big as before until a VACUUM. Zeroed, they gzip
    # to nothing.
    secure = conn.execute("PRAGMA secure_delete").fetchone()[0]
    conn.execute("PRAGMA secure_delete = ON")
    conn.commit()   # BEGIN IMMEDIATE cannot start inside an open transaction
    last = 0
    try:
        while True:
            if not dry_run:
                conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    f"SELECT id, {', '.join(cols)} FROM posts "
                    "WHERE id > ? AND raw_metadata IS NOT NULL ORDER BY id LIMIT ?",
                    (last, batch)).fetchall()
                todo = []
                for r in rows:
                    try:
                        new = meta_fields(json.loads(r["raw_metadata"]))
                    except ValueError:
                        stats["unreadable"] += 1   # left exactly as it is
                        continue
                    stats["before"] += len(r["raw_metadata"].encode())
                    stats["after"] += len(new["raw_metadata"].encode())
                    if any(new[c] != r[c] for c in cols):
                        todo.append({**new, "id": r["id"]})
                if todo and not dry_run:
                    conn.executemany(f"UPDATE posts SET {sets} WHERE id = :id", todo)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            stats["rows"] += len(rows)
            stats["changed"] += len(todo)
            if len(rows) < batch:
                return stats
            last = rows[-1]["id"]
            if say and stats["rows"] % 5000 < batch:
                say(f"  {stats['rows']} rows read, {stats['changed']} "
                    f"{'to rewrite' if dry_run else 'rewritten'}")
    finally:
        conn.execute(f"PRAGMA secure_delete = {('OFF', 'ON', 'FAST')[secure]}")


# Some reels never come back: deleted, restricted, or served without any
# playable format. Retrying them every night forever costs a request each
# and keeps the pending count permanently above zero, which hides whether
# there is real work left.
MAX_ATTEMPTS = 3


def bump_attempts(conn: sqlite3.Connection, shortcode: str) -> int:
    """Record a failed try. Returns the new count."""
    row = conn.execute(
        "UPDATE posts SET attempts = attempts + 1 WHERE shortcode = ? "
        "RETURNING attempts", (shortcode,)).fetchone()
    conn.commit()
    return row[0] if row else 0


def fetch_failed_before(conn: sqlite3.Connection, shortcode: str) -> bool:
    """True if this reel has been tried and failed: drawing it again is a
    retry, and its page says little about whether the session is healthy."""
    return conn.execute(
        "SELECT 1 FROM posts WHERE shortcode = ? AND status = 'fetch_failed'",
        (shortcode,)).fetchone() is not None


def post_exhausted(conn: sqlite3.Connection, shortcode: str) -> bool:
    """True if this reel has failed MAX_ATTEMPTS times and should be left
    alone. `--force` ignores this."""
    return conn.execute(
        "SELECT 1 FROM posts WHERE shortcode = ? AND status = 'fetch_failed' "
        "AND attempts >= ?", (shortcode, MAX_ATTEMPTS)).fetchone() is not None


def url_ok(conn: sqlite3.Connection, url: str) -> bool:
    """True if a reel fetched from this URL was ingested -- under whatever
    shortcode it turned out to have. Some links are aliases Instagram
    redirects to the reel's real code (/reel/BIYiEyxAB5b/ -> DccQ-6Bo572);
    keyed on the alias alone, such a URL never looks done and is fetched
    again every time it is drawn."""
    return conn.execute(
        "SELECT 1 FROM posts WHERE url = ? AND status = 'ok'", (url,)
    ).fetchone() is not None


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
                rank, confidence, restaurant_name_native, cuisine,
                notable_quote_en, overall_verdict_en)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               RETURNING id""",
            (extraction_id, m.get("restaurant_name"), m.get("location_text"),
             m.get("city"), json.dumps(dishes),
             m.get("overall_verdict"), m.get("rating_if_stated"),
             m.get("notable_quote"), m.get("location_source"), m.get("name_source"),
             m.get("recommendation"), m.get("total_price_if_stated"),
             m.get("mention_type"), m.get("rank"), m.get("confidence"),
             m.get("restaurant_name_native"), m.get("cuisine"),
             m.get("notable_quote_en"), m.get("overall_verdict_en")),
        ).fetchone()[0]
        for i in items:
            conn.execute(
                """INSERT INTO items
                   (mention_id, item, item_type, stance, verbatim_quote,
                    evidence, price_if_stated, named, actionable, condition,
                    item_en, verbatim_quote_en)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (mention_id, i.get("item"), i.get("item_type"), i.get("stance"),
                 i.get("verbatim_quote"), json.dumps(i.get("evidence") or []),
                 i.get("price_if_stated"), int(bool(i.get("named"))),
                 int(bool(i.get("actionable"))), i.get("condition"),
                 i.get("item_en"), i.get("verbatim_quote_en")),
            )
    conn.commit()
    return extraction_id


def known_shortcodes(conn: sqlite3.Connection) -> set[str]:
    """Every shortcode already in the database, ingested or failed.

    Collection stops when it reaches these: a profile is newest-first, so
    running into reels we already have means we have caught up.
    """
    return {r[0] for r in conn.execute("SELECT shortcode FROM posts")}


def creator_state(conn: sqlite3.Connection, handle: str) -> sqlite3.Row | None:
    """Previous collection state for a handle, or None if never harvested."""
    return conn.execute(
        "SELECT * FROM creators WHERE handle = ?", (handle,)).fetchone()


def upload_dates(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Every ingested reel's upload date (YYYY-MM-DD), per creator, oldest
    first -- what a creator's posting rate is read from. One scan rather
    than one query per handle: posts has no index on reviewer_handle."""
    out: dict[str, list[str]] = {}
    for handle, d in conn.execute(
            "SELECT reviewer_handle, upload_date FROM posts "
            "WHERE upload_date IS NOT NULL AND reviewer_handle IS NOT NULL "
            "ORDER BY upload_date"):
        out.setdefault(handle, []).append(d)
    return out


def record_creator_run(conn: sqlite3.Connection, handle: str, latest_shortcode,
                       found: int, at: str) -> None:
    """Save the watermark and counts for a collection run."""
    conn.execute(
        """INSERT INTO creators
             (handle, first_seen_at, last_run_at, latest_shortcode,
              last_run_found, total_found)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(handle) DO UPDATE SET
             last_run_at = excluded.last_run_at,
             -- keep the old watermark when a run finds nothing new
             latest_shortcode = COALESCE(excluded.latest_shortcode,
                                         creators.latest_shortcode),
             last_run_found = excluded.last_run_found,
             total_found = creators.total_found + excluded.last_run_found""",
        (handle, at, at, latest_shortcode, found, found),
    )
    conn.commit()


def places_to_geocode(conn: sqlite3.Connection, redo: bool = False) -> list[dict]:
    """Distinct restaurants worth geocoding, most-reviewed first.

    Merged on a normalized name+city so a place four creators reviewed is
    resolved once. Picks the longest location_text seen for it -- if any
    creator said the street address out loud, that is the one worth querying
    with. Skips anything already resolved unless `redo`.
    """
    from .geocode import place_key

    rows = conn.execute(
        """SELECT m.restaurant_name AS name, m.city AS city, m.location_text AS loc,
                  m.restaurant_name_native AS native
             FROM mentions m
             JOIN extractions e ON e.id = m.extraction_id
            WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = e.post_id)
              AND m.restaurant_name IS NOT NULL AND m.restaurant_name != ''""").fetchall()
    done = set()
    if not redo:
        done = {r[0] for r in conn.execute(
            "SELECT place_key FROM places WHERE resolved_at IS NOT NULL")}

    merged: dict[str, dict] = {}
    for r in rows:
        key = place_key(r["name"], r["city"])
        if key in done:
            continue
        cur = merged.setdefault(key, {"place_key": key, "name": r["name"],
                                      "city": r["city"], "loc": r["loc"], "n": 0,
                                      "native": None})
        cur["n"] += 1
        cur["native"] = cur["native"] or r["native"]
        # prefer the most specific location any creator gave for this place
        if len(r["loc"] or "") > len(cur["loc"] or ""):
            cur["loc"] = r["loc"]
    return sorted(merged.values(), key=lambda p: -p["n"])


# A pin that moves farther than this is somewhere else: the phone and website
# looked up at the old one belong to whatever stood there.
MOVED_KM = 0.15


def save_place(conn: sqlite3.Connection, key: str, name: str, city: str | None,
               got: dict, at: str) -> None:
    """Upsert one geocoding result. Committed immediately: a killed run should
    lose at most the place in flight, never the ones already resolved.

    Contacts are looked up once, by the pin (places_for_contacts). When the
    pin moves past MOVED_KM, or is taken away, they are cleared with it, so
    the next `ingest contacts` asks again at the new one."""
    from .geocode import km

    old = conn.execute("SELECT lat, lon FROM places WHERE place_key = ?", (key,)).fetchone()
    moved = bool(old and old[0] is not None and (
        got.get("lat") is None or km(old[0], old[1], got["lat"], got["lon"]) > MOVED_KM))
    conn.execute(
        """INSERT INTO places
             (place_key, name, display_name, city, street_address, lat, lon,
              precision, source, match_score, flag, query, resolved_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(place_key) DO UPDATE SET
             name = excluded.name, display_name = excluded.display_name,
             city = excluded.city, street_address = excluded.street_address,
             lat = excluded.lat, lon = excluded.lon,
             precision = excluded.precision, source = excluded.source,
             match_score = excluded.match_score, flag = excluded.flag,
             query = excluded.query, resolved_at = excluded.resolved_at""",
        (key, name, got.get("display_name"), got.get("city") or city,
         got.get("street_address"), got.get("lat"), got.get("lon"),
         got.get("precision") or "none", got.get("source"), got.get("match_score"),
         got.get("flag"), got.get("query"), at),
    )
    if moved:
        conn.execute("UPDATE places SET tel = NULL, web = NULL, contact_name = NULL, contacts_at = NULL "
                     "WHERE place_key = ?", (key,))
    conn.commit()


def all_places(conn: sqlite3.Connection) -> list[dict]:
    """Every places row, for geocode.corpus()."""
    return [dict(r) for r in conn.execute(
        """SELECT place_key, name, city, lat, lon, flag, query, source
             FROM places""")]


def creator_metros(conn: sqlite3.Connection) -> dict:
    """{handle: metro slug} for every creator discovery recorded one for."""
    return dict(conn.execute(
        "SELECT handle, city FROM creators WHERE city IS NOT NULL AND city != ''").fetchall())


def mention_evidence(conn: sqlite3.Connection) -> list[dict]:
    """Every mention in a post's latest extraction, with what geocode's rescue
    reads about its reel: who posted it, and its Instagram location tag.

    Each is {key (its place_key), name, city, loc, native, type
    (mention_type), content (the extraction's content_type), post, handle,
    tag (geocode.ig_tag(), or None)}.
    """
    from .geocode import ig_tag, place_key

    rows = conn.execute(
        """SELECT m.restaurant_name AS name, m.city AS city, m.location_text AS loc,
                  m.restaurant_name_native AS native, m.mention_type AS type,
                  e.content_type AS content, p.id AS post, p.reviewer_handle AS reviewer,
                  CASE WHEN json_valid(p.raw_metadata)
                       THEN json_extract(p.raw_metadata, '$.channel') END AS channel,
                  CASE WHEN json_valid(p.raw_metadata)
                       THEN json_extract(p.raw_metadata, '$.ig.location') END AS tag
             FROM mentions m
             JOIN extractions e ON e.id = m.extraction_id
             JOIN posts p ON p.id = e.post_id
            WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = e.post_id)
              AND m.restaurant_name IS NOT NULL AND m.restaurant_name != ''""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        channel, reviewer = d.pop("channel"), d.pop("reviewer")
        d["handle"] = channel or reviewer    # yt-dlp's 'channel' is the @username, as cli._handle reads it
        d["key"] = place_key(d["name"], d["city"])
        d["tag"] = ig_tag(d["tag"])
        out.append(d)
    return out


def places_for_contacts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Places with a real street address and no contact lookup yet.

    Only exact-address places are eligible: looking up contacts for a pin we
    are unsure of compounds one uncertainty with another.
    """
    return conn.execute(
        """SELECT place_key, name, display_name, street_address
             FROM places
            WHERE lat IS NOT NULL
              AND precision IN ('poi', 'rooftop')
              AND street_address IS NOT NULL AND street_address != ''
              AND contacts_at IS NULL
            ORDER BY place_key""").fetchall()


def save_contacts(conn: sqlite3.Connection, key: str, rec: dict | None, at: str) -> None:
    """Store a contact lookup. A miss is recorded too (contacts_at set, tel/web
    empty) so a rerun doesn't ask again for something OSM simply doesn't have."""
    conn.execute(
        "UPDATE places SET tel = ?, web = ?, contact_name = ?, contacts_at = ? "
        "WHERE place_key = ?",
        ((rec or {}).get("tel"), (rec or {}).get("web"),
         (rec or {}).get("matched"), at, key),
    )
    conn.commit()


def save_dish_frames(conn: sqlite3.Connection, post_id: int, rows: list[dict],
                     hero: dict, venue: dict, model: str, at: str) -> None:
    """Every frame row for one post, in one transaction.

    All-or-nothing on purpose: `ingest frames` treats the presence of these
    rows as "this post is done", so a half-written post must look untouched
    and be redone rather than look finished and be wrong.
    """
    with conn:
        conn.execute("DELETE FROM dish_frames WHERE item_id IN "
                     "(SELECT id FROM items WHERE mention_id IN "
                     " (SELECT m.id FROM mentions m JOIN extractions e "
                     "  ON e.id = m.extraction_id WHERE e.post_id = ?))",
                     (post_id,))
        conn.executemany(
            "INSERT INTO dish_frames (item_id, t, confidence, shown, why, "
            "model, path, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(r["item_id"], r["t"], r["confidence"], int(bool(r["shown"])),
              r.get("why"), model, r.get("path"), at) for r in rows])
        conn.execute(
            "INSERT INTO post_frames (post_id, hero_t, hero_conf, venue_t, "
            "venue_conf, model, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(post_id) DO UPDATE SET hero_t = excluded.hero_t, "
            "hero_conf = excluded.hero_conf, venue_t = excluded.venue_t, "
            "venue_conf = excluded.venue_conf, model = excluded.model, "
            "created_at = excluded.created_at",
            (post_id, hero.get("t"), hero.get("confidence"), venue.get("t"),
             venue.get("confidence"), model, at))


def latest_items(conn: sqlite3.Connection, post_id: int) -> list[sqlite3.Row]:
    """The dish and drink items of this post's most recent extraction, in a
    stable order. The venue-overall item (item_type 'venue') is excluded --
    it is a take on the place, not something a frame can show."""
    return conn.execute(
        """SELECT i.id, i.item, i.verbatim_quote
             FROM items i
             JOIN mentions m ON m.id = i.mention_id
             JOIN extractions e ON e.id = m.extraction_id
            WHERE e.post_id = ?
              AND e.id = (SELECT MAX(id) FROM extractions WHERE post_id = ?)
              AND i.item_type IN ('dish', 'drink')
              AND i.item IS NOT NULL AND i.item != ''
            ORDER BY i.id""", (post_id, post_id)).fetchall()


def frame_state(conn: sqlite3.Connection, post_id: int) -> dict:
    """What a run needs to decide whether this post still wants a model call:
    whether it has a post_frames row, and how many of its current items have
    no dish_frames row. Re-extraction mints new item ids, so a post that was
    done before and re-extracted since comes back with missing_items > 0."""
    has = conn.execute("SELECT 1 FROM post_frames WHERE post_id = ?",
                       (post_id,)).fetchone() is not None
    items = latest_items(conn, post_id)
    if not items:
        return {"has_post_frames": has, "missing_items": 0}
    done = {r[0] for r in conn.execute(
        "SELECT item_id FROM dish_frames WHERE item_id IN (%s)"
        % ",".join("?" * len(items)), [i["id"] for i in items])}
    return {"has_post_frames": has,
            "missing_items": sum(1 for i in items if i["id"] not in done)}


def exhaust(conn: sqlite3.Connection, shortcode: str) -> None:
    """Give up on a reel now rather than after MAX_ATTEMPTS: an image post
    will not grow a video, nor an age-gated one open up, by being asked
    again."""
    conn.execute("UPDATE posts SET attempts = ? WHERE shortcode = ?",
                 (MAX_ATTEMPTS, shortcode))
    conn.commit()

# --- creator discovery -------------------------------------------------------

CANDIDATE_FIELDS = ("status", "reason", "prefilter", "profile", "avatar_path",
                    "followers", "scores", "disclosure_rate", "updated_at")


def upsert_candidate(conn: sqlite3.Connection, handle: str, city: str,
                     source: dict, at: str) -> None:
    """Record that a search surfaced `handle` for `city`.

    A handle named by several pages merges into one row: sources are keyed
    by URL, endorsements are recounted from them (+1 recommended, -1
    called_out). A rerun never resets `status` -- a candidate already
    dropped or fetched stays that way and just gains a source.
    """
    row = conn.execute("SELECT sources FROM candidates WHERE handle = ? AND city = ?",
                       (handle, city)).fetchone()
    sources = json.loads(row["sources"]) if row else []
    if source["url"] not in {s["url"] for s in sources}:
        sources.append({k: source.get(k) for k in ("url", "quote", "polarity", "angle")})
    endorsements = sum(1 if s["polarity"] == "recommended" else -1 for s in sources)
    conn.execute(
        """INSERT INTO candidates (handle, city, sources, endorsements, status, updated_at)
           VALUES (?, ?, ?, ?, 'found', ?)
           ON CONFLICT(handle, city) DO UPDATE SET
             sources = excluded.sources,
             endorsements = excluded.endorsements,
             updated_at = excluded.updated_at""",
        (handle, city, json.dumps(sources, ensure_ascii=False), endorsements, at))


def candidates(conn: sqlite3.Connection, city: str, *statuses: str) -> list[sqlite3.Row]:
    """Candidates for one metro in any of `statuses`, best-endorsed first."""
    marks = ",".join("?" * len(statuses))
    return conn.execute(
        f"SELECT * FROM candidates WHERE city = ? AND status IN ({marks}) "
        "ORDER BY endorsements DESC, handle", (city, *statuses)).fetchall()


def set_candidate(conn: sqlite3.Connection, handle: str, city: str, **fields) -> None:
    """Update stage results on one candidate row. Caller commits."""
    bad = set(fields) - set(CANDIDATE_FIELDS)
    if bad:
        raise ValueError(f"unknown candidate fields: {sorted(bad)}")
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE candidates SET {sets} WHERE handle = ? AND city = ?",
                 (*fields.values(), handle, city))


def mark_creator_kept(conn: sqlite3.Connection, handle: str, city: str,
                      avatar_path: str | None, at: str) -> None:
    """Give a kept candidate its creators row (or update the existing one)
    with the metro and avatar. Collection state is untouched: a creator we
    already harvest just learns which city it was picked for."""
    conn.execute(
        """INSERT INTO creators (handle, first_seen_at, last_run_found, total_found)
           VALUES (?, ?, 0, 0) ON CONFLICT(handle) DO NOTHING""", (handle, at))
    conn.execute("UPDATE creators SET city = ?, avatar_path = ? WHERE handle = ?",
                 (city, avatar_path, handle))

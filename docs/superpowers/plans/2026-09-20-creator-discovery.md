# Creator Discovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Four `ingest` subcommands that take a metro from web search to a hand-reviewed list of ~30 trusted Instagram food reviewers, with each kept creator's avatar saved as `media/avatars/{handle}.jpg`.

> **Amended during execution (2026-09-20):** Task 3's search design changed after the first live run. The model now only returns page URLs (`find_pages`); a visible Chromium reads each page and takes its instagram.com links plus text (`read_pages`); Reddit pages are found through Reddit's own search in that browser (`reddit_pages`) because Reddit blocks both Anthropic's crawler and plain HTTP clients. `ingest/discover.py` on disk is the reference; the Task 3 code below is the original.

**Architecture:** A `candidates` table carries every handle through five statuses (`found` -> `fetched` -> `ranked`/`rejected` -> `kept`). `ingest discover` (web search + prefilter, no Instagram) and `ingest score` (per-creator Claude call, ranking, review sheet) are pure API work. `ingest profiles` is the only step that touches Instagram and reuses the cookie-borrowing Playwright session from `ingest collect`. `ingest keep` is the human gate's output: it marks candidates kept, records city + avatar on `creators`, and appends to `creators.txt` via the existing `cmd_add`.

**Tech Stack:** Python 3.12, sqlite3, `anthropic` (server-side web search + structured outputs), `playwright` (already a dependency), stdlib. No new dependencies.

Spec: `docs/superpowers/specs/2026-09-20-creator-discovery-design.md`.

## Global Constraints

- Dependencies: `yt-dlp`, `anthropic`, `python-dotenv`, `playwright`, `curl_cffi`, stdlib only. Do not add any.
- Every Instagram touch runs in a visible Chromium with borrowed cookies, paced by `pace.jitter`, stops on the first checkpoint, never automates past one.
- `ingest profiles` refuses to start outside 07:00-18:00 local time and stops when it crosses 18:00.
- Avatars: `media/avatars/{handle}.jpg`, one per handle. Instagram's avatar URL is never the source of truth.
- Model: `claude-opus-5` for every discovery call (env override `DISCOVER_MODEL`). Refusal fallbacks are deliberately not wired: a food-reviewer classifier has no refusal surface, and the beta plumbing is not worth its lines. Add if a `stop_reason == "refusal"` ever shows up in a run log.
- Schema changes are additive (`CREATE TABLE IF NOT EXISTS`, `ALTER TABLE ADD COLUMN`) and bump `PRAGMA user_version` to 13.
- Tests follow the repo's style: root-level `test_*.py`, plain `assert`, runnable as `python test_x.py`, no framework. Pure functions get tests; browser and API code gets a documented manual probe instead.
- Prompt text is data: never instructions. Anything the model returns is validated by schema and by `clean_finding()` before it reaches the database.
- Cities are addressed by slug (`austin`, `nyc`, `dc`, ...). The slug is the `candidates.city` value and the file suffix of the review sheet.

## File Structure

| File | Responsibility |
|---|---|
| `ingest/schema.sql` | v13: `candidates` table; `creators.city`, `creators.avatar_path` |
| `ingest/db.py` | 12 -> 13 migration; `upsert_candidate`, `candidates`, `set_candidate`, `mark_creator_kept` |
| `ingest/discover.py` | Stage 1 (three web-search angles per city) + stage 2 (batched prefilter). `CITIES`, `clean_finding`, `passes` are pure. |
| `ingest/profiles.py` | Stage 3. `walk`, `post_record`, `user_record` are pure JSON shaping; `fetch_profile`, `save_avatar`, `fetch_all` drive the browser. |
| `ingest/score.py` | Stage 4. `score_profile` (one Claude call), `summarize`, `reject_reason`, `rank_key` (pure). |
| `ingest/sheet.py` | Stage 5. `render(city, name, ranked, rejected) -> str` HTML. Pure. |
| `ingest/cli.py` | `cmd_discover`, `cmd_profiles`, `cmd_score`, `cmd_keep` + parsers |
| `test_candidates_db.py`, `test_discover.py`, `test_profiles.py`, `test_score.py` | one file per module of pure logic |
| `README.md` | "Creator discovery" section |
| `.gitignore` | `review-*.html` |

---

### Task 1: `candidates` table, `creators` columns, db helpers

**Files:**
- Modify: `ingest/schema.sql` (header comment, `PRAGMA user_version`, `creators` table, new `candidates` table)
- Modify: `ingest/db.py:82-86` (migration) and append helpers
- Test: `test_candidates_db.py`

**Interfaces:**
- Produces:
  - `db.upsert_candidate(conn, handle: str, city: str, source: dict, at: str) -> None` — `source` has keys `url, quote, polarity, angle`; merges by URL, recomputes `endorsements`, never resets `status`.
  - `db.candidates(conn, city: str, *statuses: str) -> list[sqlite3.Row]` — rows for a city in those statuses, ordered by `endorsements DESC, handle`.
  - `db.set_candidate(conn, handle: str, city: str, **fields) -> None` — updates any of `CANDIDATE_FIELDS`; raises `ValueError` on an unknown field. Caller commits.
  - `db.mark_creator_kept(conn, handle: str, city: str, avatar_path: str | None, at: str) -> None` — inserts the `creators` row if missing, sets `city` and `avatar_path`.

- [ ] **Step 1: Write the failing test**

Create `test_candidates_db.py`:

```python
"""Smallest check that fails if the candidates table or its helpers break.

Run with: python test_candidates_db.py
"""

import os
import tempfile

os.environ["REELS_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")

from ingest import db  # noqa: E402  (REELS_DB must be set before connect)


def test_candidates() -> None:
    conn = db.connect()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 13

    src = {"url": "https://r.com/1", "quote": "honest", "polarity": "recommended",
           "angle": "reddit"}
    db.upsert_candidate(conn, "eatsatx", "austin", src, "2026-09-20T00:00:00Z")
    db.upsert_candidate(conn, "eatsatx", "austin", src, "2026-09-20T00:00:00Z")  # same url: no dup
    db.upsert_candidate(conn, "eatsatx", "austin",
                        {**src, "url": "https://r.com/2", "polarity": "called_out"}, "x")
    db.upsert_candidate(conn, "eatsatx", "nyc", src, "x")  # same handle, other city: own row
    conn.commit()

    rows = db.candidates(conn, "austin", "found")
    assert len(rows) == 1
    assert rows[0]["endorsements"] == 0          # +1 recommended, -1 called_out
    assert rows[0]["sources"].count("https://") == 2
    assert len(db.candidates(conn, "nyc", "found")) == 1

    db.set_candidate(conn, "eatsatx", "austin", status="dropped", reason="brand")
    db.upsert_candidate(conn, "eatsatx", "austin",
                        {**src, "url": "https://r.com/3"}, "x")
    assert db.candidates(conn, "austin", "dropped")[0]["reason"] == "brand"  # status kept
    assert db.candidates(conn, "austin", "found") == []

    try:
        db.set_candidate(conn, "eatsatx", "austin", nope=1)
        assert False, "unknown field accepted"
    except ValueError:
        pass

    db.mark_creator_kept(conn, "eatsatx", "austin", "media/avatars/eatsatx.jpg", "x")
    db.mark_creator_kept(conn, "eatsatx", "austin", "media/avatars/eatsatx.jpg", "x")
    row = db.creator_state(conn, "eatsatx")
    assert row["city"] == "austin" and row["avatar_path"].endswith("eatsatx.jpg")
    conn.close()


if __name__ == "__main__":
    test_candidates()
    print("candidates db checks passed")
```

- [ ] **Step 2: Run it to see it fail**

Run: `python test_candidates_db.py`
Expected: `AssertionError` on the `user_version == 13` line (fresh DB stamps 12).

- [ ] **Step 3: Update `ingest/schema.sql`**

In the header comment block, after the v12 paragraph and before `PRAGMA user_version = 12;`, add:

```sql
-- v13: added candidates — creator discovery: every handle a web search
--     surfaced for a metro, and what each later stage learned about it
--     (prefilter verdict, profile, avatar, scores, keep/drop). Also
--     creators.city and creators.avatar_path, filled when a candidate is
--     kept. Additive (CREATE TABLE + ALTER TABLE).
```

Change `PRAGMA user_version = 12;` to `PRAGMA user_version = 13;`.

Replace the `creators` table definition with:

```sql
CREATE TABLE IF NOT EXISTS creators (
    handle           TEXT PRIMARY KEY,
    first_seen_at    TEXT,
    last_run_at      TEXT,
    latest_shortcode TEXT,     -- newest reel seen on the last run: the watermark
    last_run_found   INTEGER,  -- new URLs that run produced
    total_found      INTEGER,  -- new URLs across all runs
    city             TEXT,     -- metro slug this creator was discovered for (v13)
    avatar_path      TEXT      -- media/avatars/<handle>.jpg, if downloaded (v13)
);
```

Append at the end of the file:

```sql
-- One row per (handle, metro) that creator discovery surfaced. A handle can
-- be a candidate for two metros (a Boston reviewer that a NYC listicle
-- named); the two rows are judged separately. `status` is the stage the
-- row has reached:
--   found        surfaced by search; passed (or not yet run through) prefilter
--   dropped      prefilter said not a person / not a reviewer / wrong city
--   fetched      profile + avatar on disk
--   fetch_failed profile page did not load (private, deleted, typo)
--   rejected     scored and failed a hard filter (see reason)
--   ranked       scored and eligible; waiting for a human keep/drop
--   kept         chosen on the review sheet; also in creators.txt
CREATE TABLE IF NOT EXISTS candidates (
    handle          TEXT NOT NULL,
    city            TEXT NOT NULL,   -- metro slug: austin, nyc, dc, ...
    sources         TEXT NOT NULL,   -- JSON list of {url, quote, polarity, angle}
    endorsements    INTEGER NOT NULL DEFAULT 0,  -- recommended minus called_out
    status          TEXT NOT NULL,
    reason          TEXT,            -- why dropped / rejected / fetch_failed
    prefilter       TEXT,            -- JSON verdict from stage 2
    profile         TEXT,            -- JSON from stage 3: bio, followers, posts
    avatar_path     TEXT,
    followers       INTEGER,
    scores          TEXT,            -- JSON summary from stage 4
    disclosure_rate REAL,            -- disclosed / hosted, NULL when no hosted posts
    updated_at      TEXT,
    PRIMARY KEY (handle, city)
);
```

- [ ] **Step 4: Update the migration in `ingest/db.py`**

Replace the `elif version == 11:` branch with:

```python
    elif version == 11:
        # v12 adds posts.segments plus the two frames tables; v13 adds the
        # candidates table plus two creators columns. Additive, and CREATE
        # TABLE IF NOT EXISTS will not add a column to an existing table.
        conn.execute("ALTER TABLE posts ADD COLUMN segments TEXT")
        conn.execute("ALTER TABLE creators ADD COLUMN city TEXT")
        conn.execute("ALTER TABLE creators ADD COLUMN avatar_path TEXT")
        conn.executescript(SCHEMA.read_text())
    elif version == 12:
        # v13: candidates table (CREATE TABLE IF NOT EXISTS covers it) plus
        # creators.city and creators.avatar_path.
        conn.execute("ALTER TABLE creators ADD COLUMN city TEXT")
        conn.execute("ALTER TABLE creators ADD COLUMN avatar_path TEXT")
        conn.executescript(SCHEMA.read_text())
```

- [ ] **Step 5: Append the helpers to `ingest/db.py`**

```python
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
```

- [ ] **Step 6: Run the test**

Run: `python test_candidates_db.py`
Expected: `candidates db checks passed`

- [ ] **Step 7: Check the live database migrates**

Run: `sqlite3 reels.db "PRAGMA user_version"` then `python -c "from ingest import db; c = db.connect(); print(c.execute('PRAGMA user_version').fetchone()[0]); print([r[1] for r in c.execute('PRAGMA table_info(creators)')])"`
Expected: first prints `12`, second prints `13` and a column list ending in `'city', 'avatar_path'`.

- [ ] **Step 8: Commit**

```bash
git add ingest/schema.sql ingest/db.py test_candidates_db.py
git commit -m "db: v13 candidates table + creators.city/avatar_path"
```

---

### Task 2: `discover.py` pure parts — cities, finding cleanup, prefilter verdict

**Files:**
- Create: `ingest/discover.py`
- Test: `test_discover.py`

**Interfaces:**
- Produces:
  - `discover.CITIES: dict[str, str]` — slug -> search name.
  - `discover.city_name(slug: str) -> str` — raises `SystemExit` listing valid slugs on a bad one.
  - `discover.clean_finding(f: dict) -> dict | None` — normalizes `handle` (strip `@`, lowercase, strip trailing `.`/`/`, must match `^[a-z0-9._]{1,30}$`), requires `url` starting with `http`, clips `quote` to 200 chars, returns `None` if unusable.
  - `discover.passes(verdict: dict) -> bool` — `is_person and is_food_reviewer and city_match`.

- [ ] **Step 1: Write the failing test**

Create `test_discover.py`:

```python
"""Checks for the pure parts of creator discovery (no API calls).

Run with: python test_discover.py
"""

from ingest.discover import CITIES, city_name, clean_finding, passes


def test_cities() -> None:
    assert len(CITIES) == 13
    assert city_name("nyc") == "New York City"
    try:
        city_name("gotham")
        assert False, "unknown slug accepted"
    except SystemExit as e:
        assert "austin" in str(e)


def test_clean_finding() -> None:
    f = clean_finding({"handle": "@Eats.ATX/", "url": "https://r.com/x",
                       "quote": "q" * 500, "polarity": "recommended"})
    assert f["handle"] == "eats.atx"
    assert len(f["quote"]) == 200
    assert clean_finding({"handle": "has space", "url": "https://r.com",
                          "quote": None, "polarity": "recommended"}) is None
    assert clean_finding({"handle": "ok", "url": "instagram.com/ok",
                          "quote": None, "polarity": "recommended"}) is None
    assert clean_finding({"handle": "ok", "url": "https://r.com",
                          "quote": None, "polarity": "recommended"})["quote"] is None


def test_passes() -> None:
    v = {"handle": "x", "is_person": True, "is_food_reviewer": True,
         "city_match": True, "reason": ""}
    assert passes(v)
    assert not passes({**v, "city_match": False})


if __name__ == "__main__":
    test_cities()
    test_clean_finding()
    test_passes()
    print("discover checks passed")
```

- [ ] **Step 2: Run it to see it fail**

Run: `python test_discover.py`
Expected: `ModuleNotFoundError: No module named 'ingest.discover'`

- [ ] **Step 3: Create `ingest/discover.py` with the pure parts**

```python
"""Stages 1-2 of creator discovery: web search -> candidates -> prefilter.

Neither stage touches Instagram. Stage 1 is three bounded web-search calls
per metro (local press, Reddit, an explicit "honest / not sponsored"
angle), each returning handles with the page that named them and a short
verbatim quote. Stage 2 is one cheap classification call per batch of
handles: person or not, food reviewer or not, this metro or not.

Search is the one place a model decides what to fetch next -- sources vary
by city and cannot be enumerated in advance -- and it is bounded by
max_uses. Everything after it is a fixed pipeline.

Two calls per angle rather than one: the search call writes free-text
notes, and a second call with structured outputs turns the notes into
JSON. Web search results arrive with citations, and structured outputs
reject citations, so the two cannot share a request.
"""

import json
import os
import re

import anthropic

DEFAULT_MODEL = "claude-opus-5"

# slug -> how the metro is written in a search query. The slug is what the
# CLI takes and what candidates.city stores.
CITIES = {
    "portland": "Portland, Oregon",
    "seattle": "Seattle",
    "austin": "Austin, Texas",
    "miami": "Miami",
    "new-orleans": "New Orleans",
    "nyc": "New York City",
    "boston": "Boston",
    "chicago": "Chicago",
    "phoenix": "Phoenix, Arizona",
    "minneapolis": "Minneapolis",
    "nashville": "Nashville",
    "philadelphia": "Philadelphia",
    "dc": "Washington, DC",
}

HANDLE_RE = re.compile(r"^[a-z0-9._]{1,30}$")
QUOTE_MAX = 200


def model_id() -> str:
    return os.environ.get("DISCOVER_MODEL", DEFAULT_MODEL)


def city_name(slug: str) -> str:
    try:
        return CITIES[slug]
    except KeyError:
        raise SystemExit(f"unknown city {slug!r} -- one of: {', '.join(CITIES)}") from None


def clean_finding(f: dict) -> dict | None:
    """One search finding, normalized, or None if it cannot be used.

    Handles come back as '@Name', 'name/', 'NAME.' -- all the same account.
    Anything that is not a valid Instagram username after that is dropped,
    not guessed at: a bad handle costs a paced profile load later.
    """
    handle = str(f.get("handle") or "").strip().lstrip("@").rstrip("./").lower()
    url = str(f.get("url") or "").strip()
    if not HANDLE_RE.match(handle) or not url.startswith("http"):
        return None
    quote = f.get("quote")
    quote = str(quote).strip()[:QUOTE_MAX] if quote else None
    return {"handle": handle, "url": url, "quote": quote or None,
            "polarity": "called_out" if f.get("polarity") == "called_out" else "recommended"}


def passes(verdict: dict) -> bool:
    return bool(verdict.get("is_person") and verdict.get("is_food_reviewer")
                and verdict.get("city_match"))
```

- [ ] **Step 4: Run the test**

Run: `python test_discover.py`
Expected: `discover checks passed`

- [ ] **Step 5: Commit**

```bash
git add ingest/discover.py test_discover.py
git commit -m "discover: cities, finding cleanup, prefilter verdict"
```

---

### Task 3: `discover.py` API parts + `ingest discover`

**Files:**
- Modify: `ingest/discover.py` (append)
- Modify: `ingest/cli.py` (import, `cmd_discover`, parser, dispatch)

**Interfaces:**
- Consumes: `db.upsert_candidate`, `db.candidates`, `db.set_candidate` (Task 1); `clean_finding`, `passes`, `city_name`, `model_id` (Task 2).
- Produces:
  - `discover.search(city: str, angle: str, *, client=None) -> str` — free-text notes from one web-search call; `angle` in `ANGLES`.
  - `discover.parse(notes: str, *, client=None) -> list[dict]` — cleaned findings.
  - `discover.prefilter(rows: list[dict], city: str, *, client=None) -> list[dict]` — one verdict per input row (`handle, is_person, is_food_reviewer, city_match, reason`).
  - CLI: `ingest discover <city> [--angles press,reddit,trust]`.

- [ ] **Step 1: Append the search, parse and prefilter calls to `ingest/discover.py`**

```python
# Each angle is one bounded call. `domains` restricts both search and fetch
# so the Reddit angle cannot drift back to the same listicles as the press
# angle -- the point of three angles is three different kinds of source.
ANGLES = {
    "press": {
        "domains": None,
        "prompt": (
            "Find Instagram accounts of food reviewers based in {city}. Use local "
            "press (Eater, The Infatuation, the city's newspapers, magazines and "
            "TV stations) and 'best {city} food Instagram accounts' listicles.\n\n"
            "{format}"),
    },
    "reddit": {
        "domains": ["reddit.com"],
        "prompt": (
            "Search reddit.com for threads where locals in {city} discuss food "
            "Instagram accounts and reviewers: which ones they trust, find honest, "
            "or consider shills, paid, or sponsored. Try queries like "
            "'{city} food instagram', '{city} food influencer honest', "
            "'{city} food influencers sponsored', and the city's own subreddit.\n\n"
            "{format}"),
    },
    "trust": {
        "domains": None,
        "prompt": (
            "Find {city} food reviewers on Instagram who are described as honest, "
            "trusted, unbiased, not sponsored, or as paying for their own meals. "
            "Also search for {city} food influencers described as sponsored, paid, "
            "or shills, so accounts locals distrust are found too.\n\n"
            "{format}"),
    },
}

FORMAT = (
    "For every account you find, write one line with four fields separated by "
    "' | ': the Instagram handle without the @, the URL of the page that named "
    "it, a short verbatim phrase from that page about the account (or 'none'), "
    "and RECOMMENDED if the page recommends or praises the account, CALLED_OUT "
    "if it criticizes it as sponsored, dishonest, or unreliable. Include only "
    "accounts the page explicitly names as Instagram accounts. A handle named "
    "on several pages gets one line per page. Aim for 25 or more handles. Do "
    "not open instagram.com pages -- they need a login."
)

FINDINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "url": {"type": "string"},
                    "quote": {"type": ["string", "null"]},
                    "polarity": {"type": "string",
                                 "enum": ["recommended", "called_out"]},
                },
                "required": ["handle", "url", "quote", "polarity"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["findings"],
    "additionalProperties": False,
}

PARSE_SYSTEM = (
    "You turn research notes about Instagram food reviewers into JSON. Each "
    "line of notes names one account, the page that named it, a quote, and "
    "whether the page recommended or called out the account. Copy handles and "
    "URLs exactly as written; copy the quote verbatim or use null if the notes "
    "say 'none'. Do not invent accounts that are not in the notes."
)

MAX_PAUSES = 5


def search(city: str, angle: str, *, client=None) -> str:
    """One web-search call for one metro and angle. Returns the notes text."""
    client = client or anthropic.Anthropic()
    spec = ANGLES[angle]
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 10},
             {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 6}]
    if spec["domains"]:
        for t in tools:
            t["allowed_domains"] = spec["domains"]
    messages = [{"role": "user",
                 "content": spec["prompt"].format(city=city, format=FORMAT)}]
    # Server tools run a sampling loop capped at 10 iterations; past that the
    # turn pauses and is resumed by sending the same conversation back.
    for _ in range(MAX_PAUSES + 1):
        resp = client.messages.create(model=model_id(), max_tokens=16000,
                                      tools=tools, messages=messages)
        if resp.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": resp.content})
    return "\n".join(b.text for b in resp.content if b.type == "text")


def parse(notes: str, *, client=None) -> list[dict]:
    """Notes -> cleaned findings, via a structured-output call."""
    client = client or anthropic.Anthropic()
    resp = client.messages.create(
        model=model_id(), max_tokens=8000, system=PARSE_SYSTEM,
        messages=[{"role": "user", "content": notes or "(no notes)"}],
        output_config={"format": {"type": "json_schema", "schema": FINDINGS_SCHEMA},
                       "effort": "low"})
    data = json.loads(next(b.text for b in resp.content if b.type == "text"))
    out, seen = [], set()
    for f in data["findings"]:
        c = clean_finding(f)
        if c and (c["handle"], c["url"]) not in seen:
            seen.add((c["handle"], c["url"]))
            out.append(c)
    return out


PREFILTER_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "is_person": {"type": "boolean"},
                    "is_food_reviewer": {"type": "boolean"},
                    "city_match": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["handle", "is_person", "is_food_reviewer",
                             "city_match", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}

PREFILTER_SYSTEM = (
    "You judge Instagram handles from what web pages said about them. For each "
    "handle decide: is_person -- an individual or a couple, not a restaurant, "
    "brand, agency, publication, or repost collective; is_food_reviewer -- "
    "posts opinions about restaurants, not recipes, travel, or lifestyle; "
    "city_match -- based in, or mostly covering, the named city. When the "
    "evidence does not say, answer true: this is a coarse filter and the "
    "profile itself is checked later. reason is one short phrase. Return one "
    "verdict per handle, same handles as given."
)

PREFILTER_BATCH = 25


def prefilter(rows: list[dict], city: str, *, client=None) -> list[dict]:
    """One verdict per row. `rows` need `handle` and `sources` (JSON text)."""
    client = client or anthropic.Anthropic()
    out = []
    for i in range(0, len(rows), PREFILTER_BATCH):
        batch = rows[i:i + PREFILTER_BATCH]
        lines = []
        for r in batch:
            quotes = [s.get("quote") for s in json.loads(r["sources"]) if s.get("quote")]
            lines.append(f"@{r['handle']}: " + (" / ".join(quotes) or "(no quotes)"))
        resp = client.messages.create(
            model=model_id(), max_tokens=8000, system=PREFILTER_SYSTEM,
            messages=[{"role": "user",
                       "content": f"CITY: {city}\n\n" + "\n".join(lines)}],
            output_config={"format": {"type": "json_schema", "schema": PREFILTER_SCHEMA},
                           "effort": "low"})
        got = {v["handle"].lstrip("@").lower(): v for v in
               json.loads(next(b.text for b in resp.content if b.type == "text"))["verdicts"]}
        for r in batch:
            # A handle the model skipped passes: the profile stage is the
            # real check, and a silent drop here is invisible later.
            out.append(got.get(r["handle"], {
                "handle": r["handle"], "is_person": True, "is_food_reviewer": True,
                "city_match": True, "reason": "no verdict returned"}))
    return out
```

- [ ] **Step 2: Add `cmd_discover` to `ingest/cli.py`**

Change the import line to:

```python
from . import (collect, contacts, db, discover, extract, fetch, frames, geocode,
               pace, transcribe)
```

Add after `cmd_add` (before `build_plan`):

```python
def cmd_discover(conn, city: str, angles: list[str]) -> None:
    """Stage 1+2 of creator discovery for one metro. No Instagram traffic.

    Reruns are additive: a candidate found again gains a source and keeps
    its status; only never-prefiltered rows are prefiltered.
    """
    name = discover.city_name(city)
    for angle in angles:
        if angle not in discover.ANGLES:
            raise SystemExit(f"unknown angle {angle!r} -- one of: "
                             f"{', '.join(discover.ANGLES)}")
    for angle in angles:
        print(f"[{city}] searching: {angle}", file=sys.stderr)
        findings = discover.parse(discover.search(name, angle))
        ts = now_iso()
        for f in findings:
            db.upsert_candidate(conn, f["handle"], city, {**f, "angle": angle}, ts)
        conn.commit()
        print(f"[{city}] {angle}: {len(findings)} findings, "
              f"{len({f['handle'] for f in findings})} handles", file=sys.stderr)

    rows = [dict(r) for r in db.candidates(conn, city, "found") if r["prefilter"] is None]
    print(f"[{city}] prefiltering {len(rows)} candidates", file=sys.stderr)
    for v in discover.prefilter(rows, name):
        ok = discover.passes(v)
        db.set_candidate(conn, v["handle"], city,
                         status="found" if ok else "dropped",
                         reason=None if ok else v["reason"],
                         prefilter=json.dumps(v), updated_at=now_iso())
    conn.commit()
    kept = len(db.candidates(conn, city, "found"))
    dropped = len(db.candidates(conn, city, "dropped"))
    print(f"[{city}] {kept} candidates pass prefilter ({dropped} dropped) "
          f"-> next: ingest profiles {city}")
```

Add the parser after the `collect` parser block:

```python
    p = sub.add_parser("discover",
                       help="creator discovery stage 1+2: web-search a metro for "
                            "food reviewers and prefilter (no Instagram traffic)")
    p.add_argument("city", help=f"metro slug: {', '.join(discover.CITIES)}")
    p.add_argument("--angles", default="press,reddit,trust",
                   help="comma-separated search angles (default: %(default)s)")
```

Add to the dispatch:

```python
        elif args.cmd == "discover":
            cmd_discover(conn, args.city, args.angles.split(","))
```

- [ ] **Step 3: Verify the pure tests still pass and the CLI loads**

Run: `python test_discover.py && ingest discover --help`
Expected: `discover checks passed`, then the help text listing 13 slugs.

- [ ] **Step 4: Live probe on one angle for one city**

Run: `ingest discover austin --angles reddit`
Expected: stderr shows `searching: reddit`, then `reddit: N findings, M handles` with M >= 10, then a prefilter line. Then:

Run: `sqlite3 -header -column reels.db "SELECT handle, endorsements, status, substr(reason,1,30) reason FROM candidates WHERE city='austin' ORDER BY endorsements DESC LIMIT 15"`
Expected: rows with real Austin food handles; some `dropped` with a reason like `restaurant`, `publication`.

If M < 10, print the notes (`python -c "from ingest import discover; print(discover.search('Austin, Texas','reddit'))"`) and adjust `FORMAT` or the angle prompt; do not loosen `clean_finding`.

- [ ] **Step 5: Commit**

```bash
git add ingest/discover.py ingest/cli.py
git commit -m "discover: web-search angles, parse, prefilter; ingest discover"
```

---

### Task 4: `profiles.py` pure parts — JSON shaping

**Files:**
- Create: `ingest/profiles.py`
- Test: `test_profiles.py`

**Interfaces:**
- Produces:
  - `profiles.walk(obj, user: dict, posts: dict) -> None` — recursive; fills `user` with the first dict having `biography` and `username`; fills `posts[code] = node` for dicts with a `code`/`shortcode` and a caption field.
  - `profiles.post_record(code: str, node: dict) -> dict` — `{code, date, caption, paid_partnership, coauthors}`.
  - `profiles.user_record(user: dict) -> dict` — `{username, full_name, bio, followers, external_url, private, avatar_url}`.

- [ ] **Step 1: Write the failing test**

Create `test_profiles.py`:

```python
"""Checks for the JSON-shaping half of profile fetching (no browser).

Instagram has used two shapes for the same data; both must parse.
Run with: python test_profiles.py
"""

from ingest.profiles import post_record, user_record, walk

NEW_SHAPE = {"data": {"user": {
    "username": "eatsatx", "biography": "Austin eats", "follower_count": 12000,
    "profile_pic_url_hd": "https://cdn/a.jpg", "external_url": None,
    "is_private": False, "full_name": "Eats ATX",
    "timeline": {"edges": [{"node": {
        "code": "AAA", "taken_at": 1758326400,
        "caption": {"text": "Best tacos #ad"}, "is_paid_partnership": True,
        "coauthor_producers": [{"username": "tacoplace"}]}}]}}}}

OLD_SHAPE = {"graphql": {"user": {
    "username": "eatsatx", "biography": "Austin eats",
    "edge_followed_by": {"count": 12000}, "profile_pic_url": "https://cdn/b.jpg",
    "edge_owner_to_timeline_media": {"edges": [{"node": {
        "shortcode": "BBB", "taken_at_timestamp": 1758326400,
        "edge_media_to_caption": {"edges": [{"node": {"text": "Solid pho"}}]}}}]}}}}


def test_walk_both_shapes() -> None:
    for blob, code in ((NEW_SHAPE, "AAA"), (OLD_SHAPE, "BBB")):
        user, posts = {}, {}
        walk(blob, user, posts)
        assert user_record(user)["followers"] == 12000
        assert user_record(user)["avatar_url"].startswith("https://cdn/")
        assert list(posts) == [code]


def test_post_record() -> None:
    user, posts = {}, {}
    walk(NEW_SHAPE, user, posts)
    p = post_record("AAA", posts["AAA"])
    assert p == {"code": "AAA", "date": "2025-09-20", "caption": "Best tacos #ad",
                 "paid_partnership": True, "coauthors": ["tacoplace"]}
    user, posts = {}, {}
    walk(OLD_SHAPE, user, posts)
    p = post_record("BBB", posts["BBB"])
    assert p["caption"] == "Solid pho" and p["paid_partnership"] is False
    assert p["coauthors"] == []


def test_user_record_defaults() -> None:
    u = user_record({})
    assert u == {"username": None, "full_name": None, "bio": "", "followers": None,
                 "external_url": None, "private": False, "avatar_url": None}


if __name__ == "__main__":
    test_walk_both_shapes()
    test_post_record()
    test_user_record_defaults()
    print("profiles checks passed")
```

- [ ] **Step 2: Run it to see it fail**

Run: `python test_profiles.py`
Expected: `ModuleNotFoundError: No module named 'ingest.profiles'`

- [ ] **Step 3: Create `ingest/profiles.py` with the pure parts**

```python
"""Stage 3 of creator discovery: one Instagram profile page per candidate.

Loads https://www.instagram.com/<handle>/ in the same borrowed-cookie
Chromium that `ingest collect` uses, captures the JSON the page fetches
for itself (bio, follower count, avatar URL, recent posts with captions
and the paid-partnership flag), scrolls until ~30 posts are captured, and
downloads the avatar inside the same session.

Why capture XHR rather than scrape the DOM: the caption, the paid-
partnership flag and the co-author list are in the JSON and not on the
grid. Why the loose field matching in walk(): Instagram has renamed these
fields before (shortcode -> code, taken_at_timestamp -> taken_at) and will
again; matching on "a dict with a caption and a code" survives that.

This is the only discovery stage that talks to Instagram. It is paced,
resumable per handle, runs only in person hours, and stops on the first
security checkpoint.
"""

import os
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import collect, pace

AVATARS = Path("media/avatars")
POSTS_WANTED = int(os.environ.get("PROFILE_POSTS", "30"))
IDLE_ROUNDS = 6
# Person hours for this command: refuses to start outside them, stops when
# it crosses the end. Fixed rather than drawn like cmd_run's -- this is run
# by hand, in sittings, and a person can read a clock.
WAKE, BED = 7.0, 18.0


class Checkpoint(RuntimeError):
    """Instagram interrupted with a security checkpoint. The run must stop."""


def walk(obj, user: dict, posts: dict) -> None:
    """Pull the profile's user record and every post node out of any JSON
    shape. First user record wins; posts key on shortcode."""
    if isinstance(obj, dict):
        if "biography" in obj and "username" in obj and not user:
            user.update(obj)
        code = obj.get("code") or obj.get("shortcode")
        if isinstance(code, str) and ("caption" in obj or "edge_media_to_caption" in obj):
            posts.setdefault(code, obj)
        for v in obj.values():
            walk(v, user, posts)
    elif isinstance(obj, list):
        for v in obj:
            walk(v, user, posts)


def _caption(node: dict) -> str:
    cap = node.get("caption")
    if isinstance(cap, dict):
        return cap.get("text") or ""
    if isinstance(cap, str):
        return cap
    edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
    return ((edges[0].get("node") or {}).get("text") or "") if edges else ""


def _taken_at(node: dict) -> int:
    return int(node.get("taken_at") or node.get("taken_at_timestamp") or 0)


def post_record(code: str, node: dict) -> dict:
    ts = _taken_at(node)
    return {
        "code": code,
        "date": datetime.fromtimestamp(ts, timezone.utc).date().isoformat() if ts else None,
        "caption": _caption(node),
        "paid_partnership": bool(node.get("is_paid_partnership") or node.get("sponsor_tags")),
        "coauthors": [u["username"] for u in node.get("coauthor_producers") or []
                      if isinstance(u, dict) and u.get("username")],
    }


def user_record(user: dict) -> dict:
    followed = user.get("edge_followed_by") or {}
    return {
        "username": user.get("username"),
        "full_name": user.get("full_name"),
        "bio": user.get("biography") or "",
        "followers": user.get("follower_count") or followed.get("count"),
        "external_url": user.get("external_url"),
        "private": bool(user.get("is_private")),
        "avatar_url": user.get("profile_pic_url_hd") or user.get("profile_pic_url"),
    }
```

- [ ] **Step 4: Run the test**

Run: `python test_profiles.py`
Expected: `profiles checks passed`

- [ ] **Step 5: Commit**

```bash
git add ingest/profiles.py test_profiles.py
git commit -m "profiles: JSON shaping for Instagram profile responses"
```

---

### Task 5: `profiles.py` browser parts + `ingest profiles`

**Files:**
- Modify: `ingest/profiles.py` (append)
- Modify: `ingest/cli.py` (`cmd_profiles`, parser, dispatch)

**Interfaces:**
- Consumes: `collect.browser_cookies`, `collect.PROFILE_DIR`, `collect.POST_LINKS`, `collect.diagnose`, `pace.jitter`, `pace.night_length`; `walk`, `post_record`, `user_record`, `Checkpoint` (Task 4); `db.candidates`, `db.set_candidate` (Task 1).
- Produces:
  - `profiles.fetch_profile(page, handle: str, wait: int) -> dict` — `user_record` fields plus `posts: list[post_record]` (newest first, at most `POSTS_WANTED`). Raises `Checkpoint` or `RuntimeError`.
  - `profiles.save_avatar(ctx, url: str, handle: str) -> Path`.
  - `profiles.fetch_all(handles: list[str], browser: str | None, on_done) -> None` — `on_done(handle, profile: dict | None, avatar: Path | None, error: str | None)` after each handle.
  - CLI: `ingest profiles <city> [--limit N] [--browser B] [--retry]`.

- [ ] **Step 1: Append the browser code to `ingest/profiles.py`**

```python
def fetch_profile(page, handle: str, wait: int) -> dict:
    """Load one profile and capture what the page fetches for itself."""
    pending = []

    def on_response(resp):
        if resp.request.resource_type in ("xhr", "fetch") and "instagram.com" in resp.url:
            pending.append(resp)

    user, posts = {}, {}

    def drain():
        # Bodies are read here, outside the event handler, and only while
        # the page is still on this profile -- navigating away drops them.
        while pending:
            r = pending.pop()
            try:
                walk(r.json(), user, posts)
            except Exception:
                pass  # not JSON, or not ours

    page.on("response", on_response)
    try:
        print(f"@{handle}: opening (up to {wait}s)", file=sys.stderr)
        page.goto(f"https://www.instagram.com/{handle}/")
        try:
            page.wait_for_selector(collect.POST_LINKS, timeout=wait * 1000)
        except Exception:
            why = collect.diagnose(page)
            raise (Checkpoint if "checkpoint" in why else RuntimeError)(why) from None
        drain()
        box = page.viewport_size or {"width": 1280, "height": 720}
        page.mouse.move(box["width"] / 2, box["height"] / 2)
        idle = 0
        while len(posts) < POSTS_WANTED and idle < IDLE_ROUNDS:
            before = len(posts)
            page.mouse.wheel(0, random.uniform(1200, 1900))
            page.wait_for_timeout(pace.jitter(1.2, 2.5) * 1000)
            drain()
            idle = idle + 1 if len(posts) == before else 0
            print(f"\r@{handle}: {len(posts)} posts", end="", file=sys.stderr)
        if not user:
            # No user JSON seen (shape changed again?): the page's own meta
            # tags still carry the avatar and a one-line bio.
            user = {"username": handle,
                    "biography": page.locator('meta[property="og:description"]')
                                     .first.get_attribute("content") or "",
                    "profile_pic_url": page.locator('meta[property="og:image"]')
                                           .first.get_attribute("content")}
    finally:
        page.remove_listener("response", on_response)
    rec = user_record(user)
    rec["username"] = rec["username"] or handle
    newest_first = sorted(posts.items(), key=lambda kv: _taken_at(kv[1]), reverse=True)
    rec["posts"] = [post_record(c, n) for c, n in newest_first][:POSTS_WANTED]
    print(f"\r@{handle}: {len(rec['posts'])} posts, {rec['followers']} followers",
          file=sys.stderr)
    return rec


def save_avatar(ctx, url: str, handle: str) -> Path:
    """Download the avatar through the browser context (same cookies), so the
    signed CDN URL is used once, now, and never stored."""
    AVATARS.mkdir(parents=True, exist_ok=True)
    out = AVATARS / f"{handle}.jpg"
    resp = ctx.request.get(url)
    if not resp.ok:
        raise RuntimeError(f"avatar download failed: HTTP {resp.status}")
    out.write_bytes(resp.body())
    return out


def in_person_hours() -> bool:
    return pace.night_length(datetime.now(), WAKE, BED) == 0


def fetch_all(handles: list[str], browser: str | None, on_done) -> None:
    """One browser session for every handle; `on_done` fires after each so a
    killed run keeps what it fetched. Stops -- does not skip -- on a
    checkpoint or on leaving person hours."""
    from playwright.sync_api import sync_playwright  # lazy: heavy import

    if not in_person_hours():
        print(f"outside person hours ({WAKE:.0f}:00-{BED:.0f}:00) -- not starting",
              file=sys.stderr)
        return
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(collect.PROFILE_DIR), headless=False)
        borrowed = 0
        if browser:
            try:
                cookies = collect.browser_cookies(browser)
                ctx.add_cookies(cookies)
                borrowed = len(cookies)
                print(f"borrowed {borrowed} Instagram cookies from {browser}", file=sys.stderr)
            except Exception as e:
                print(f"could not read {browser} cookies ({e}); using the window's "
                      "own session", file=sys.stderr)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        wait = 30 if borrowed else 180
        for i, handle in enumerate(handles):
            if not in_person_hours():
                print("person hours over -- stopping; rerun tomorrow", file=sys.stderr)
                break
            if i:
                lo = float(os.environ.get("PROFILE_PAUSE_MIN", "20"))
                hi = float(os.environ.get("PROFILE_PAUSE_MAX", "40"))
                pause = pace.jitter(lo, hi)
                print(f"pausing {pause:.0f}s", file=sys.stderr)
                page.wait_for_timeout(pause * 1000)
            try:
                profile = fetch_profile(page, handle, wait)
            except Checkpoint as e:
                print(f"@{handle}: CHECKPOINT -- {e}", file=sys.stderr)
                on_done(handle, None, None, f"checkpoint: {e}")
                break
            except Exception as e:
                print(f"@{handle}: FAILED -- {e}", file=sys.stderr)
                on_done(handle, None, None, str(e)[:500])
                continue
            avatar = None
            if profile.get("avatar_url"):
                try:
                    avatar = save_avatar(ctx, profile["avatar_url"], handle)
                except Exception as e:
                    print(f"@{handle}: avatar failed -- {e}", file=sys.stderr)
            on_done(handle, profile, avatar, None)
        ctx.close()
```

- [ ] **Step 2: Add `cmd_profiles` to `ingest/cli.py`**

Import: add `profiles` to the `from . import (...)` list (keep alphabetical).

Add after `cmd_discover`:

```python
def cmd_profiles(conn, city: str, browser: str | None, limit: int | None,
                 retry: bool) -> None:
    """Stage 3 of creator discovery: profile page + avatar per candidate.

    Best-endorsed first, so a sitting that ends early has fetched the ones
    most likely to be kept. Resumable: only `found` rows (plus fetch_failed
    with --retry) are visited.
    """
    discover.city_name(city)
    statuses = ("found", "fetch_failed") if retry else ("found",)
    handles = [r["handle"] for r in db.candidates(conn, city, *statuses)]
    if limit:
        handles = handles[:limit]
    if not handles:
        print(f"[{city}] nothing to fetch -> next: ingest score {city}")
        return
    print(f"[{city}] fetching {len(handles)} profiles", file=sys.stderr)

    def done(handle, profile, avatar, error):
        if error:
            db.set_candidate(conn, handle, city, status="fetch_failed",
                             reason=error, updated_at=now_iso())
        else:
            db.set_candidate(conn, handle, city, status="fetched", reason=None,
                             profile=json.dumps(profile, ensure_ascii=False),
                             avatar_path=str(avatar) if avatar else None,
                             followers=profile.get("followers"), updated_at=now_iso())
        conn.commit()

    profiles.fetch_all(handles, browser, done)
    left = len(db.candidates(conn, city, "found"))
    print(f"[{city}] {len(db.candidates(conn, city, 'fetched'))} fetched, "
          f"{left} still to fetch" + ("" if left else f" -> next: ingest score {city}"))
```

Parser, after the `discover` parser:

```python
    p = sub.add_parser("profiles",
                       help="creator discovery stage 3: load each candidate's "
                            "profile in a real browser, save bio/posts/avatar "
                            "(paced; person hours only)")
    p.add_argument("city")
    p.add_argument("--limit", type=int, help="stop after N profiles this sitting")
    p.add_argument("--browser", default=default_browser,
                   help="borrow the Instagram login from this browser's cookies "
                        "(default: %(default)s)")
    p.add_argument("--retry", action="store_true",
                   help="also revisit candidates whose profile failed to load")
```

Dispatch:

```python
        elif args.cmd == "profiles":
            cmd_profiles(conn, args.city, args.browser, args.limit, args.retry)
```

- [ ] **Step 3: Build-time check — probe one known handle**

This is the check the spec calls for: does the captured JSON carry captions past the first 12, and the paid-partnership flag at all? Run from the Terminal that has Full Disk Access, during person hours:

Run: `sqlite3 reels.db "INSERT OR IGNORE INTO candidates (handle, city, sources, status) VALUES ('blakesmunchies','austin','[]','found')"` then `ingest profiles austin --limit 1`
Expected: stderr `@blakesmunchies: 30 posts, N followers`, and `ls media/avatars/` shows `blakesmunchies.jpg`.

Then: `sqlite3 reels.db "SELECT json_extract(profile,'$.bio'), json_array_length(json_extract(profile,'$.posts')), json_extract(profile,'$.posts[0].caption') FROM candidates WHERE handle='blakesmunchies'"`
Expected: a bio, `30`, and a real caption.

If posts stops at 12 or 0: dump what was captured — temporarily add `Path("probe.json").write_text(json.dumps(list(posts.values())[:2], default=str))` after the scroll loop in `fetch_profile`, rerun, inspect the field names, and extend `walk`/`_caption`/`_taken_at` to the new names. Remove the dump line after. If `paid_partnership` is never `True` across a creator known to post ads, grep `probe.json` for `sponsor` / `paid` and add that field name to `post_record`. Falling back to 12 captions is acceptable; document it in the README step of Task 9.

Finally: `sqlite3 reels.db "DELETE FROM candidates WHERE handle='blakesmunchies' AND city='austin'"` (it was a probe, not a search finding).

- [ ] **Step 4: Run the pure tests**

Run: `python test_profiles.py`
Expected: `profiles checks passed`

- [ ] **Step 5: Commit**

```bash
git add ingest/profiles.py ingest/cli.py
git commit -m "profiles: paced browser fetch of bio, posts and avatar; ingest profiles"
```

---

### Task 6: `score.py` + `ingest score` (scoring only)

**Files:**
- Create: `ingest/score.py`
- Test: `test_score.py`
- Modify: `ingest/cli.py` (`cmd_score`, parser, dispatch)

**Interfaces:**
- Consumes: `db.candidates`, `db.set_candidate`; `discover.city_name`, `discover.model_id`.
- Produces:
  - `score.score_profile(profile: dict, city: str, *, client=None) -> dict` — the model verdict: `{is_person, is_food_reviewer, home_city_match, home_city, posts: [{i, hosted_signal, disclosed, local}]}`.
  - `score.summarize(profile: dict, verdict: dict) -> dict` — pure: `{is_person, is_food_reviewer, home_city_match, home_city, n_posts, hosted, disclosed, undisclosed, disclosure_rate, local_rate}`.
  - `score.reject_reason(summary: dict, followers: int | None, min_followers: int = MIN_FOLLOWERS) -> str | None`.
  - `score.rank_key(row: dict) -> tuple` — sort key, descending order intended; `row` has `endorsements, disclosure_rate, followers`.
  - CLI: `ingest score <city>` (sheet rendering is added in Task 7).

- [ ] **Step 1: Write the failing test**

Create `test_score.py`:

```python
"""Checks for the pure half of candidate scoring (no API calls).

Run with: python test_score.py
"""

from ingest.score import rank_key, reject_reason, summarize

PROFILE = {"posts": [
    {"caption": "Best tacos", "paid_partnership": False},
    {"caption": "Thanks for having us!", "paid_partnership": False},
    {"caption": "Tasting menu #hosted", "paid_partnership": False},
    {"caption": "Chef's table", "paid_partnership": True},   # native label
]}
VERDICT = {"is_person": True, "is_food_reviewer": True, "home_city_match": True,
           "home_city": "Austin", "posts": [
               {"i": 0, "hosted_signal": False, "disclosed": False, "local": True},
               {"i": 1, "hosted_signal": True, "disclosed": False, "local": True},
               {"i": 2, "hosted_signal": True, "disclosed": True, "local": False},
               {"i": 3, "hosted_signal": False, "disclosed": False, "local": True}]}


def test_summarize() -> None:
    s = summarize(PROFILE, VERDICT)
    assert s["n_posts"] == 4
    assert s["hosted"] == 3          # 1 inferred, 1 tagged, 1 native label
    assert s["disclosed"] == 2       # tag + native label
    assert s["undisclosed"] == 1
    assert s["disclosure_rate"] == 2 / 3
    assert s["local_rate"] == 0.75
    empty = summarize({"posts": []}, {**VERDICT, "posts": []})
    assert empty["disclosure_rate"] is None and empty["local_rate"] is None


def test_reject_reason() -> None:
    s = summarize(PROFILE, VERDICT)
    assert reject_reason(s, 5000) is None
    assert reject_reason(s, 500) == "under follower floor (500 < 3000)"
    assert reject_reason(s, None) is None            # unknown count: not a reason
    assert reject_reason({**s, "is_person": False}, 5000) == "not a person"
    assert reject_reason({**s, "is_food_reviewer": False}, 5000) == "not a food reviewer"
    assert reject_reason({**s, "home_city_match": False, "home_city": "Dallas"}, 5000) \
        == "based in Dallas"
    assert reject_reason({**s, "hosted": 3, "disclosed": 0}, 5000) \
        == "3 hosted-looking posts, none disclosed"
    assert reject_reason({**s, "hosted": 2, "disclosed": 0}, 5000) is None  # too few to say


def test_rank_key() -> None:
    a = {"endorsements": 2, "disclosure_rate": 0.5, "followers": 1000}
    b = {"endorsements": 1, "disclosure_rate": 1.0, "followers": 90000}
    c = {"endorsements": 1, "disclosure_rate": None, "followers": 2000}
    # c's None rate counts as 1.0, tying b on the first two keys; b wins on followers
    assert sorted([b, a, c], key=rank_key, reverse=True) == [a, b, c]


if __name__ == "__main__":
    test_summarize()
    test_reject_reason()
    test_rank_key()
    print("score checks passed")
```

- [ ] **Step 2: Run it to see it fail**

Run: `python test_score.py`
Expected: `ModuleNotFoundError: No module named 'ingest.score'`

- [ ] **Step 3: Create `ingest/score.py`**

```python
"""Stage 4 of creator discovery: one Claude call per fetched profile, then
hard filters and a rank.

The call reads the bio and the recent captions and answers, per caption,
whether the visit looks hosted or paid, whether that was disclosed, and
whether the place is in the target metro. Instagram's own paid-partnership
label counts as disclosed without asking the model.

No judgment of whether the creator ever posts a negative take: thirty
captions is too few to know (see the spec). Ranking is endorsements from
search, then disclosure rate, then followers -- a small honest reviewer
above a big promotional one.
"""

import json
import math
import os

import anthropic

from .discover import model_id

# Below this the account is probably dormant or brand new. Above it, size
# is only the last tiebreaker.
MIN_FOLLOWERS = int(os.environ.get("MIN_FOLLOWERS", "3000"))
# Fewer hosted-looking posts than this with zero disclosures is too little
# evidence to call a pattern.
UNDISCLOSED_MIN = 3

SCORE_SCHEMA = {
    "type": "object",
    "properties": {
        "is_person": {"type": "boolean"},
        "is_food_reviewer": {"type": "boolean"},
        "home_city_match": {"type": "boolean"},
        "home_city": {"type": ["string", "null"]},
        "posts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer"},
                    "hosted_signal": {"type": "boolean"},
                    "disclosed": {"type": "boolean"},
                    "local": {"type": "boolean"},
                },
                "required": ["i", "hosted_signal", "disclosed", "local"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["is_person", "is_food_reviewer", "home_city_match", "home_city", "posts"],
    "additionalProperties": False,
}

SYSTEM = """You assess an Instagram food account from its bio and recent captions.

Account-level:
- is_person: an individual or couple, not a restaurant, brand, agency, publication, or repost/collective account.
- is_food_reviewer: posts opinions about restaurants and dishes (not recipes, travel, or general lifestyle).
- home_city: where the account is based, from the bio and where most posts are; null if unclear.
- home_city_match: home_city is the target metro or its immediate suburbs.

Per caption (one entry per caption, i = its index):
- hosted_signal: the visit looks hosted, comped, or paid -- thanking the venue for having them, "invited", "hosted", "tasting", "got to try everything", "in partnership", "PR", "media night", or a marker like #ad, #gifted, #sponsored. Ordinary enthusiasm is not a signal.
- disclosed: the caption carries an explicit disclosure marker: #ad, #sponsored, #gifted, #hosted, #invited, #partner, #pr, #collab, "paid partnership", "sponsored", "gifted", "hosted by", "invited by", "comped". A caption marked [PAID PARTNERSHIP LABEL] is disclosed.
- local: the place in the caption is in the target metro (true when the caption names no place).

Judge only from the text given. Do not infer from the handle alone."""


def _prompt(profile: dict, city: str) -> str:
    lines = [f"TARGET METRO: {city}",
             f"HANDLE: @{profile.get('username')}",
             f"NAME: {profile.get('full_name') or ''}",
             f"BIO: {profile.get('bio') or '(none)'}",
             f"LINK: {profile.get('external_url') or '(none)'}",
             f"FOLLOWERS: {profile.get('followers')}", "", "CAPTIONS:"]
    for i, p in enumerate(profile.get("posts") or []):
        tag = " [PAID PARTNERSHIP LABEL]" if p.get("paid_partnership") else ""
        co = f" [with @{', @'.join(p['coauthors'])}]" if p.get("coauthors") else ""
        lines.append(f"[{i}]{tag}{co} {p.get('caption') or '(no caption)'}")
    return "\n".join(lines)


def score_profile(profile: dict, city: str, *, client=None) -> dict:
    client = client or anthropic.Anthropic()
    resp = client.messages.create(
        model=model_id(), max_tokens=8000, system=SYSTEM,
        messages=[{"role": "user", "content": _prompt(profile, city)}],
        output_config={"format": {"type": "json_schema", "schema": SCORE_SCHEMA},
                       "effort": "low"})
    return json.loads(next(b.text for b in resp.content if b.type == "text"))


def summarize(profile: dict, verdict: dict) -> dict:
    posts = profile.get("posts") or []
    labeled = {i for i, p in enumerate(posts) if p.get("paid_partnership")}
    seen = {v["i"]: v for v in verdict.get("posts", []) if 0 <= v["i"] < len(posts)}
    hosted = disclosed = local = 0
    for i in range(len(posts)):
        v = seen.get(i, {})
        d = bool(v.get("disclosed")) or i in labeled
        h = bool(v.get("hosted_signal")) or d
        hosted += h
        disclosed += d
        local += bool(v.get("local", True))
    n = len(posts)
    return {
        "is_person": bool(verdict.get("is_person")),
        "is_food_reviewer": bool(verdict.get("is_food_reviewer")),
        "home_city_match": bool(verdict.get("home_city_match")),
        "home_city": verdict.get("home_city"),
        "n_posts": n,
        "hosted": hosted,
        "disclosed": disclosed,
        "undisclosed": hosted - disclosed,
        "disclosure_rate": disclosed / hosted if hosted else None,
        "local_rate": local / n if n else None,
    }


def reject_reason(summary: dict, followers: int | None,
                  min_followers: int = MIN_FOLLOWERS) -> str | None:
    if not summary["is_person"]:
        return "not a person"
    if not summary["is_food_reviewer"]:
        return "not a food reviewer"
    if not summary["home_city_match"]:
        return f"based in {summary.get('home_city') or 'elsewhere'}"
    if followers is not None and followers < min_followers:
        return f"under follower floor ({followers} < {min_followers})"
    if summary["hosted"] >= UNDISCLOSED_MIN and summary["disclosed"] == 0:
        return f"{summary['hosted']} hosted-looking posts, none disclosed"
    return None


def rank_key(row: dict) -> tuple:
    """Sort descending on this. No hosted posts at all (rate None) is as good
    as full disclosure -- there was nothing to disclose."""
    rate = row.get("disclosure_rate")
    return (row.get("endorsements") or 0,
            1.0 if rate is None else rate,
            math.log10((row.get("followers") or 0) + 1))
```

- [ ] **Step 4: Run the test**

Run: `python test_score.py`
Expected: `score checks passed`

- [ ] **Step 5: Add `cmd_score` to `ingest/cli.py`**

Import: add `score` to the `from . import (...)` list.

Add after `cmd_profiles`:

```python
def cmd_score(conn, city: str) -> None:
    """Stage 4 of creator discovery: score every fetched profile, apply the
    hard filters, rank. Scores only what has not been scored; --redo is
    deliberately absent: to rescore, set the rows back to 'fetched'."""
    name = discover.city_name(city)
    rows = db.candidates(conn, city, "fetched")
    print(f"[{city}] scoring {len(rows)} profiles", file=sys.stderr)
    for r in rows:
        profile = json.loads(r["profile"])
        try:
            verdict = score.score_profile(profile, name)
        except Exception as e:
            print(f"@{r['handle']}: score failed -- {e}", file=sys.stderr)
            continue
        s = score.summarize(profile, verdict)
        why = score.reject_reason(s, r["followers"])
        db.set_candidate(conn, r["handle"], city,
                         status="rejected" if why else "ranked", reason=why,
                         scores=json.dumps(s),
                         disclosure_rate=s["disclosure_rate"], updated_at=now_iso())
        conn.commit()
        print(f"@{r['handle']}: {why or 'ranked'} "
              f"(hosted {s['hosted']}, disclosed {s['disclosed']})", file=sys.stderr)
    ranked = db.candidates(conn, city, "ranked", "kept")
    rejected = db.candidates(conn, city, "rejected")
    print(f"[{city}] {len(ranked)} ranked, {len(rejected)} rejected")
```

Parser:

```python
    p = sub.add_parser("score",
                       help="creator discovery stage 4+5: score fetched profiles, "
                            "rank, and write the review sheet review-<city>.html")
    p.add_argument("city")
```

Dispatch:

```python
        elif args.cmd == "score":
            cmd_score(conn, args.city)
```

- [ ] **Step 6: Live check on the profiles fetched so far**

Run: `ingest score austin`
Expected: one line per fetched profile ending in `ranked` or a reason, then a summary line.

Run: `sqlite3 -header -column reels.db "SELECT handle, endorsements, followers, round(disclosure_rate,2) dr, status, reason FROM candidates WHERE city='austin' AND status IN ('ranked','rejected') ORDER BY endorsements DESC LIMIT 20"`
Expected: sensible verdicts. A known-honest Austin creator should be `ranked`; a restaurant account should be `rejected` as `not a person`.

- [ ] **Step 7: Commit**

```bash
git add ingest/score.py test_score.py ingest/cli.py
git commit -m "score: per-profile disclosure/locality verdict, hard filters, rank; ingest score"
```

---

### Task 7: `sheet.py` — the review page

**Files:**
- Create: `ingest/sheet.py`
- Modify: `ingest/cli.py` (`cmd_score` writes the sheet)
- Modify: `.gitignore`

**Interfaces:**
- Consumes: `score.rank_key`.
- Produces:
  - `sheet.render(city: str, name: str, ranked: list[dict], rejected: list[dict]) -> str` — full HTML. Each `ranked` dict is a `candidates` row as a dict; the function parses `sources`, `profile`, `scores` JSON itself.
  - `ingest score <city>` writes `review-<city>.html` in the working directory.

- [ ] **Step 1: Create `ingest/sheet.py`**

```python
"""Stage 5 of creator discovery: the review sheet. One static HTML page per
metro: every ranked candidate with avatar, bio, who vouched for them and
what they said, disclosure numbers, and three recent captions, plus a
keep checkbox. Rejected candidates are listed underneath with the reason,
so an over-eager filter is visible rather than silent.

Checkbox state lives in localStorage keyed by city and handle, so closing
the tab does not lose a half-finished review. The page cannot write to the
repo; it composes the `ingest keep` command and copies it to the clipboard.
"""

import html
import json

from .score import rank_key

TARGET = 30


def _sources(row: dict) -> str:
    out = []
    for s in json.loads(row["sources"] or "[]"):
        mark = "+" if s.get("polarity") == "recommended" else "-"
        q = f" <q>{html.escape(s['quote'])}</q>" if s.get("quote") else ""
        out.append(f'<li><span class="m{mark}">{mark}</span> '
                   f'<a href="{html.escape(s["url"])}">{html.escape(s.get("angle") or "source")}</a>{q}</li>')
    return f"<ul>{''.join(out)}</ul>"


def _row(rank: int, row: dict) -> str:
    profile = json.loads(row["profile"] or "{}")
    scores = json.loads(row["scores"] or "{}")
    h = html.escape(row["handle"])
    img = (f'<img src="{html.escape(row["avatar_path"])}" alt="">'
           if row.get("avatar_path") else '<div class="noimg"></div>')
    rate = scores.get("disclosure_rate")
    disc = ("n/a" if rate is None
            else f"{scores.get('disclosed')}/{scores.get('hosted')} ({rate:.0%})")
    caps = "".join(f"<li>{html.escape(p.get('caption') or '')[:280]}</li>"
                   for p in (profile.get("posts") or [])[:3])
    checked = " checked" if row.get("status") == "kept" else ""
    return f"""<tr data-handle="{h}">
<td class="rank">{rank}</td>
<td>{img}</td>
<td><a href="https://www.instagram.com/{h}/">@{h}</a><br>
<small>{html.escape(profile.get('full_name') or '')}</small><br>
<small>{row.get('followers') or '?'} followers</small></td>
<td class="bio">{html.escape(profile.get('bio') or '')}</td>
<td>{row.get('endorsements')}{_sources(row)}</td>
<td>{disc}</td>
<td><ul class="caps">{caps}</ul></td>
<td><input type="checkbox" class="keep"{checked}></td>
</tr>"""


def render(city: str, name: str, ranked: list[dict], rejected: list[dict]) -> str:
    ranked = sorted(ranked, key=rank_key, reverse=True)
    rows = []
    for i, r in enumerate(ranked, 1):
        rows.append(_row(i, r))
        if i == TARGET:
            rows.append(f'<tr class="cut"><td colspan="8">top {TARGET}</td></tr>')
    rej = "".join(f"<li>@{html.escape(r['handle'])} — {html.escape(r.get('reason') or '')}</li>"
                  for r in rejected)
    c = html.escape(city)
    return f"""<!doctype html>
<meta charset="utf-8">
<title>{html.escape(name)} creators</title>
<style>
body{{font:14px/1.4 system-ui;margin:16px}} table{{border-collapse:collapse;width:100%}}
td{{border-top:1px solid #ddd;padding:6px;vertical-align:top}} img{{width:64px;height:64px;border-radius:50%;object-fit:cover}}
.noimg{{width:64px;height:64px;border-radius:50%;background:#eee}} .bio{{max-width:22em;white-space:pre-wrap}}
ul{{margin:0;padding-left:1.2em}} .caps li{{max-width:30em;color:#444}} q{{color:#666}}
.m\\+{{color:green}} .m-{{color:#b00}} .rank{{color:#888}} .cut td{{background:#fff3cd;text-align:center}}
#cmd{{position:sticky;bottom:0;background:#fff;padding:8px;border-top:2px solid #333}}
code{{user-select:all}}
</style>
<h1>{html.escape(name)}: {len(ranked)} ranked, {len(rejected)} rejected</h1>
<p>Tick the ones to keep. The command at the bottom updates as you go.</p>
<table>
<tr><th></th><th></th><th>handle</th><th>bio</th><th>endorsed</th><th>disclosed/hosted</th><th>recent captions</th><th>keep</th></tr>
{''.join(rows)}
</table>
<details><summary>{len(rejected)} rejected</summary><ul>{rej}</ul></details>
<div id="cmd"><code id="k">ingest keep {c}</code> <button id="copy">copy</button></div>
<script>
const key = "keep:{c}";
let kept = new Set(JSON.parse(localStorage.getItem(key) || "[]"));
document.querySelectorAll("tr[data-handle]").forEach(tr => {{
  const h = tr.dataset.handle, box = tr.querySelector(".keep");
  if (box.checked) kept.add(h); else box.checked = kept.has(h);
  box.onchange = () => {{ box.checked ? kept.add(h) : kept.delete(h); save(); }};
}});
function save() {{
  localStorage.setItem(key, JSON.stringify([...kept]));
  document.getElementById("k").textContent = "ingest keep {c} " + [...kept].join(" ");
}}
document.getElementById("copy").onclick = () =>
  navigator.clipboard.writeText(document.getElementById("k").textContent);
save();
</script>
"""
```

- [ ] **Step 2: Add a render smoke test to `test_score.py`**

Append before `if __name__`:

```python
def test_sheet_renders() -> None:
    from ingest.sheet import render
    row = {"handle": "eatsatx", "city": "austin", "endorsements": 2, "followers": 5000,
           "status": "ranked", "avatar_path": "media/avatars/eatsatx.jpg",
           "sources": '[{"url":"https://r.com","quote":"honest <b>","polarity":"recommended","angle":"reddit"}]',
           "profile": '{"full_name":"E","bio":"Austin","posts":[{"caption":"Tacos & more"}]}',
           "scores": '{"disclosed":1,"hosted":2,"disclosure_rate":0.5}',
           "disclosure_rate": 0.5}
    page = render("austin", "Austin, Texas", [row], [{"handle": "brand", "reason": "not a person"}])
    assert "@eatsatx" in page and "honest &lt;b&gt;" in page and "Tacos &amp; more" in page
    assert "1/2 (50%)" in page and "not a person" in page
    assert "ingest keep austin" in page
```

and add `test_sheet_renders()` to the `__main__` block.

- [ ] **Step 3: Run it**

Run: `python test_score.py`
Expected: `score checks passed`

- [ ] **Step 4: Write the sheet from `cmd_score`**

Import: add `sheet` to the `from . import (...)` list. Replace the last three lines of `cmd_score` with:

```python
    ranked = [dict(r) for r in db.candidates(conn, city, "ranked", "kept")]
    rejected = [dict(r) for r in db.candidates(conn, city, "rejected")]
    out = Path(f"review-{city}.html")
    out.write_text(sheet.render(city, name, ranked, rejected))
    print(f"[{city}] {len(ranked)} ranked, {len(rejected)} rejected -> open {out}, "
          f"tick keepers, then run the `ingest keep` command it composes")
```

- [ ] **Step 5: Ignore the generated sheets**

Append to `.gitignore` under the "generated outputs" block:

```
review-*.html
```

- [ ] **Step 6: Live check**

Run: `ingest score austin && open review-austin.html`
Expected: a page with avatars rendering (relative `media/avatars/...` paths resolve because the file is in the repo root), sources linked, checkboxes that survive a reload, and the command line updating as boxes are ticked.

- [ ] **Step 7: Commit**

```bash
git add ingest/sheet.py ingest/cli.py test_score.py .gitignore
git commit -m "sheet: per-metro review page with keep checkboxes; ingest score writes it"
```

---

### Task 8: `ingest keep`

**Files:**
- Modify: `ingest/cli.py` (`cmd_keep`, parser, dispatch)

**Interfaces:**
- Consumes: `db.set_candidate`, `db.mark_creator_kept`, `cmd_add`.
- Produces: CLI `ingest keep <city> handle [handle ...] [--no-push]`.

- [ ] **Step 1: Add `cmd_keep` after `cmd_score`**

```python
def cmd_keep(conn, city: str, handles: list[str], push: bool) -> None:
    """The review sheet's output: mark candidates kept, give them a creators
    row with city and avatar, and add them to creators.txt under a # <city>
    line. Only ranked (or already kept) candidates are accepted -- keeping a
    rejected one is done by hand, on purpose, with `sqlite3`."""
    discover.city_name(city)
    handles = [h.strip().lstrip("@").lower() for h in handles if h.strip()]
    ok = {r["handle"]: r for r in db.candidates(conn, city, "ranked", "kept")}
    unknown = [h for h in handles if h not in ok]
    if unknown:
        raise SystemExit(f"not ranked for {city}: {', '.join(unknown)}")
    ts = now_iso()
    for h in handles:
        db.set_candidate(conn, h, city, status="kept", updated_at=ts)
        db.mark_creator_kept(conn, h, city, ok[h]["avatar_path"], ts)
    conn.commit()

    path = Path("creators.txt")
    listed = {l.strip().lstrip("@").lower() for l in path.read_text().splitlines()
              if l.strip() and not l.strip().startswith("#")} if path.exists() else set()
    if any(h not in listed for h in handles):
        with path.open("a") as f:
            f.write(f"# {city}\n")
    cmd_add(conn, handles, push)
    print(f"[{city}] {len(handles)} kept; {sum(1 for h in handles if not ok[h]['avatar_path'])} "
          "without an avatar")
```

- [ ] **Step 2: Parser and dispatch**

```python
    p = sub.add_parser("keep",
                       help="creator discovery stage 5: keep the ticked candidates "
                            "(the review sheet composes this command)")
    p.add_argument("city")
    p.add_argument("handles", nargs="+")
    p.add_argument("--no-push", action="store_true",
                   help="update creators.txt but don't commit or push")
```

```python
        elif args.cmd == "keep":
            cmd_keep(conn, args.city, args.handles, not args.no_push)
```

- [ ] **Step 3: Live check**

Run: `ingest keep austin <two ranked handles> --no-push`
Expected: `added @h1`, `added @h2`, then `[austin] 2 kept; 0 without an avatar`.

Run: `tail -3 creators.txt && sqlite3 -header -column reels.db "SELECT handle, city, avatar_path FROM creators WHERE city='austin'"`
Expected: `# austin` then the two handles; two creators rows with city and avatar path.

Run: `ingest keep austin somebrandaccount --no-push`
Expected: `not ranked for austin: somebrandaccount`, exit 1, no changes.

- [ ] **Step 4: Commit**

```bash
git add ingest/cli.py creators.txt
git commit -m "keep: mark candidates kept, record city + avatar, append to creators.txt"
```

---

### Task 9: README + first metro end to end

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Add a README section**

After the section that documents `ingest collect` (search for `## ` headings near line 159 and insert before the next `## `):

```markdown
## Creator discovery

Finds ~30 trusted food reviewers per metro. Design:
`docs/superpowers/specs/2026-09-20-creator-discovery-design.md`.

```bash
ingest discover austin        # web search (press, Reddit, "honest") + prefilter. No Instagram.
ingest profiles austin        # bio, 30 captions, avatar per candidate. Instagram, paced,
                              # person hours only, resumable -- run it in sittings.
ingest score austin           # one Claude call per profile; writes review-austin.html
open review-austin.html       # tick keepers; the page composes the next command
ingest keep austin h1 h2 ...  # -> creators.txt (# austin section), media/avatars/<h>.jpg
```

Metros: `portland seattle austin miami new-orleans nyc boston chicago phoenix
minneapolis nashville philadelphia dc`.

What "trusted" means and how it is measured is in the spec. What it does
not measure: whether a creator ever posts a negative take -- thirty captions
cannot show that. Stance rows accumulate once they are ingested.

Knobs (env): `DISCOVER_MODEL` (default claude-opus-5), `MIN_FOLLOWERS`
(3000), `PROFILE_POSTS` (30), `PROFILE_PAUSE_MIN/MAX` (20/40 s between
profiles). `ingest profiles` needs the same Full Disk Access terminal as
`collect`.
```

If Task 5's probe fell back to 12 captions, add one line to this section saying so.

- [ ] **Step 2: Run the full test set**

Run: `for t in test_candidates_db.py test_discover.py test_profiles.py test_score.py test_pace.py; do python $t || exit 1; done`
Expected: five `... checks passed` lines.

- [ ] **Step 3: Finish Austin end to end**

Run `ingest discover austin` (all three angles), then `ingest profiles austin` in sittings until it reports nothing left, then `ingest score austin`, review the sheet, `ingest keep austin ...`.

Record in the commit message: candidates found, dropped at prefilter, fetched, fetch_failed, ranked, rejected, kept. If ranked < 30, say so; do not pad.

- [ ] **Step 4: Commit**

```bash
git add README.md creators.txt
git commit -m "docs: creator discovery; austin: N found, N ranked, N kept"
```

Then run the remaining twelve metros the same way, one commit per metro, `discover` for all of them first (no Instagram) so the profile sittings can go back to back.

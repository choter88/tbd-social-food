-- Two-layer storage:
--   posts       = raw layer, written once per reel (fetch + transcribe results)
--   extractions = derived layer, re-runnable any time the prompt changes
-- The split means changing the extraction prompt never requires re-fetching
-- or re-transcribing anything.
--
-- Migration policy: the raw layer (posts) is additive only — bump
-- user_version and apply ALTER TABLE steps in ingest/db.py. The derived
-- layer (extractions/mentions) may instead be rebuilt outright, since
-- `ingest reextract` regenerates it from stored posts.
--
-- v2: added 'video' to location_source (on-screen text in sampled frames).
-- v3: added name_source — the validation tracker's "Signal used" column
--     tracks where the restaurant NAME came from, which can differ from
--     where the location came from.
-- v4: added recommendation + total_price_if_stated. The map wants a clean
--     "would they recommend it" filter instead of parsing free-text
--     overall_verdict, and reviewers often state one total instead of
--     itemized dish prices.
-- v5: split extractions into a per-run parent (extractions: one row per
--     `ingest url`/`reextract` call, holding honesty/bias signals) and a
--     per-restaurant child (mentions: one row per restaurant the reel
--     actually names). Round-up reels ("Top 10 in the SFV") name several
--     restaurants in one reel — the old one-restaurant-per-row shape had
--     no way to represent that.
-- v6: added rank — countdown-style round-ups ("Number 10... Number one...")
--     state each restaurant's position explicitly; worth keeping structured
--     rather than buried in overall_verdict text.
-- v7: added items — one row per dish/drink (or the venue overall) with an
--     ordinal stance and verbatim evidence. One recommendation per post
--     collapsed "best pastrami in LA" and "yeah it was solid" into the
--     same bucket; the per-item stance is the product's actual signal.
--     Additive (no rebuild): old extractions simply predate items.
-- v8: added extractions.content_type — the map wants local restaurant
--     reviews, but creators also post chain fast-food takes, grocery
--     hauls, and at-home recipes, and those were being extracted as if
--     they were restaurant reviews. Additive (ALTER TABLE).
-- v9: added creators — per-handle collection state, so a repeat visit can
--     scroll only until it reaches reels already ingested instead of
--     re-walking the whole profile. Additive (CREATE TABLE).
-- v10: added places — one row per real restaurant, merged across every
--     mention of it, with geocoded coordinates and (optionally) contact
--     details. mentions stay per-review; places is what a map renders.
--     Additive (CREATE TABLE).
-- v11: added posts.attempts — how many times Instagram refused a reel, so a
--     permanently dead URL stops being retried forever.
-- v12: added posts.segments, dish_frames and post_frames — the frames pass
--     is the LAST read of the stored videos before they are deleted, so
--     everything derived from a video now lives in the database or in the
--     1 fps strip beside it: the transcript with timestamps (segments), the
--     frame that best shows each dish (dish_frames), and one hero food frame
--     and one venue frame per reel (post_frames). Additive.
-- v13: added candidates — creator discovery: every handle a web search
--     surfaced for a metro, and what each later stage learned about it
--     (prefilter verdict, profile, avatar, scores, keep/drop). Also
--     creators.city and creators.avatar_path, filled when a candidate is
--     kept. Additive (CREATE TABLE + ALTER TABLE).
-- v14: the language layer. posts.language is what whisper heard (ISO 639-1);
--     quotes stay in the creator's own words and gain an English
--     translation (*_en, NULL when the original is English), each dish a
--     canonical English name (items.item_en) and each place its cuisine and
--     its name in its own script (mentions.restaurant_name_native; the
--     restaurant_name column stays Latin, so keys and geocoding are as
--     before). Additive (ALTER TABLE).
-- v15: added embeds — whether Instagram's embed of a reel carries its video
--      (video), only a still that links to Instagram (image: a licensed
--      track keeps the file out), or its broken page (broken); unknown when
--      the page could not be read. Rechecked over time: ingest/embeds.py.
-- v16: the raw_metadata fields anything reads, as columns: posts.username
--     and full_name (the exports' handle and display name) and the post's
--     Instagram location tag (location_*). raw_metadata was 80% of the file
--     -- every post carried the creator's timeline, every rendition's
--     signed CDN URL and a DASH manifest -- and the exports parsed all of
--     it to find a handle. Those parts are no longer stored (db.slim_meta);
--     `ingest slim-metadata` brings older rows in line. Additive (ALTER
--     TABLE).
-- v17: places.name_source — 'review' when the pin review (apply_pin_review.py)
--     set display_name to a spelling Peter corrected, so the site's export
--     shows it even where it reads nothing like ours. Additive (ALTER TABLE).

CREATE TABLE IF NOT EXISTS posts (
    id                INTEGER PRIMARY KEY,
    url               TEXT NOT NULL,
    shortcode         TEXT NOT NULL UNIQUE,
    reviewer_handle   TEXT,
    upload_date       TEXT,   -- ISO date (YYYY-MM-DD)
    duration_seconds  REAL,
    caption           TEXT,
    transcript        TEXT,
    transcript_engine TEXT CHECK (transcript_engine IN ('caption', 'whisper_local', 'whisper_api')),
    low_content       INTEGER NOT NULL DEFAULT 0,  -- 1 = transcript under ~50 chars (music-only reel)
    status            TEXT NOT NULL CHECK (status IN ('ok', 'fetch_failed', 'transcribe_failed', 'extract_failed')),
    error             TEXT,
    fetched_at        TEXT,   -- ISO timestamp, UTC
    -- The reel's metadata as fetched (yt-dlp's info JSON, or reelpage.to_meta
    -- with the page's post object under "ig"), minus the bulky parts nothing
    -- reads: see db.slim_meta.
    raw_metadata      TEXT,
    -- Failed tries. Deliberately NOT in POST_COLUMNS: upsert_post rewrites
    -- every column it knows about, so counting attempts there would reset
    -- the count on the very write that records the failure.
    attempts          INTEGER NOT NULL DEFAULT 0,
    -- Transcript with timestamps: JSON [[from_s, to_s, text], ...], written
    -- by `ingest frames`. The plain `transcript` column above has no timing,
    -- and timing is what lets a frame be matched to the moment a dish is
    -- named. Kept because the videos it came from are being deleted.
    segments          TEXT,
    -- ISO 639-1 code of what whisper heard ("en", "ja"); NULL before v14 or
    -- with no audio.
    language          TEXT,
    -- v16, copied out of raw_metadata as fetched (db.meta_fields). NULL on
    -- rows written before v16 until `ingest slim-metadata` fills them.
    username          TEXT,     -- the @username Instagram credits ('channel')
    full_name         TEXT,     -- that account's display name ('uploader')
    -- The post's location tag (ig.location): a place, or often just a city.
    -- NULL when untagged, and on reels fetched through yt-dlp, which never
    -- recorded one. lat/lng can be NULL on a tag that has a name.
    location_pk       TEXT,     -- Instagram's id for the place, as text
    location_name     TEXT,
    location_lat      REAL,
    location_lng      REAL
);

-- One row per extraction run (one `ingest url` / `reextract` call for a post).
CREATE TABLE IF NOT EXISTS extractions (
    id                    INTEGER PRIMARY KEY,
    post_id               INTEGER NOT NULL REFERENCES posts(id),
    model                 TEXT,
    honesty_score         REAL,   -- 0 (likely paid/biased) to 1 (reads as a genuine unpaid opinion)
    sponsorship_disclosed INTEGER NOT NULL DEFAULT 0,  -- explicit "#ad"/"gifted"/"partnership" found in caption, audio, or on screen
    -- what kind of reel this is: restaurant_review / fast_food / home_cooking /
    -- grocery_find / other. Enum enforced by the extraction JSON schema, not a
    -- CHECK, because ALTER TABLE (the v8 migration) can't add constraints.
    content_type          TEXT,
    raw_response          TEXT,   -- raw model output, kept for debugging prompt changes
    extracted_at          TEXT    -- ISO timestamp, UTC
);

-- One row per restaurant a reel actually names. Almost always one row per
-- extraction (mention_type 'dedicated'); round-ups produce several
-- (mention_type 'roundup'). A reel that names no restaurant (music-only,
-- off-topic) produces zero rows for its extraction.
CREATE TABLE IF NOT EXISTS mentions (
    id                     INTEGER PRIMARY KEY,
    extraction_id          INTEGER NOT NULL REFERENCES extractions(id),
    restaurant_name        TEXT,
    location_text          TEXT,
    city                   TEXT,
    dishes                 TEXT,   -- JSON array of {name, verdict, price_if_stated}
    overall_verdict        TEXT,
    rating_if_stated       TEXT,
    notable_quote          TEXT,
    location_source        TEXT CHECK (location_source IN ('caption', 'audio', 'video', 'none')),
    name_source            TEXT CHECK (name_source IN ('caption', 'audio', 'video', 'none')),
    recommendation         TEXT CHECK (recommendation IN ('recommend', 'not_recommend', 'mixed', 'unclear')),
    total_price_if_stated  TEXT,   -- e.g. "$45 for two"; only when the reviewer states one figure, never computed from dishes
    mention_type           TEXT CHECK (mention_type IN ('dedicated', 'roundup')),
    rank                   INTEGER,  -- position in a countdown/ranked list ("Number 3 is..."), or null if unranked/dedicated
    confidence             REAL,   -- 0 to 1, how confident these fields are right for this restaurant
    restaurant_name_native TEXT,   -- the name in its own non-Latin script ("麺屋 猪一"); restaurant_name is Latin
    cuisine                TEXT,   -- short English label: "Japanese", "Neapolitan pizza"
    notable_quote_en       TEXT,   -- English translation of notable_quote; NULL when that is English
    overall_verdict_en     TEXT    -- English translation of overall_verdict; NULL when that is English
);

-- One row per item the creator actually ate, drank, or showed at a mention,
-- plus one venue-overall row (item IS NULL). stance is deliberately ordinal,
-- not numeric: a number would get averaged across creators, and averaging is
-- what this product exists to argue against. Quotes and evidence spans are
-- verbatim (enforced in extract.normalize — non-verbatim rows are dropped,
-- claims without surviving evidence are demoted to 'mentioned').
CREATE TABLE IF NOT EXISTS items (
    id              INTEGER PRIMARY KEY,
    mention_id      INTEGER NOT NULL REFERENCES mentions(id),
    item            TEXT,    -- the dish/drink as the creator named it; NULL = the venue overall
    item_type       TEXT CHECK (item_type IN ('dish', 'drink', 'venue')),
    stance          TEXT NOT NULL CHECK (stance IN ('must_order', 'recommended', 'mentioned', 'mixed', 'avoid')),
    verbatim_quote  TEXT,    -- their exact words about this item, character for character
    evidence        TEXT,    -- JSON array of {span, marker}; spans are verbatim from caption/transcript
    price_if_stated TEXT,
    named           INTEGER, -- 1 = they said/showed the item's actual name (vs "this", "the sandwich")
    actionable      INTEGER, -- 1 = a reader could order this without watching the video
    condition       TEXT,    -- praise qualifier ("for the price", "if you like spice"), or NULL
    item_en         TEXT,    -- canonical English name, lowercase ("karaage", "al pastor tacos"): what dishes match on across languages
    verbatim_quote_en TEXT   -- English translation of verbatim_quote; NULL when that is English
);

-- One row per creator we collect from: what we know about their profile
-- between runs. A handle absent here has never been harvested, which is what
-- makes the first pass deep (newest N) and later passes incremental (stop on
-- reaching reels we already have).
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

-- One row per real-world restaurant, keyed by a normalized name+city, so the
-- same place reviewed by four creators is geocoded once rather than four
-- times. mentions remain per-review (that IS the product -- four independent
-- opinions); places is the physical thing a map pin points at.
--
-- `flag` records why a place has no usable coordinates, because "we could not
-- resolve this" and "we did not try" are different facts and both beat a
-- confidently wrong pin. `precision` survives to the UI so an approximate pin
-- can be drawn differently from an exact one -- a viewer who sees a hollow
-- pin knows not to trust the corner it sits on.
CREATE TABLE IF NOT EXISTS places (
    place_key       TEXT PRIMARY KEY,  -- normalized "name|city"; the merge key
    name            TEXT,              -- as our extractor read it
    display_name    TEXT,              -- geocoder's spelling, when it corrects ours
    city            TEXT,
    street_address  TEXT,
    lat             REAL,
    lon             REAL,
    precision       TEXT CHECK (precision IN ('poi', 'rooftop', 'street', 'none')),
    source          TEXT,              -- arcgis | instagram (the reel's own location tag) | nominatim | manual
    match_score     REAL,
    flag            TEXT CHECK (flag IN ('AMBIGUOUS', 'LOW_SCORE', 'NAME_DIFFERS', 'NOT_FOUND')),
    query           TEXT,              -- what we actually asked, for debugging a bad match
    tel             TEXT,
    web             TEXT,
    contact_name    TEXT,              -- OSM's name for whatever it matched, to audit the guard
    resolved_at     TEXT,
    contacts_at     TEXT,
    name_source     TEXT               -- 'review': display_name is Peter's corrected spelling (v17)
);

-- ── frames ──────────────────────────────────────────────────────────
-- One row per dish/drink item, written by `ingest frames`. Rows exist even
-- when the dish is never on screen (shown = 0): "we looked and it isn't
-- there" is the answer that stops a rerun from asking again. `t` is a whole
-- second, so every pick also names a file in the reel's archive strip.
-- `path` is relative to FRAMES_DIR and is NULL below STORE_MIN confidence.
CREATE TABLE IF NOT EXISTS dish_frames (
    item_id     INTEGER PRIMARY KEY REFERENCES items(id),
    t           INTEGER,
    confidence  REAL NOT NULL,
    shown       INTEGER NOT NULL,
    why         TEXT,
    model       TEXT,
    path        TEXT,
    created_at  TEXT NOT NULL
);

-- One row per reel: the frame that best sells its food, and the frame that
-- best shows the place. Extracted now because the videos are going away;
-- nothing renders them yet.
CREATE TABLE IF NOT EXISTS post_frames (
    post_id     INTEGER PRIMARY KEY REFERENCES posts(id),
    hero_t      INTEGER,
    hero_conf   REAL,
    venue_t     INTEGER,
    venue_conf  REAL,
    model       TEXT,
    created_at  TEXT NOT NULL
);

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

-- One row per published reel's embed page (ingest/embeds.py). Not columns
-- on posts: those are written once, and an embed's state changes (a music
-- claim, a takedown), so it carries when it was last checked.
CREATE TABLE IF NOT EXISTS embeds (
    shortcode   TEXT PRIMARY KEY,
    state       TEXT NOT NULL CHECK (state IN ('video', 'image', 'broken', 'unknown')),
    checked_at  TEXT NOT NULL,          -- UTC ISO, the last check
    attempts    INTEGER NOT NULL DEFAULT 1,
    detail      TEXT
);

-- Last on purpose: a migration stopped partway must not already read as v16.
PRAGMA user_version = 17;

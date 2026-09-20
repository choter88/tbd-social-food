# Split-profile ingest: reel pages in an anonymous browser, the account only scrolls grids

Date: 2026-09-18
Status: proposed

## Problem

On 2026-09-17 the account received an Instagram "suspicious activity /
automated behavior" checkpoint about an hour into a run, and the run then
made ~215 API calls with a dead session plus 10 logged-out profile visits
before it was stopped. The next day the account still worked for fetches but
every profile grid stopped paginating at 12 tiles. The same shape appeared on
2026-09-14. What Instagram saw from this one session:

1. **Volume.** 1,900 reels/day at peak (`posts.fetched_at`, Sep 6-7 and 13),
   from 100-150 creators/day. `FIRST_RUN_LIMIT=300` across 132 creators is
   where the 14k-URL backlog comes from.
2. **Every reel "view" was a bare API call.** yt-dlp hits
   `/api/v1/media/{id}/info/` once per reel and never loads a page. The
   session's activity was ~100% metadata fetches.
3. **One session, three clients.** Safari's cookies were used from real
   Safari 26.2, from Playwright Chromium 151 (`navigator.webdriver=true`),
   and from curl_cffi impersonating Safari 26.0.1 -- and `collect` re-injected
   Safari's cookies into Chromium every bout, including the device-identity
   cookies, so one device id kept changing fingerprint.
4. **No circuit breaker.** `MAX_CONSECUTIVE_FAILURES` only counts exceptions
   that escape `process_url`; a `fetch_failed` is recorded and swallowed, so
   215 in a row never tripped it.

URL order is already shuffled at three levels and is not a tell.

## Goal

The account does only light work -- profile-grid scrolls, as many as fit in
the working-day windows already in place -- from one steady browser
identity. Reel pages are viewed and downloaded in a second browser profile
that is never logged in, so the heavy path has no account to flag. Any block
signal stops the run at once. Daily reel volume is capped.

## Non-goals

- No proxies, no second account, no fingerprint spoofing. `navigator.webdriver`
  stays as it is.
- No automatic fallback of blocked reels onto the logged-in profile.
- No DASH/segment reassembly. Instagram inlines a progressive MP4; a reel
  without one is a per-reel failure.
- No change to transcription, extraction, geocoding, contacts, frames, or the
  publish step.

## Decisions already made

- `FIRST_RUN_LIMIT` 300 -> **50**.
- Prune `urls.txt` to the **50 newest pending per creator** once (14,155
  pending -> ~5,000; ~9,100 dropped). Dropped lines are written to
  `urls.pruned.txt`, not discarded.
- **No daily profile cap.** Profiles are bounded only by sittings and
  bedtime (`pace.WAKE_RANGE`/`BED_RANGE`, `SESSION_*`, `BREAK_*`).
- ~~`DAILY_REEL_CAP` default **200**, on the anonymous profile.~~ Removed
  2026-09-19 after the first live day hit it by 09:30: reels, like
  profiles, are bounded only by the working-day windows. The breaker is
  the backstop.

## Architecture

Two persistent Playwright Chromium profiles, both headed, both opened and
closed per bout as `collect` does today:

| profile | logged in | job | cookies |
|---|---|---|---|
| `.pw-profile` (existing) | yes | scroll `/{handle}/reels/` grids | borrowed from Safari **only when the profile has no session** |
| `.pw-anon` (new, gitignored) | never | open `/reel/{code}/`, download the MP4 | none, ever |

yt-dlp leaves the Instagram path. It remains a dependency solely for
`collect.browser_cookies()` (reading Safari's cookie store). curl_cffi and
`fetch.impersonate_target` are removed.

Per-profile device cookies (`datr`, `mid`, `ig_did`) are never overwritten,
so Instagram sees two steady clients.

## Components

### `ingest/reelpage.py` (new) -- browser-native reel fetch

`fetch_reel(page, shortcode) -> (meta, mp4_bytes)`; raises `Blocked` or
`ReelUnavailable`.

1. `page.goto("https://www.instagram.com/reel/{code}/")`.
2. Classify the page (see *Outcomes*). Anything but `ok` is handled there.
3. Dismiss the logged-out signup modal if present (a person closes it).
4. Dwell `pace.jitter(3, 8)` seconds.
5. Locate the post object: parse the inlined `<script type="application/json"
   data-sjs>` payloads and walk them for a dict that has both `code ==
   shortcode` and `video_versions`. Walking for the object rather than
   addressing a fixed path survives Instagram moving the wrapper.
6. Pick the MP4: the smallest `video_versions` entry with `height >=
   fetch.STORE_HEIGHT`, else the largest. `shrink()` still normalizes.
7. Download **inside the page**: `page.evaluate` an async `fetch(url)` ->
   `arrayBuffer` -> base64, decoded in Python. The download is the browser's
   own request; nothing Python-side ever talks to Instagram or its CDN.
   (Verified 2026-09-18: 10.1 MB `video/mp4` in 2.9 s from a logged-out page.)

`meta` carries exactly the keys the pipeline reads today, mapped from the
post object, plus the whole post object under `ig` so nothing is lost:

| meta key | from post object |
|---|---|
| `id` | `code` |
| `channel` | `owner.username` (or `user.username`) |
| `uploader` | `owner.full_name` |
| `uploader_id` | `owner.id` / `owner.pk` |
| `description` | `caption.text` (may be null) |
| `timestamp` | `taken_at` |
| `upload_date` | `taken_at` as `YYYYMMDD` UTC (what `process_url` expects) |
| `duration` | `video_duration` |
| `source` | literal `"reelpage"` |

`cli._handle()` keeps reading `channel`, so exports are unchanged.

#### Outcomes

| outcome | detected by | effect |
|---|---|---|
| `ok` | post object with `video_versions` found | fetch |
| `unavailable` | "Sorry, this page isn't available" | `ReelUnavailable` -> `fetch_failed`, attempts bumped (as today) |
| `no_video` | post object found, no `video_versions` (image/carousel) | `ReelUnavailable`; attempts set to `MAX_ATTEMPTS` -- never retried |
| `login_wall` | final URL under `/accounts/login`, or `input[name=username]` present with no post object | **`Blocked`** |
| `challenge` | final URL contains `/challenge`, or "try again later" text, or document status 429 | **`Blocked`** |
| `unknown` | none of the above (empty shell, navigation error) | `fetch_failed`; **3 consecutive `unknown` -> `Blocked`** |

### `ingest/fetch.py`

Keeps `parse_shortcode`, `video_path`, `shrink`, `height_of`, `has_audio`,
`sample_frames`, `STORE_HEIGHT`, `MEDIA_DIR`. `fetch(url, browser)` becomes
`fetch(url, page)`: writes `media/{code}.mp4` from `reelpage.fetch_reel`,
then the existing `shrink` -> `has_audio` -> WAV steps unchanged. The yt-dlp
`YoutubeDL` download and all impersonation code are deleted.

### `ingest/collect.py`

- `FIRST_RUN_LIMIT` default 50.
- On opening the context, load `https://www.instagram.com/` and check for a
  session (no `input[name=username]`). Borrow Safari's cookies **only if
  there is none**, then reload. Never inject over a live session.
- `diagnose()`'s challenge and login-page cases raise `Blocked` instead of a
  per-handle `RuntimeError`; the "isn't available" and "no post links" cases
  stay per-handle.

### `ingest/breaker.py` (new)

- `class Blocked(Exception)`: `reason`, `profile` ("account" | "anon").
- `.blocked-until` (gitignored): ISO timestamp. `trip(reason)` writes
  now + `BLOCK_COOLOFF_HOURS` (default 12) and logs the reason.
  `blocked_until() -> datetime | None`.
- `reels_today(conn) -> int`: rows in `posts` whose `fetched_at` falls in the
  local calendar day. Attempts count -- a failed try is still a page load
  Instagram saw. `fetched_at` is stored UTC; the day boundary is local.

### `ingest/cli.py`

- `run`: refuses to start while `.blocked-until` is in the future (prints it,
  exits 0 so launchd does not retry-storm). Catches `Blocked` from either
  profile: trips the breaker, prints why, ends the run.
- `fetch_urls`: `process_url` returns the outcome; `login_wall`/`challenge`
  propagate as `Blocked`; three consecutive `unknown` raise `Blocked`.
  The existing `MAX_CONSECUTIVE_FAILURES` guard for escaped exceptions stays.
- `cmd_run` bout loop:
  - `BOUT_CREATORS` stays `(2, 4)`; `BOUT_FETCHES` becomes `(6, 10)`. With
    ~200 reels/day spread over ~40-50 bouts this keeps a bout at ~10 minutes,
    so the 132-creator roster fits inside one day's windows.
  - Before each reel chunk: if `reels_today >= DAILY_REEL_CAP`, skip the
    chunk. Bouts continue **profile-only** until the plan is exhausted; the
    day ends when the plan is exhausted *and* the cap is reached, or at
    bedtime, whichever first.
  - **The plan is rebuilt from `creators.txt` after every night's sleep**, so
    a multi-day run revisits the roster daily instead of only draining the
    pool after day one.
  - The anonymous context is opened once per bout for its reel chunk and
    closed after, mirroring `collect`.
- `url` and `batch`: use the anonymous profile. `--browser` is accepted and
  ignored there with a one-line note; it remains meaningful for `run` and
  `collect` (cookie source for the logged-in profile).
- `prune-urls --keep N [--dry-run]` (new): for each creator, keep the N
  newest **pending** URLs. Newest = walk that creator's blocks latest-first
  (blocks are appended per run, so later blocks are newer), within a block
  in file order (grid order, newest first). Comment lines and already-`ok`
  URLs are handled as `prune_batch_file` does; dropped URL lines are appended
  to `urls.pruned.txt` with their block comment. Catch-up is unaffected:
  the newest reels of a creator are all either kept (pending) or in `posts`,
  so a scroll meets `KNOWN_RUN_TO_STOP` known reels before reaching the
  dropped tail.

### Config (`.env.example`, README)

```
DAILY_REEL_CAP=200
BLOCK_COOLOFF_HOURS=12
FIRST_RUN_LIMIT=50
```

`BATCH_SLEEP_*`, `COLLECT_PAUSE_*`, `SESSION_*`, `BREAK_*` keep their meaning.
`COOKIES_BROWSER` now only feeds the logged-in profile.

## Data flow

Unchanged tables and columns. `posts.raw_metadata` for new rows is the
`meta` dict above (the yt-dlp shape stops appearing; old rows keep theirs).
`posts.status`/`error`/`attempts` semantics are unchanged. New on-disk state:
`.pw-anon/`, `.blocked-until`, `urls.pruned.txt` (all gitignored except the
last, which is a plain record).

## Error handling

- `Blocked` is the only thing that stops a run early. It carries which
  profile tripped, and the log line says so; the cool-off is the same either
  way.
- Per-reel failures (`unavailable`, `no_video`, `unknown`) are recorded on the
  post row exactly as `fetch_failed` is today, so `--force`, `MAX_ATTEMPTS`,
  and `post_exhausted` keep working.
- A Playwright/network exception inside `fetch_reel` is `unknown`.
- If the post object cannot be found on an otherwise normal page, that is
  `unknown` too -- it is the signal Instagram changed the payload, and three
  in a row stopping the run is the right reaction.

## Testing

Repo style: plain functions, `python test_x.py`.

- `test_reelpage.py`: (a) `meta` mapping from a trimmed post-object fixture
  `test_fixtures/reelpage_post.json` -- keys, `upload_date` formatting, null
  caption; (b) `pick_video()` -- smallest >= 800 else largest; (c)
  `classify()` as a pure function of (final URL, page text flags, post
  object present) covering every outcome row above; (d) `find_post()` locates
  the object inside a nested wrapper and ignores a different `code`.
- `test_breaker.py`: `.blocked-until` round trip and expiry; `reels_today`
  against an in-memory SQLite with rows on both sides of local midnight;
  three-`unknown` rule.
- `test_prune_urls.py`: a temp `urls.txt` with a creator split across two
  blocks -> the newest N come from the later block first; `ok` rows excluded;
  comments preserved; dropped lines land in `urls.pruned.txt`.
- End to end, by hand: `ingest url <public reel>` through `.pw-anon`, then
  a short `ingest run` and a check that `.blocked-until` is honored.

## Rollout

1. Land the code; `pip install -e .` (curl_cffi is dropped from
   `pyproject.toml`).
2. `ingest prune-urls --keep 50` once.
3. Add `.pw-anon/` and `.blocked-until` to `.gitignore`.
4. Wait out any current restriction before the first run (the grid was still
   capped at 12 tiles on 2026-09-18); the breaker will say if it is not over.
5. `run-ingest.sh` and the launchd plist need no change.

# reel-ingest

Local pipeline that turns Instagram Reel URLs (food reviewers reviewing
restaurants) into structured rows in SQLite:

```
URL -> fetch (browser) -> transcribe (whisper) -> structure (Claude) -> SQLite
                                                  ^ reads caption, transcript,
                                                    and sampled video frames
```

Frames matter because reviewers often show the restaurant name only as
on-screen text — never spoken, not in the caption. Claude reads the text
straight from ~a dozen downscaled frames (dense near the start and end of
the reel, where overlays usually sit). This costs roughly 1–2 cents per
reel in vision tokens.

v1 is ingest and extraction only — no UI, no map, no geocoding, no search.

## Setup

### 1. Homebrew installs

```bash
brew install ffmpeg whisper-cpp
```

- `ffmpeg` converts downloaded audio to the 16 kHz mono WAV whisper expects.
- `whisper-cpp` provides the `whisper-cli` binary for local transcription.

Python 3.12+ is required (`python3 --version` to check; `brew install
python@3.12` if you're older than that).

### 2. Whisper model download (one-time, ~1.6 GB)

The brew package ships the binary but not the model weights:

```bash
mkdir -p models
curl -L -o models/ggml-large-v3-turbo.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin
```

`models/` is gitignored, so this download is a one-time local step.

Transcription is local-only — the Anthropic API doesn't accept audio, so it
can't stand in here. If the binary or model is missing, those reels get
flagged `transcribe_failed` with a fix-it message in the `error` column, and
the next batch run retries them (only status-`ok` posts are skipped).

### 3. Python environment

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
playwright install chromium   # one-time browser download for `ingest collect`
```

`-e` is an "editable" install: the `ingest` command runs the code in this
directory directly, so edits take effect without reinstalling.

### 4. API key

```bash
cp .env.example .env
# then edit .env and paste in your key
```

- `ANTHROPIC_API_KEY` — used for extraction (a Haiku-class model by default).
  This is the only API key the pipeline needs; transcription runs locally.

`.env` is gitignored. Never commit keys.

### 5. Two browser profiles

Two Playwright Chromium profiles, two jobs, both gitignored:

- **`.pw-profile/`** is logged in. It only ever scrolls creators' `/reels/`
  grids (`ingest collect`, and the collect half of `ingest run`). Its
  session is borrowed from Safari's cookies (`COOKIES_BROWSER`, via yt-dlp's
  cookie reader) **only when the profile has none** — never re-injected over
  a live session, so its device cookies stay put.
- **`.pw-anon/`** is never logged in. Every reel is fetched here: the page
  is loaded like a viewer would, the post data Instagram inlines is read,
  and the MP4 is downloaded from inside the page. Public reels need no
  account, so the heavy path has no account to flag.

This is intended for your own IP and your own session. Reels are paced with
`BATCH_SLEEP_MIN`–`BATCH_SLEEP_MAX` seconds between them; both profiles are
bounded only by the working-day windows described under `ingest run`.

The browser only fetches. Each downloaded video goes to a small worker pool
(`PROCESS_WORKERS`, default 3) that shrinks, transcribes and extracts it
while the browser moves on to the next reel -- whisper one at a time (it is
a 1.6 GB model on the GPU), the extraction API calls overlapping. That
roughly halves the time per reel, and it means reel pages are loaded faster
than when processing ran inline: raise `BATCH_SLEEP_MIN`/`MAX` to slow them.

A login wall or a checkpoint from either profile stops the run immediately
and writes `.blocked-until` (now + `BLOCK_COOLOFF_HOURS`, default 12); no run
starts before then. Check Instagram in Safari yourself first, then delete the
file if you're sure it has cleared.

## Usage

```bash
# one reel, end to end
ingest url https://www.instagram.com/reel/ABC123/

# a file of URLs, one per line (blank lines and #comments are skipped)
ingest batch urls.txt

# a long unattended run: keep the Mac awake, log to a file, and watch it live
# from another terminal with `tail -f batch.log`. PYTHONUNBUFFERED matters —
# without it Python block-buffers into the file and the log sits empty for
# ~30 reels at a time, and loses whatever is buffered if the process is
# killed. Safe to Ctrl+C and rerun: finished reels are skipped.
caffeinate -i env PYTHONUNBUFFERED=1 ingest batch urls.txt >> batch.log 2>&1

# redo URLs even if already ingested
ingest batch urls.txt --force

# re-run only the extraction stage (e.g. after editing the prompt
# in ingest/extract.py) — no re-fetching, no re-transcribing
ingest reextract
ingest reextract --post-id 42

# where things stand
ingest status

# re-encode already-downloaded videos to 800px (new ones shrink at fetch
# time). Safe to interrupt; already-small videos are skipped.
ingest shrink --dry-run
ingest shrink

# one frame per dish (plus a hero and a venue frame) picked by Claude, and a
# transcript with timestamps, for every reel on the map. --published takes
# the site's own index as "on the map" (what the nightly uses); without it a
# geocoded place in reels.db stands in. Safe to interrupt and rerun;
# finished reels are skipped. See FRAMES_RUNBOOK.md before a full run.
ingest frames --published ../nomnom-publish/src/places.json
ingest frames --limit 10 --model claude-opus-5-5 --effort low
# --archive also writes the archive (every second as HEVC, plus the audio;
# ~29% of the video) that lets prune --videos delete the video. While the
# videos are kept it only duplicates them, and prune --videos --archive
# builds archives as it deletes, so this is rarely needed.
ingest frames --published ../nomnom-publish/src/places.json --archive

# recategorize the reels the site does not show, with the current model,
# through the Batch API: how a reel misread as `other`, or read without its
# city, reaches the map. Geocoding and the next site build do the rest.
ingest reextract --off-map ../nomnom-publish/src/places.json --batch

# compare several runs' picks in one page (one <db>:<frames dir> per model)
ingest frames-sheet a.db:a/frames b.db:b/frames --out sheet.html

# delete the videos that have given up everything: archived (reel by reel,
# with --archive), transcribed, and -- for reels on the map -- framed. Each
# video goes only after its archive reads back whole. Run ./backup.sh to the
# end first: then the video is still in the bucket.
ingest prune --videos --archive --published ../nomnom-publish/src/places.json --dry-run
ingest prune --videos --archive --published ../nomnom-publish/src/places.json

# off-machine backup to Backblaze B2 (rclone): a dated reels.db snapshot,
# media/frames/, media/archive/ and the videos. Copy only -- nothing pruned
# here is deleted there. publish.sh runs it every evening once
# ./b2-setup.sh has stored the bucket and a key restricted to it.
./b2-setup.sh
./backup.sh --dry-run
caffeinate -i ./backup.sh >> backup.log 2>&1 &

# reclaim disk from old runs: deletes .wav files whose transcript is already
# stored (new runs delete theirs automatically). Videos are never touched.
ingest prune --dry-run
ingest prune

# shrink reels.db (one-time, for reels fetched before schema v16; new ones
# are stored slim): drops the creator's timeline, the signed CDN URLs and the
# DASH manifest from each stored raw_metadata and fills posts.username,
# full_name and location_*. Safe beside a running `ingest run`, and to
# interrupt and rerun. The nightly snapshot shrinks at once; the file only
# with --vacuum, which needs ~2x the remaining data free and holds the
# database while it runs (~20s), so do that while the run sleeps.
ingest slim-metadata --dry-run
ingest slim-metadata
ingest slim-metadata --vacuum

# rows for the validation tracker's T1_Extraction tab (Google Sheets):
# copies predictions to the clipboard; paste into the first empty "#" cell
# and Sheets splits the columns automatically
ingest export | pbcopy

# geocoded places as TSV, in the shape the nomnom prototype's export_db.py
# already reads (geo_resolved.tsv and friends)
ingest export-places > geo.tsv

# JSON export. Defaults to the food-related content types
# (restaurant_review, fast_food, grocery_find) — home_cooking and other
# are left out unless you ask for them.
ingest export-json > demo.json
ingest export-json --types all > demo.json
ingest export-json --types restaurant_review > demo.json

# collect reel URLs from creators' profiles (yt-dlp can't enumerate
# profiles). Opens a real browser window and scrolls each reels tab like a
# human would, borrowing your Instagram login from COOKIES_BROWSER's cookie
# store so there's nothing to log into. One creator, several, or a file:
ingest collect somehandle >> urls.txt
ingest collect handle1 handle2 handle3 >> urls.txt
ingest collect --from creators.txt >> urls.txt

# how deep it scrolls is decided per creator, so no --limit is needed:
#   never harvested -> the newest FIRST_RUN_LIMIT (50) reels
#   harvested before -> stops as soon as it reaches reels already ingested
# --limit forces a fixed count and overrides both.
ingest collect somehandle --limit 500 >> urls.txt

# backfill: --deep hides the catch-up watermark, so the scroll runs to the
# limit instead of stopping at reels already ingested. This is how a creator
# harvested at an older, shallower FIRST_RUN_LIMIT gets their back catalog.
# Re-collected URLs cost nothing -- batch skips any reel already fetched.
ingest collect --from creators.txt --deep --limit 300 >> urls.txt

# collect and fetch interleaved, in short bouts, instead of as two long
# phases -- this is what the scheduled run uses. A couple of profiles, then
# a handful of their reels, browser opened and closed around each bout.
ingest run --from creators.txt --urls urls.txt

# cap each creator's pending backlog at its newest 50 (dropped lines go to
# urls.pruned.txt, so nothing is lost). --dry-run to see the counts first.
ingest prune-urls --keep 50
```

`collect` then `batch` has an obvious shape from the outside: forty profile
scrolls back to back, then hours of nothing but downloads. Jitter inside a
phase does not hide the boundary between phases, so `ingest run` alternates
them. Half of each fetch chunk is drawn from the reels that bout just found
(watching a profile and then watching its reels is a real pattern, and a
purely random draw would erase it), the rest from the backlog. Everything
durable still commits as it goes -- URLs appended and the watermark recorded
per creator, posts per reel -- so a killed run loses only the bout in
flight. `collect` and `batch` remain available and unchanged for one-offs.

The creator plan is rebuilt every morning, so a run that spans days keeps
revisiting the roster rather than draining the pool after day one. It holds
only the creators likely to have posted since the last visit: one new reel
expected (their reels a day over the last 60 days, times the days since we
looked), but never twice in a day and never more than 14 days apart.
Never-harvested creators are always in it. Re-scrolling everyone daily meant
58% of profile visits found nothing (2026-10-15), all on the logged-in
account; this cuts the plan from 351 creators to about 100. `ingest status`
prints how many the next plan holds. `REVISIT_MIN_DAYS`/`REVISIT_MAX_DAYS` and
`REVISIT_WINDOW_DAYS` in `.env` tune it; `REVISIT_MAX_DAYS=1` is the old
daily re-scroll.

Bouts on their own still describe someone who never puts the phone down, so
every 3.5-5h the run stops for 45-75 minutes, and it keeps a person's hours:
up between 6:45 and 7:30, in bed between 5:45 and 6:30pm, nothing at all in
between. Both are drawn fresh each night (`WAKE_RANGE`/`BED_RANGE` in
`pace.py`). Tune in `.env` if the account starts getting pushback --
`SESSION_HOURS_MIN`/`MAX` for how long a sitting runs,
`BREAK_MIN_MINUTES`/`MAX` for how long it rests.

The per-creator state lives in the `creators` table (`handle`,
`latest_shortcode` watermark, run counts). A profile grid is newest-first,
so a repeat visit only has to scroll until it runs into reels already in the
database — usually seconds, not minutes. It waits for a *run* of known reels
rather than a single one, because Instagram lets creators pin up to three
posts to the top of their grid and a pinned old reel would otherwise end the
scroll immediately.

Each creator's results are written to `urls.txt` and the `creators` table as
soon as *that creator* finishes, not once at the end of the whole
`--from creators.txt` pass — so stopping a long multi-creator run partway
through only loses whatever the current creator was still scrolling, not
everyone already done.

Incremental mode is still bounded by `FIRST_RUN_LIMIT` (50), not truly
unbounded, on purpose: catch-up depends on this creator's previously
collected reels having actually made it into `posts` (i.e. a `batch` run
reached them). If a run collects a creator's URLs but gets interrupted
before fetching them, nothing looks "known" next time and catch-up won't
fire — without the cap, that creator's *entire* catalog gets scrolled with
nothing to stop it.

```bash
sqlite3 -header -column reels.db "SELECT handle, last_run_at, last_run_found, total_found FROM creators ORDER BY last_run_at DESC LIMIT 10"
```

Output is annotated with `# @handle` comment lines, which `batch` skips, so
appending straight to `urls.txt` stays readable. A creator that fails
(typo, private, deleted) is reported at the end and never aborts the rest.

Cookie borrowing needs Full Disk Access for the terminal you run it from
(macOS protects Safari's cookie store; the grant is per-application). If it
can't read them it says so and falls back to the collect window's own
session, kept in `.pw-profile/` — log in there once by hand and it persists.

Then query the database directly:

```bash
sqlite3 reels.db "SELECT restaurant_name, city, overall_verdict FROM mentions"
```

For browsing rows (including the `dishes` JSON) instead of one-off queries,
[DB Browser for SQLite](https://sqlitebrowser.org/) is a free GUI —
`brew install --cask db-browser-for-sqlite`, then open `reels.db` and use its
"Browse Data" / "Execute SQL" tabs.

## How it's stored

Three tables in `reels.db` (see [ingest/schema.sql](ingest/schema.sql)):

- **`posts`** — the raw layer, written once per reel: caption, transcript,
  metadata as fetched. Expensive to produce (network + transcription), so it
  is never re-derived.
- **`extractions`** — one row per extraction run (`ingest url` / `reextract`
  call), holding whole-reel signals: `honesty_score`, `sponsorship_disclosed`.
- **`mentions`** — one row per restaurant a reel actually names: location,
  dishes, verdicts. A reel is usually about one restaurant (`mention_type`
  `dedicated`); round-up/"best of" reels name several (`roundup`), so this
  is a child table rather than a column on `extractions`.

Both are cheap to re-produce, so `ingest reextract` just appends new rows.
This split from `posts` exists because the extraction prompt will change
many times; re-running it must never require re-fetching or re-transcribing.

**Languages.** Whisper detects the spoken language (`-l auto`; left to its
default it assumes English and *translates* everything else, which stored a
Japanese song as English "speech"). `posts.language` records what it heard.
Quotes, evidence and verdicts stay in the creator's own words; beside them:

- `*_en` (`items.verbatim_quote_en`, `mentions.notable_quote_en`,
  `mentions.overall_verdict_en`): the English translation, NULL when the
  original is English.
- `items.item_en`: the dish's canonical English name, lowercase
  (唐揚げ → "karaage", 평양냉면 → "pyongyang-style cold noodles"). Match
  dishes across languages on this, not on `item`.
- `mentions.cuisine`: a short English label ("Japanese", "Neapolitan pizza").
- `mentions.restaurant_name` is always Latin script (the place key and the
  geocoder query depend on it); `mentions.restaurant_name_native` holds the
  name in its own script, and geocoding tries that first. A name the model
  returns with no Latin letter is kept as the native name only, never keyed.

Things to know:

- **Failures are flagged, not dropped.** Any stage failure records
  `status` (`fetch_failed` / `transcribe_failed` / `extract_failed`) and the
  error message on the post row, and the batch moves on.
- **`low_content = 1`** marks reels whose transcript is under ~50 characters —
  usually music-only reels. They still get extracted, because the caption
  alone often names the restaurant and location.
- **Silent reels are not failures.** Instagram strips the audio track from
  posts that get copyright claims (mostly older ones), so the download has
  video and no sound. Those skip transcription and extract from the caption
  and frames instead, with `transcript_engine` left null — the restaurant
  name is usually on screen anyway.
- **`location_source`** records where the location came from (`caption` /
  `audio` / `video` / `none` — `video` means on-screen text or signage).
  Reviewers often never say the location out loud. When it's `none`, the
  location fields are null — the model is instructed never to guess a city,
  and the code nulls the fields as a second line of defense.
- **`reextract` appends rather than replaces**, so you can compare results
  across prompt versions. The latest extraction row per post is the current one.
- **`recommendation`** (`recommend` / `not_recommend` / `mixed` / `unclear`)
  is a clean field for the map to filter/badge on, separate from the
  free-text `overall_verdict`. `dishes` carries the per-dish verdict and
  price; `total_price_if_stated` is the meal total when the reviewer states
  one figure instead of itemizing.
- **`rank`** captures a round-up's stated position for a restaurant (e.g. a
  "Top 10" countdown), when the reel gives one. Null for dedicated reviews
  and unordered round-ups.
- **`content_type`** classifies the whole reel: `restaurant_review`,
  `fast_food` chain takes, `grocery_find` hauls, `home_cooking`, or
  `other`. Mentions are still extracted whatever the type — `export-json`
  filters to the first three by default, and `--types all` includes the
  rest. Null on extractions from before v8, which matches no filter.
- **`honesty_score`** (0–1) and **`sponsorship_disclosed`** flag likely paid
  or biased content: the score is the model's holistic read (uniform praise
  with zero critique, "thanks to X for having us" phrasing, etc. pull it
  down); the disclosure flag is only set on an explicit "#ad"/"gifted"/
  "partnership" — it never infers disclosure from tone. Neither is a
  guarantee; treat them as a triage signal, not ground truth.
- **WAVs are deleted once transcribed.** They're only whisper's input; the
  transcript lives in SQLite afterwards and ffmpeg can rebuild the audio
  from the video if needed. `ingest prune` sweeps any left by older runs.
- **Videos are stored at 800px tall** — the height `sample_frames()`
  downscales to anyway, so anything larger is disk cost nothing ever reads.
  Downloads now ask Instagram for a source near that height rather than
  1080p (`format_sort: res:800`), which skips the re-encode entirely when a
  smaller format exists. When it doesn't, `shrink()` re-encodes as before;
  it skips anything already at or below 800px, so the two never fight. Measured at about a 73% saving (one reel went 75.7 MB ->
  10.7 MB) for ~2s of CPU. Resolution is the dial that matters: dropping
  30fps to 10fps saves only 19%, because a codec already stores
  near-identical intermediate frames almost for free. Verified on the
  hardest case in the corpus — a reel whose restaurant name appears only as
  on-screen text — which still extracts with `name_source=video` and its
  full street address. `ingest shrink` does the same to videos downloaded
  before this existed.
- Downloaded videos stay in `media/` (gitignored) after processing — frames
  are re-sampled from them on `reextract`, and a future transcription
  improvement never needs to re-download. Reels run ~10–20 MB each, so
  budget a few GB for a full collection.

- **`items`** (one row per dish/drink, plus a venue-overall row) carries the
  per-item `stance` — an ordinal `must_order / recommended / mentioned /
  mixed / avoid`, deliberately never a number (numbers get averaged across
  creators; averaging is what this product argues against). Quotes and
  evidence spans are verbatim from the caption/transcript, enforced in code:
  a paraphrased quote drops its row, a stance above `mentioned` with no
  surviving evidence demotes to `mentioned`.

`embeds` (v15) keeps one row per published reel: whether Instagram's embed of
it (`instagram.com/reel/<code>/embed/`, the only player the site and the app
use) carries its video (`video`), only a still that links to Instagram
(`image`: a licensed track keeps the file out), or its broken page
(`broken`), and when that was last checked. `ingest run` checks 8 to 14 per
bout after its reels, `ingest embeds --limit N` a batch by hand, never more
than `EMBEDS_PER_DAY` (1,200) a local day, so the first pass over the ~20,300
published reels takes about 17 days: reels never checked first, then any
checked more than 60 days ago. An unknown answer never overwrites a known
one. `export-json` carries the state as `embed`; the site's build turns
`image` and `broken` into the clip's `nv` flag.

## Creator discovery

Finds ~30 trusted food reviewers per metro. Design and what "trusted"
means: `docs/superpowers/specs/2026-09-20-creator-discovery-design.md`.

```bash
ingest discover austin        # find pages (press, Reddit, "honest"), read them in a
                              # browser, extract handles, prefilter. No Instagram.
ingest profiles austin        # bio, 30 captions, avatar per candidate. Instagram, paced,
                              # person hours only, resumable -- run it in sittings.
ingest score austin           # one Claude call per profile; writes review-austin.html
open review-austin.html       # tick keepers; the page composes the next command
ingest keep austin h1 h2 ...  # -> creators.txt (# austin section), media/avatars/<h>.jpg
```

Metros: `CITIES` in `ingest/discover.py` (`ingest discover --help` lists the
slugs) -- the 50 biggest US metros, at least one city in every state and DC,
and ten international cities.

Unattended, for several metros at once: run `ingest discover <metro>` for
each (no Instagram; ~11 minutes a metro), then start the sittings:

```bash
cp com.reelingest.discover.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.reelingest.discover.plist
```

`discover-sitting.sh` holds the ingest lock (the profiles open in the
account's browser, which `ingest run` also uses, so the daily run stands
aside), fetches profiles in person hours only, then scores every metro and
keeps each one's top `DISCOVER_KEEP` (default 10) with `ingest keep <metro>
--top N` -- the review sheet's order, no hand review. Then it releases the
lock, kickstarts the daily run (which picks up the new creators), and
removes its own plist. Metros: `DISCOVER_CITIES`. It stops for good on a
block, or on a daytime pass that fetches nothing.

A kept creator's profile photo becomes their site logo automatically
(`ingest site-logos`, run by `site-publish.sh`), so new creators are not
held back from the site for want of one.

`discover` opens a visible Chromium of its own (`.pw-reddit/`, no Instagram
login) to read the pages the search found and to run Reddit's search --
Reddit blocks crawlers and plain HTTP clients, but serves a real browser.
Reddit is the angle that matters most: it is where locals name the
accounts they trust and the ones that "lost all credibility".

Not measured: whether a creator ever posts a negative take. Thirty
captions cannot show that; stance rows accumulate once they are ingested.

Knobs (env): `DISCOVER_MODEL` (default claude-opus-5-5), `SCORE_MODEL` (default claude-sonnet-5-5), `SCORE_BATCH`, `MIN_FOLLOWERS`
(3000), `PROFILE_POSTS` (30), `PROFILE_PAUSE_MIN/MAX` (20/40 s between
profiles). `ingest profiles` needs the same Full Disk Access terminal as
`collect`.

## Duplicate places

The site folds spellings of one restaurant into one pin in its own
`src/canon.py`: spacing, "&"/"+"/"and", plurals ("Taco Masa" = "Tacomasa",
"Pit Burgers" = "Pit Burger"). A misheard or padded name is beyond that --
"Jumunjin" / "Jumin Jin", "Seoul Stop" / "Seoul Stop at The Source OC" -- so
`ingest place-dupes` finds look-alikes in one city (a name that is another plus
words, near-identical letters, or two exact pins on one spot) and has Claude
decide each pair once from the names, addresses, distance and dishes:

```bash
ingest place-dupes --dry-run      # the undecided pairs, nothing asked
ingest place-dupes --limit 200    # judge them (site-publish.sh runs this nightly)
```

Every decision is a row in the site's
`src/pipeline/reference/place_merges.tsv`, which `merge_dupes()` obeys. To
overrule Claude, add a row for the same pair with your name in `by` (and
`same` or `different`): a person's row always wins. When unsure Claude says
`different` -- a missed duplicate is a second pin, a wrong merge is someone at
the wrong restaurant. Two exact pins more than 300 m apart are never asked
about (branches, namesakes).

## Geocoding and contacts

`ingest geocode` turns extracted restaurant names into coordinates; `ingest
contacts` adds phone and website. Both are sequential, rate-limited, and
commit each result as it lands, so a killed run keeps everything it already
finished.

```bash
ingest geocode              # resolve every unresolved place, most-reviewed first
ingest geocode --limit 50   # just the first N
ingest geocode --redo       # re-resolve places already done
ingest contacts             # phone/website for exact-address places only
```

Geocoding merges mentions into a `places` table on a normalized name+city, so
a restaurant four creators reviewed is resolved once rather than four times.
`mentions` stays per-review — four independent opinions is the product;
`places` is the physical thing a pin points at.

**The governing rule is reject, do not settle.** A pin in the middle of "Los
Angeles" looks like data and is not, and a confidently wrong pin sends
someone to the wrong restaurant. So a candidate is only taken when it is a
real point on a real business, and everything declined is recorded as a
`flag` explaining why:

| flag | meaning |
|---|---|
| *(none)* | resolved cleanly |
| `NAME_DIFFERS` | resolved, but the matched name doesn't share a word with ours — **kept with coordinates**, needs review |
| `AMBIGUOUS` | not enough to identify a branch (no city): never asked, or asked in its creator's metro and found more than one (`query` says what was asked) |
| `LOW_SCORE` | the geocoder had candidates; none cleared the bar |
| `NOT_FOUND` | the geocoder had nothing |

The guards, in the order they bite:

- **No city means don't ask.** "Taco Bell" with no branch returns a real store
  at score 100 somewhere arbitrary, and a bare fragment like "Marlborough
  Ave, 4000" matches a real Marlborough Ave two thousand miles away. Both
  produced confident nonsense in testing.
- **A centroid is not a resolution.** ArcGIS `Addr_type` of `Locality`, `Postal`
  and friends is rejected however well it scores.
- **The match must be near its own city.** Each city is geocoded once as a
  rough anchor; a hit further than `RADIUS_KM` (60) away is the right name in
  the wrong metro. The anchor is asked with the state or country the location
  text names ("San Jose, CA", or ArcGIS's `countryCode`), or, when the text
  names none, the one the corpus agrees the city means (`region_hints`: four
  in five of at least five stated texts). A bare "San Jose" is Costa Rica and
  a bare "Venice" is Italy, so a California answer measured against them was
  refused and a same-named place abroad kept.
- **A full street address with its ZIP or postcode is trusted.** The match
  for that query is taken however far the anchor is: it leaves nothing to
  guess.
- **`score >= 80`.** A floor against the tail, not a fine discriminator — in
  practice the score distribution is sharply bimodal.
- **x is longitude, y is latitude.** Asserted, because swapping them is the
  classic bug and it silently puts Los Angeles in Antarctica.

**What that leaves unpinned gets a second look, from data we already have.**
After the geocoder's pass, `ingest geocode` reads two things it never asks
about for every `AMBIGUOUS`, `LOW_SCORE` and `NOT_FOUND` place
(`geocode.Corpus.rescue`): the Instagram location tag on each reel
(`$.ig.location` in `raw_metadata`: a page's name and a point, nothing else),
and where the creator is based. Same rule, so each is taken only when nothing
contradicts it:

- **A reel's own tag is the creator's answer to "where is this".** Taken as
  the pin (`source = 'instagram'`) when a reel *dedicated* to the place tagged
  a business by the same name. "Same" is strict (`same_name`): all of one
  name's distinctive words in the other ("Baekjeong" is "Baekjeong
  Lynnwood"), one string but for spaces ("Pas Joli", "Pasjoli"), or our name
  in its own script inside theirs. Sharing a word is not enough: "Crab N
  Spice" is not "Crab N Grab".
- **A town's tag is no pin.** A tag carries no type, and a city's page looks
  like a restaurant's. A tag is a town when its name is a city the corpus
  knows or ends in a state, a country or such a city ("Venice", "Koreatown,
  Los Angeles"), or when most of the reels carrying it are about other
  restaurants (a food hall, a night market; `shared_tags`).
- **A place with a city** takes its tag only if the tag lies within 30 km of
  a pin in that city, every other reel of it that has a tag is in the same
  metro, and, if any reel did not tag this spot, the corpus knows no other
  branch of the name nearby. This reads only the database, so it runs on
  every place every night.
- **A place with no city** is asked once (its `query` is kept, pinned or
  not) in the one metro all its reels were in: each reel's tag; else the
  city its other mentions name (a New Yorker's San Francisco reel that names
  Celeste in passing is placed in San Francisco, or nowhere until one of its
  places there is pinned); else, for a reel dedicated to the place, its
  creator's home — the metro they were discovered for (`creators.city`) or,
  before discovery recorded one, where most of their resolved places are. A
  round-up is not placed by the home: it is as often a city guide from a
  trip that never names the city ("20 must-eat restaurants in Philly"). A
  reel we can't place, or reels in two metros, and it is not asked at all. Nor is a name the corpus has pinned
  anywhere outside that metro (the key is the name alone, so that is a
  restaurant its reels could as well be), nor a chain's (a reel the
  extractor called `fast_food` or
  `grocery_find`), since the geocoder lists a chain's branches under labels
  of their own ("Checkers" for "Checkers & Rally's"). The geocoder is asked
  for the businesses by that name nearest the metro's middle, ten deep — not
  "name, town", which keeps to the one town: "Susie Cakes, Newport Beach"
  lists one SusieCakes, "Susie Cakes" around Newport Beach three in Orange
  County. The answer is taken only when it is the only business by that
  name within 60 km, it lies within 30 km of where the reels were (of the
  pins taken further out, three in four were wrong), and its name is ours
  word for word: asked for "Aki Boulangerie" it offers "La Boulangerie", and
  for "John Baker" a dentist. A chain's second branch keeps the place
  `AMBIGUOUS`, and for counting branches a name run together counts too
  ("Hechalou Xindian" is a He Cha Lou). With its own tag, that one business must be
  at the tagged spot, or there must be none and the tag is the pin.
  `--metro-limit` (300) caps how many are asked per run, most-reviewed
  first; the first run has about four thousand.
- **Such a pin is re-checked every run.** Its key has no city, so a reel
  posted later under the same name joins it from anywhere; once one comes
  from another metro or from someone we can't place, or a place by the same
  name is resolved somewhere else, it goes back to `AMBIGUOUS`.

**Misspelling correction is a side effect, not a spellchecker.** When the
geocoder matches a garbled transcription to a real record, that record's
spelling is kept as `display_name` — which is what turns "mooscraft barbecue"
into Moo's Craft Barbecue. Note that `NAME_DIFFERS` is a needs-review bucket,
not a verdict: the token guard cannot tell "garble, right restaurant" from
"wrong business entirely", so those are flagged rather than trusted or
dropped.

Contacts are stricter, because a wrong phone number sends real calls to a
stranger: only exact-address places are looked up at all, and OSM's own name
for whatever it matched must share a distinctive word with ours. The result
is deliberately sparse — that is the guard working, not a bug.

```bash
sqlite3 -header -column reels.db "SELECT COALESCE(flag,'(resolved)') AS outcome, COUNT(*) FROM places GROUP BY flag ORDER BY 2 DESC"
```

## Scheduled ingestion

`run-ingest.sh` does a full pass unattended: pull any creator-list changes,
collect each creator's recent reels, process whatever is new, then geocode
any new restaurants and look up their contact details. It takes a
lock so overlapping runs can't happen, and it paces itself far more politely
than an interactive run (20–45s between fetches, 30–90s between creators) —
nobody is waiting on a scheduled job, so there is no reason to hurry it.

`COLLECT_LIMIT` (default 50) is how many recent reels it looks at per creator
per run. Small is right for a recurring job: new reels appear at the top of a
profile, and anything already ingested is skipped by shortcode, so a daily
pass naturally picks up only what's new. When you add a creator you have
never harvested, do the deep pass once by hand instead:

```bash
ingest collect somenewhandle --limit 200 >> urls.txt && ingest batch urls.txt
```

**Adding creators.** One command from any machine:

```bash
ingest add somenewhandle anotherhandle
```

It appends to `creators.txt`, skips handles already listed (reporting how
many of their reels you already have), then commits and pushes. The
scheduled run does `git pull` first, so the collecting machine picks them up
on its next pass — no need to log into it at all. `--no-push` updates the
file only.

To harvest a new creator right away instead of waiting for the schedule:

```bash
ingest collect somenewhandle >> urls.txt && ingest batch urls.txt
```

**Installing the schedule** (on the machine that will run it):

```bash
cp com.reelingest.daily.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.reelingest.daily.plist
```

Use `bootstrap`/`bootout`, not the older `load`/`unload`: reinstalling with
`unload` then `load` left the job registered but its 06:30 trigger never
fired again (a whole day lost, 2026-09-20). To reinstall after editing the
plist:

```bash
launchctl bootout gui/$(id -u)/com.reelingest.daily
cp com.reelingest.daily.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.reelingest.daily.plist
```

Fires daily at 06:30, logging to `scheduled.log`; the run then holds until
its drawn wake-up time (6:45-7:30) and stops for the night at 5:45-6:30pm,
so a big backlog carries over to the next morning. Edit the plist's
`StartCalendarInterval` for a different time; the paths in it assume the
mini's `/Users/choclaw/tbd-social-food`, so adjust if that differs. Trigger a
run immediately to check it works:

```bash
launchctl start com.reelingest.daily && tail -f scheduled.log
```

To stop it: `launchctl bootout gui/$(id -u)/com.reelingest.daily`.

A second job publishes every evening at 19:30, after the run has gone to
bed. `ingest run` no longer exits between days, so a publish at the end of
`run-ingest.sh` would never come; `publish.sh` (shrink, geocode, contacts,
status, publish) has its own lock and its own job. It runs directly rather
than through Terminal.app -- it reads no browser cookies. Install it the
same way:

```bash
cp com.reelingest.publish.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.reelingest.publish.plist
```

Publish now, without waiting for the evening: `./publish.sh`, or
`launchctl kickstart gui/$(id -u)/com.reelingest.publish`.

Two requirements worth knowing. It is a LaunchAgent rather than a Daemon
because `ingest collect` drives a visible browser, which needs the logged-in
GUI session — so **the machine must be logged in** (locked screen is fine,
logged out is not). And launchd's PATH does not include Homebrew, which is
why the plist sets it explicitly; without that, ffmpeg and whisper-cli are
not found.

## Starting a run from another machine

`ingest collect` drives a visible browser, so it needs the Mac's logged-in
GUI session -- an SSH shell is not one, and starting `run-ingest.sh` directly
over SSH gives a Playwright that cannot open a window. Ask launchd to run the
agent instead: it already lives in that session.

    ssh choclaw@mini.local 'launchctl kickstart gui/$(id -u)/com.reelingest.daily'

Same job as the 03:00 trigger, started now. The lock still applies, so this
is a no-op while a run is in progress rather than a second overlapping one.
`-k` (`kickstart -k`) would kill a running job and restart it -- rarely what
you want mid-collection.

Watching it from here:

    ssh choclaw@mini.local 'tail -f ~/tbd-social-food/scheduled.log'

If `mini.local` hangs, use the IPv4 address: mDNS resolving to a link-local
IPv6 address has stalled every transfer this project has tried.

## Extraction eval

`eval_extract.py` decides model, prompt and frame-resolution questions with
measurements rather than estimates. It calls `ingest.extract.extract()` --
the production function, via its keyword hooks -- on 41 stratified local
reels (`eval/cases.proposed.tsv`), across variants defined at the top of the
file (Haiku as-is; Sonnet at effort low; Haiku with a cached few-shot block;
Haiku at 600px). Output follows the hillclimb v2 layout under
`.claude/hillclimb/extract/`, so the report builder and a later
`/claude-api hillclimb` read it unchanged.

    python eval_extract.py selfcheck                 # oracle 100% / null ~0% through the grader, no API
    python eval_extract.py tokens                    # count_tokens: is a prompt over the cache floor?
    python eval_extract.py run --variant baseline --reps 2 --allow-unverified
    python eval_extract.py judge --variant v1        # pairwise vs baseline, Opus 5, A/B randomised
    python eval_extract.py regrade                   # re-score saved outputs after correcting gold, no API
    python eval_extract.py cost                      # $/case from measured usage, never guessed
    node eval/report/build-report-lite.mjs .claude/hillclimb/extract/   # -> report.html

Grading: restaurant names, content type and mention count against
`eval/gold.tsv`; quote fidelity against the sources (an oracle -- it should
sit at 1.0, and its first run caught a paraphrased `notable_quote` reaching
production); dishes, stances, verdict and honesty by a blind pairwise judge
that never sees the model under test grade itself.

**Gold is not gold until corrected.** `eval/gold.tsv` is prefilled with the
incumbent model's answers so there is something to edit rather than type;
until `verified` is set per row, `names_ok` measures agreement with today's
model, not correctness. Correct it whenever -- `regrade` re-scores every
saved output without another API call.

Two things the pilot established that are easy to get wrong again: Sonnet 5
thinks adaptively when `thinking` is omitted and bills it as output (4,102
output tokens for ~750 of JSON, and `max_tokens` hit on a round-up), so
compare it at `effort: low`; and Haiku 4.5 will not cache a prefix under
4096 tokens, so a `cache_control` marker on the 2.2k-token production prompt
is a silent no-op -- verify caching from `usage`, never from the code.

## Where the compute goes

Per reel, in rough order of cost: whisper (large-v3-turbo, the heaviest
local step), the download, the frame seeks, then one Haiku call. Two things
this pipeline no longer does:

- **Transcribe twice.** Ingest asks whisper for JSON once and stores both the
  plain transcript and the timestamped `segments`. The frames pass reads them
  instead of extracting the wav and running whisper again. Reels ingested
  before this have `segments` NULL and get transcribed once more, the first
  time `frames` reaches them -- that is the last time.
- **Probe every video nightly.** `ingest shrink` used to ffprobe all ~11k
  files to find a handful above 800px. It now probes only files newer than
  `media/.shrink-swept` (touched after each full sweep); `--all` is the old
  behaviour.

Prompt caching: the extraction system prompt (now ~6.1k tokens with the
few-shot block) is cached and bills at a tenth of input. The frames request
caches its system prompt and output schema (1,829 tokens, about a fifth of
a reel's input): the 5.5 models cache from 512 tokens, where Sonnet 5 needed
1024 and the marker did nothing. It is the only breakpoint -- everything
after it is the reel's own caption, transcript and frames, which no other
request repeats. Batched frames requests ask for the 1-hour cache, since a
batch's requests run in no fixed order over more than five minutes;
`api_calls` prices 1-hour writes at their 2x base rate.

### API spend (2026-10-05 cost pass)

Every Claude call is logged with its tokens and list-price cost to
`api_calls`; `ingest usage [--days N]` prints spend by kind and model, and
the cache-read share. Measured at the time, per unit:

| Work | Model | How | ~$ each |
|---|---|---|---|
| Extraction (per reel) | Haiku 5.5, effort low | Batch API, cached system prompt | ~0.0006 |
| Scoring (per profile) | Sonnet 5.5, effort low | Batch API | ~0.010 |
| Discovery search / parse / prefilter | Opus 5.5 | direct, refusal fallback on | ~2-4 a metro |
| Frames (per reel, when on) | Sonnet 5.5, effort medium, every second | Batch API, cached system prompt | ~0.0096 |

**Batch API.** Half price on every token, results usually inside the hour:
- Extraction: a transcribed reel is queued (`extract_queue`) instead of
  extracted on the spot; the run submits between bouts and stores what has
  ended (`ingest extract-batch`), and `publish.sh` drains the queue (up to an
  hour, `EXTRACT_DRAIN_S`) before it builds. `EXTRACT_BATCH=0` goes back to
  extracting inline. `ingest reextract` stays direct.
- Scoring (`ingest score`) submits and waits. The frames backfill
  (`ingest frames`) prepares reels in chunks of `FRAMES_BATCH_CHUNK` (150)
  and keeps up to `FRAMES_INFLIGHT` (4) chunks waiting on the API while it
  prepares the next, storing each as it returns -- one chunk at a time, the
  backfill was mostly waiting. Ctrl+C abandons the chunks in flight (paid,
  and asked again next run). `SCORE_BATCH=0` / `FRAMES_BATCH=0` call one at
  a time.
- Batches are packed under `BATCH_MAX_BYTES` (1.5 MB): this machine's uplink
  stalls on multi-megabyte uploads.

**Models.** Discovery moved Opus 5 -> Opus 5.5 (same work, 20% cheaper, effort
set explicitly). Scoring moved to Sonnet 5.5: on 30 profiles it matched Opus
5's keep/reject on 27 (Opus 5 against itself: 28; Opus 5.5: 24), at half
Opus 5.5's price. Extraction moved Haiku 4.5 -> Haiku 5.5 at effort low
(2026-10-10): $0.0011 a reel direct against $0.0100 on the eval's 41 reels,
quote fidelity unchanged at 1.00, and a blind Opus judge split 17-20 with 3
ties -- each model was rated worse on invention in 15 reels. Its lower
`names_ok` is disagreement with gold prefilled from Haiku 4.5, not error: it
reads names off menus and signs that 4.5 missed (the judge sees no frames,
so it scored one of those, Ballato's, as invented), names specific cities
where 4.5 wrote "Los Angeles", and leaves a city blank where 4.5 guessed.
Frames moved Sonnet 5 ->
Sonnet 5.5 at effort medium after a ten-reel comparison against Haiku 5.5
and Opus 5.5 (2026-10-10; the numbers and why Haiku 5.5 is out are in
`ingest/frames.py`).

**Measured and not done.** Translation fields are ~24% of extraction output,
but dropping them for English reels needs a second output schema, and
alternating schemas breaks the prompt cache -- the cache writes would cost
about what the trim saves (~$0.0004 a reel). Evidence spans (~11%) are what
back the must-order stances, so they stay.

## Publishing to the site repo

Every evening `publish.sh` ends with `site-publish.sh`, which rebuilds the
site (github.com/choter88/nomnom-demo) from that day's data, checks it, and
pushes it to GitHub's `main`:

1. Resets its own clone, `../nomnom-publish`, to GitHub's `main`, exactly.
   It never touches `../nomnom`: nothing half-done in a working copy can be
   swept into a data commit. Your checkout gets the result by `git pull`.
2. Exports tonight's data into it (`demo.json`, `places.tsv`, the roster).
3. Adds display names for new creators (`ingest export-names |
   merge_names.py`), then runs the site repo's own build steps, with the
   logo palette refreshed (`build_all.py --palette`).
4. Opens `site/demo.html#selftest` in headless Chromium, served over HTTP
   as Replit serves it (`ingest site-selftest`); nothing goes further unless
   its must-pass checks pass -- the data loaded whole (place count,
   coordinates, credits, Instagram links), the map library, a row and a pane
   drawn from real places, and held takes kept out of the public index.
   Any other failing check is a site-code edge case, not a reason to hold
   the data: the build publishes and `scheduled.log` names it on the
   `site: ... WARNING` line. Fix those in the site repo, whose own
   `scripts/selftest.py` still fails on every check before a merge.
5. Uploads the dish photos the build points at that are new
   (`site-photos.sh up`), so no published row the load writes points at a
   photo that is not in the bucket yet. Not tied to `RUN_FRAMES` (the paid
   frames pass): with it off the build still publishes the photos it has, so
   they still go up and come down. Needs `SUPABASE_URL` and
   `SUPABASE_SERVICE_KEY` in `.env` and the first upload done by hand
   (FRAMES_RUNBOOK.md, section 5); without either, or while the site checkout
   still has the old uploader (it must pass its own `--selftest`), it says so
   and moves on. Taking the key out of `.env` is also how to switch the photos
   off (FRAMES_RUNBOOK.md, "Turning it off").
6. Loads the card text into Supabase. Since 2026-09-25 the live page does
   not ship quotes, dishes and prices; it asks Postgres per place
   (`place_get`), so a pushed place that is not loaded would appear without
   them. The site repo's own loader writes the load as **one transaction**
   (`supabase/seed_from_index.py --sql`, applied with `psql`): all of it or
   none, and verdicts creators published from the dashboard are carried
   across it. Needs `SUPABASE_DB_URL` in `.env` (Supabase dashboard ->
   Connect -> Session pooler URI) and `brew install libpq`. **No load, no
   push.**
7. Takes down the photos nothing publishes any more (`site-photos.sh prune`),
   now that no published row points at them. Also whatever `RUN_FRAMES` says:
   a creator who asked to come down must come down.
8. Commits and pushes. Any failure leaves GitHub as it was and says why in
   `scheduled.log`; the build's output is in `../nomnom-publish.build.log`,
   the load's in `../nomnom-publish.seed.log`, the photo uploader's in
   `../nomnom-publish.photos.log` (the `prune` call overwrites `up`'s).

**What is left for you: in Replit, open the Git pane, Pull, then Publish.**
It works from any browser, including a phone. Pull first: publishing
without it republishes whatever the workspace already had. Then confirm
it's live (`https://cuddlefish.app/app.js` should return 200).

One-time setup on a new machine: `git clone
https://github.com/choter88/nomnom-demo.git ../nomnom-publish`. No clone,
no site step, and no error. `NOMNOM_DIR` overrides the location.

A creator who qualifies for the site but has no logo yet is held back and
named in the log ("held back until they have a logo: ...") rather than
failing everyone's build. Add `src/logos/<handle>.jpg` in the site repo and
they appear the next night.

The site's ROSTER comes from `ingest export-roster`, not a straight copy of
`creators.txt`. The two lists answer different questions: this one says
"harvest this creator", the site's says "this creator has enough on the map
to show". Copying one as the other published eight creators with zero places
and no logo, which the site's own self-test rejected. Handles under the
threshold are written commented out, so the file still records them and they
qualify on their own once enough of their reels are mapped.

Keeping the site's list hand-maintained is not the alternative -- that is
what let it sit at the original 14 while this one grew past 100, silently
dropping every creator added since.

Exports go to a temporary directory and move into place only when both
succeed and are non-empty. A half-written `demo.json` is worse than a stale
one: `export_db.py` reads it without complaint and quietly publishes a
smaller dataset.

Deliberately not automated: Replit's Publish (a person should look before a
public page changes). Loading Supabase (step 6) and uploading the dish photos
(steps 5 and 7) are automated, which does put two Supabase secrets on this
machine, in `.env`, never committed:

- `SUPABASE_DB_URL`, the load's database login (`postgresql://...`);
- `SUPABASE_SERVICE_KEY`, the Storage `service_role` key. It bypasses
  row-level security and can delete the whole `dish` bucket, not just upload.

Every `ingest` command loads `.env`, so both sit in the environment of every
ingest process and of the yt-dlp, ffmpeg, whisper and browser children it
starts. If you would rather no ingest process sees the service key,
`site-photos.sh` reads `SUPABASE_URL` and `SUPABASE_SERVICE_KEY` from the file
named by `ENV_FILE` (default `.env`): put those two lines in a separate file
(`chmod 600`), set `ENV_FILE` to its full path in the publish job's environment
(`com.reelingest.publish.plist`), and take the key out of `.env`.

## Moving to another machine

The code travels through git; the data does not (`media/`, `reels.db`, and
`models/` are all gitignored, for good reasons — size and privacy).

Fetching must run from a residential connection with a logged-in Instagram
session. Datacenter IPs get challenged almost immediately, so this pipeline
belongs on a machine at home, not in the cloud. Serving the data later is a
different story.

On the new machine:

```bash
git clone https://github.com/choter88/tbd-social-food.git
cd tbd-social-food
```

Then work through [Setup](#setup) above (brew installs, whisper model, venv,
`.env`). `.env` is gitignored, so retype the API key by hand — do not pipe it
between machines where it lands in shell history.

If `python -m venv` dies with a non-zero `ensurepip` status, check
`python -c "import platform; print(platform.mac_ver())"`. On some macOS
installs it returns empty strings, which crashes the `truststore` module
vendored into recent pip (`int('')`), taking down every pip command that
opens a network session — `ensurepip` and `get-pip.py` included. It is not a
Python-version problem; 3.13 and 3.14 both hit it. Use uv, which is Rust and
touches neither `ensurepip` nor truststore:

```bash
brew install uv
rm -rf .venv && uv venv --python 3.14 && source .venv/bin/activate
uv pip install -e . && playwright install chromium
```

The pipeline itself is unaffected either way: nothing in `ingest` calls
`platform.mac_ver()`, and the Anthropic SDK uses certifi, not truststore.

Then copy the data over from the old machine (adjust the hostname):

```bash
rsync -avh --progress ~/Documents/projects/tbd-social-food/media/ mini.local:~/tbd-social-food/media/
rsync -avh --progress ~/Documents/projects/tbd-social-food/reels.db mini.local:~/tbd-social-food/
```

`media/` is tens of GB and grows ~29 MB per reel — check free space first.
Strictly it is optional, but without the videos `reextract` cannot re-sample
frames and any future re-transcription would need re-downloading, so bring
it if there is room. Skip `.pw-profile/`; log in fresh instead.

Finally, two things that are per-machine and do not transfer:

- **Log in to Instagram in Safari** (or whatever `COOKIES_BROWSER` names).
  Cookies live in that browser's store, not in this repo.
- **Grant Full Disk Access to Terminal** in System Settings → Privacy &
  Security, so `collect` can read Safari's cookie store (it uses yt-dlp's
  cookie reader). Only needed while `.pw-profile/` has no session of its
  own. Permissions apply only to newly launched processes, so restart
  Terminal afterwards.

Verify with a single reel before starting a long batch:

```bash
ingest url "https://www.instagram.com/reel/SOMECODE/"
```

## Development

```bash
python test_extract.py       # quick logic checks, no network or keys needed

python eval_stance.py sample # re-extract the fixed eval sample, write eval/
# ...hand-label eval/sample_labels.tsv...
python eval_stance.py score  # kappa vs your labels, confusion matrix,
                             # quote fidelity, invention rate, distribution
```

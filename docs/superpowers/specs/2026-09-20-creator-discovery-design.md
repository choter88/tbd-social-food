# Creator discovery: 30 trusted food reviewers per metro

Date: 2026-09-20
Status: approved design, not yet planned or built

## Goal

For each of 13 metros, produce a hand-approved list of ~30 Instagram food
reviewers who are local, are real people (not brands or collectives), and
are open about paid or hosted posts. For each: handle, avatar image saved
as `media/avatars/{handle}.jpg`, and the evidence that got them picked.

Metros: Portland, Seattle, Austin, Miami, New Orleans, New York City,
Boston, Chicago, Phoenix, Minneapolis, Nashville, Philadelphia,
Washington DC.

Not an agent. Discovery is one bounded search call per city per angle;
everything after that is a deterministic pipeline with a human gate at
the end. No new dependencies: anthropic, playwright, stdlib.

## What "trusted" means here

Four signals, in priority order. Each maps to something the pipeline
computes.

1. **Locals vouch for them.** Named as honest or reliable in Reddit
   threads or local press, not only in SEO listicles. Listicles favor
   big promo accounts; Reddit is where locals name the shills.
2. **They disclose.** When a post is hosted or paid it carries
   Instagram's native "Paid partnership" label or an ad / gifted /
   hosted / invited tag. Measured as disclosure rate among posts that
   look hosted.
3. **They are a local person.** Not a restaurant, brand, agency, or
   repost collective, and most posts are in the target metro.
4. **Size is a tiebreaker only.** A follower floor keeps out dead
   accounts. Above that, a small honest reviewer outranks a big promo
   one.

Deliberately excluded: whether the creator publishes negative takes.
Thirty recent posts is too small a sample to judge that. Stance rows
accumulate as these creators are ingested for the product; revisit once
each has enough posts to say something.

## Stages

### 1. Discover (no Instagram traffic)

Per city, three angles, each a different kind of source:

- **press**: local press and listicles. A bounded web-search call (Claude
  API server-side search, ~12 searches) returns page URLs only.
- **trust**: pages arguing about which accounts are honest or sponsored.
  Same mechanism.
- **reddit**: Reddit threads. Reddit blocks Anthropic's crawler, so its
  threads never appear in the search tool's results; the browser runs
  Reddit's own search instead (four sitewide queries plus one in the
  metro's subreddit).

The model never reads the pages. A visible Chromium (its own profile, no
Instagram cookies) loads up to 20 pages per angle and takes the text plus
every instagram.com/<handle> link on the page. Listicles usually carry
the handle only inside an embed link, so the links are the reliable
source; the text is for quotes. One structured-output call then turns
the notes into findings: handle, source URL, verbatim quote, polarity
(recommended / called out). Union into a `candidates` table. Expect
60-120 handles per city.

Amended 2026-09-20 after the first live run: the original design had the
model search and read pages itself. It burned its budget verifying and
returned one handle for Austin's press angle, because it would not
guess at handles the fetched text did not show.

### 2. Prefilter (no Instagram traffic)

One short classification call per candidate on the search snippet and
any bio text the search surfaced: person or not, food reviewer or not,
city match or not. Drops restaurants, brands, agencies, aggregators,
travel accounts. Target ~60 per city.

### 3. Profile fetch (Instagram, paced)

Reuses the logged-in Playwright + cookie setup from `ingest collect`.
Per profile:

- bio, follower count, external link
- avatar, downloaded in the same session to `media/avatars/{handle}.jpg`
  (Instagram avatar URLs are signed and expire; never store the URL as
  the source of truth)
- last 30 posts: caption, date, paid-partnership label, collab co-author

Pacing: one profile load every 20-40 s, inside the person-hours window
`run-ingest.sh` already enforces, resumable by handle, and it stops on
the first challenge page. Never automate past a challenge. About 780
loads total, roughly two sittings on the residential machine.

Build-time check: whether captions beyond the first 12 are present in
the XHR responses collect.py already sees. If not, fall back to 12; the
disclosure signal gets noisier but still works.

### 4. Score

One Claude call per creator over the 30 captions plus bio. Per caption:
hosted-or-paid (yes / no), disclosed (yes / no), city mentioned (yes /
no). Derived per creator: disclosure rate among hosted posts, local
rate.

Hard filters: person, local, follower floor, no pattern of undisclosed
hosting (hosted posts with zero disclosures).

Rank: Reddit / local-press endorsements, then disclosure rate, then
followers.

### 5. Review sheet (human gate)

One static HTML page per city, same shape as the existing eval report:
avatar, handle link, bio, follower count, endorsements with quotes,
disclosure rate, three sample captions, and a keep / drop toggle that
exports a city section to `creators.txt`.

Peter picks the 30. The sheet shows the score cliff, so a thin city
(Minneapolis, New Orleans, Phoenix are the likely ones) shows 18 that
clear the bar rather than 12 padded ones. Padding is a per-city human
call, not the pipeline's.

### 6. Ingest

Kept creators go through the normal collect / fetch / transcribe /
extract path. This is the start of the product corpus for these cities,
not extra work. Stance data accumulates here for a later, better-sampled
honesty review.

## Data

- new `candidates` table: handle, city, sources (JSON of URL + quote +
  polarity), endorsement count, status
- `creators` table (v9, already exists) gains: city, bio, followers,
  avatar_path, disclosure_rate, local_rate, score, status
- avatars: `media/avatars/{handle}.jpg`, one file per handle

## Cost and load

| Item | Amount |
|---|---|
| Search calls | 39 bounded calls, a few dollars |
| Prefilter + scoring calls | ~1,500 short calls, low tens of dollars |
| Instagram profile loads | ~780, two sittings, residential machine only |

## Risks

- **Instagram checkpoint.** Pacing, person hours, stop on challenge.
  Same rules as collect.
- **Captions beyond 12 unavailable.** Fallback to 12; see stage 3.
- **Listicle bias toward promo accounts.** Countered by the Reddit
  angle and the undisclosed-hosting filter.
- **Thin cities.** Sheet shows the cliff; padding is Peter's call.
- **Search nondeterminism.** Three angles unioned per city; a rerun
  adds candidates, never removes them.
- **Reddit lazy-loads comments.** Each thread is scrolled four times;
  deeper comments behind "load more" buttons are not read.

## Out of scope

- criticism / negative-take rate (see above)
- Instagram hashtag or location-page search (most rate-limited surface)
- suggested-accounts graph walk; add only if a city comes up short
  after stage 4
- TikTok or YouTube

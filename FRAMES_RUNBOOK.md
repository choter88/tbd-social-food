# Running the frames pass on the mini

> **Status (2026-10-11): the backfill is done** -- 17,193 reels on the map
> framed for $164.55, and the 11,600 reels off it recategorized for $4.20.
> The repo's `com.reelingest.publish.plist` sets `RUN_FRAMES=1` so the
> evening publish frames whatever reaches the map each day; install it
> (section 4). Nothing here deletes a video on its own -- `prune --videos`
> is run by hand (section 6).

For every reel on the map: one frame per dish, plus a hero and a venue
frame, picked by Claude (Sonnet 5.5, effort medium, through the Batch API
with the shared prompt cached) and cut from the video at full size into
`media/frames/<shortcode>/<dish-slug>.jpg`. Reels ingested before
timestamps were stored are transcribed once more on the way.

"On the map" is the site's own last build, `../nomnom-publish/src/places.json`
(`--published`). Our geocoded-place test is the fallback and is a poor
stand-in: on 2026-10-10 it missed 7,802 published reels (the site places
some restaurants by ZIP or city centroid) and included 1,232 it does not
publish.

Run this on the machine that holds the full corpus
(`/Users/choclaw/tbd-social-food`), not on a laptop with a partial copy.

## 1. Pre-flight

```bash
cd /Users/choclaw/tbd-social-food && source .venv/bin/activate
which ffmpeg whisper-cli                     # both must resolve
ls models/ggml-large-v3-turbo.bin            # whisper weights
grep -q 'ANTHROPIC_API_KEY=.' .env && echo 'api key present'
python test_frames.py && python test_batch.py
df -h .                                      # see the disk note below
```

**Disk.** The frames pass stores ~46 KB a frame, ~250 KB a reel: about
**4.3 GB for the 17k reels on the map**. The site sync (`site-publish.sh`)
hard-links them, so the second tree costs nothing. On 2026-10-10 the disk
had 12 GB free and ingestion adds ~3.5 GB a day, so check first. One free
win before starting: `ingest shrink --all` re-encodes the 434 videos (11 GB)
a parsing bug left at 1080p, which frees about 8 GB.

## 2. Count the work before paying for it

```bash
python - <<'PY'
from ingest import cli, db, frames
conn = db.connect()
todo = cli.frames_todo(conn, None, None, False, published="../nomnom-publish/src/places.json")
calls = [r for r in todo if r['content_type'] in frames.PUBLISHED_TYPES and db.latest_items(conn, r['id'])]
print(f"{len(todo)} reels need work; {len(calls)} of them need a model call")
print(f"about ${len(calls) * 0.0096:.0f} on Sonnet 5.5 through the Batch API")
PY
```

$0.0096 a reel (~$165 for the map) is the 2026-10-10 measurement scaled
to the corpus average (48 s, 4.5 dishes), with the model shown every second
of the reel -- twice the input of the old every-2-3-seconds sampling, and
measurably better picks (`MAX_MODEL_FRAMES` in `ingest/frames.py`). Opus
5.5 at effort low would be about twice that; Haiku 5.5 a twentieth, and
unusable -- see the comparison in `ingest/frames.py`.

## 3. Run it

Safe beside `ingest run`: it fetches nothing, and SQLite in WAL mode lets
the two share reels.db. It does compete for CPU while it transcribes.

```bash
.venv/bin/ingest frames --published ../nomnom-publish/src/places.json --limit 20   # try a handful
caffeinate -i env PYTHONUNBUFFERED=1 .venv/bin/ingest frames \
    --published ../nomnom-publish/src/places.json >> frames.log 2>&1 &
tail -f frames.log
.venv/bin/ingest usage --days 1                # spend so far, and the cache-read share
```

Reels are prepared three at a time (`FRAMES_PREP_WORKERS`: whisper for
the ~5,400 reels with no timestamps yet, then the frames), sent 150 to a
chunk (`FRAMES_BATCH_CHUNK`), and up to four chunks wait on the Batch API at
once (`FRAMES_INFLIGHT`) while the next is prepared; each is stored as it
returns. Batches are polled with one listing call, not one call each.

Safe to interrupt and rerun. A reel counts as done only once its rows and
files exist, so a rerun resumes. Chunks in flight at a Ctrl+C are lost --
paid for, and asked again by the next run.

Other models, for a subset or a rerun: `--model claude-opus-5-5 --effort low`.

## 4. Nightly

Set `RUN_FRAMES=1` in the publish job's environment once the backfill has
finished. The repo's copy of the plist already has it; install it with

```bash
cp com.reelingest.publish.plist ~/Library/LaunchAgents/
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.reelingest.publish.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.reelingest.publish.plist
```

(not while the publish is running: `ls /tmp/reel-publish.lock`). `publish.sh` then frames whatever the site's last build added
-- a reel published tonight gets its frames tomorrow -- and `site-publish.sh`
links `media/frames/` into the site checkout. Do not turn it on before the
backfill: the publish would wait on every batch of 17k reels before it built
the site.

## 5. Publish

The ingest side writes the frame path and confidence onto each dish in
`demo.json` (`frame`, `frame_conf`). The site repo's build keeps the picks that
clear `FRAME_MIN` (`src/export_db.py`, 0.5) as each dish's `img`, never on a held
place, and the page shows them on the What to order rows.

The photos reach the public `dish` bucket through the site repo's
`supabase/upload_frames.py`, run from the publish checkout
(`/Users/choclaw/nomnom-publish`). It uploads exactly the photos the build
publishes (read from `src/pipeline/work/places-geocoded.json`, where a held place
has none) and, with `--prune`, takes down the rest. Two things to know about it:

- **The manifest**, `supabase/.frames-uploaded.json` (photo key -> the file's
  mtime when it went up), is the only record of what is in the bucket. A photo is
  entered in it at mtime 0 *before* it is sent and at the file's mtime once the
  server confirms it, so a run that is killed mid-upload leaves nothing in the
  bucket that `--prune` cannot take down, and the next run sends the unconfirmed
  ones again. An unreadable manifest stops every run, and `--prune` refuses to run
  without one (the first upload runs without it). `--reconcile` needs no manifest:
  it lists the bucket, deletes every object the build does not publish and
  rewrites the manifest to list every published object left. Use it when the
  manifest is lost, or to clear what an older uploader put up from `src/frames/`
  (held takes included); `--reconcile --dry-run` only counts. Neither `--prune`
  nor `--reconcile` deletes more than a fifth of the bucket in one run without
  `--force-prune`.
- **One run at a time.** A lock beside the manifest makes a second run exit 1
  ("another upload_frames run is in progress") and do nothing, so the nightly
  cannot overlap a slow hand upload and drop its photos from the manifest.

### First upload, by hand

About 64,000 photos, 2.2 GB, an hour or less. It needs the service key, so run it
on the mini, never a laptop. Every command is typed in a Terminal on the mini,
steps 2 to 9 in one shell (they share `$SB`, `$SK` and `$DB`). Before you start:

- the open decisions are made: the storage plan (2.2 GB is over the 1 GB the free
  plan is believed to include: check Supabase's Billing / Usage) and `FRAME_MIN`;
- the site's photo work is merged on the site repo's `main` (the build attaching
  `img`, the manifest-aware `upload_frames.py`) and one nightly publish has run
  since, which puts it in the publish checkout;
- `SUPABASE_URL` and `SUPABASE_SERVICE_KEY` (the `service_role` key: Project
  Settings, API) are in `/Users/choclaw/tbd-social-food/.env`, typed there by
  hand: no script or agent should ever type or print the key.

**What it costs.** Two meters run, storage and egress. Storage is about 2.2 GB for
the ~64-65k photos (~35 KB each), which is over the 1 GB the free plan is believed
to include (the first decision above). Egress grows with the page's traffic, not
with the bucket: every thumbnail on the page is 44x78 pixels but downloads the
whole ~35 KB JPEG, so each place a visitor opens pulls 35 KB per dish. Look at
Billing / Usage for both before the first upload and again after the page has
been using the photos for a week.

1. **Pick the moment.** Run it when nothing is publishing and it can finish well
   before 19:30; the nightly resets and cleans the publish checkout this reads.

   ```bash
   ls /tmp/reel-publish.lock        # must find nothing: if it finds the lock, wait
   ```

2. **Load the three settings into this shell** (nothing is printed), then go to
   the publish checkout:

   ```bash
   cd /Users/choclaw/tbd-social-food
   SB=$(.venv/bin/python -c "from dotenv import dotenv_values as d; print(d('.env').get('SUPABASE_URL') or '')")
   SK=$(.venv/bin/python -c "from dotenv import dotenv_values as d; print(d('.env').get('SUPABASE_SERVICE_KEY') or '')")
   DB=$(.venv/bin/python -c "from dotenv import dotenv_values as d; print(d('.env').get('SUPABASE_DB_URL') or '')")
   [ -n "$SB" ] && [ -n "$SK" ] && [ -n "$DB" ] && echo 'all three set'
   cd /Users/choclaw/nomnom-publish
   ```

3. **Check that the checkout has the new uploader**, in
   `/Users/choclaw/nomnom-publish`:

   ```bash
   env -u SUPABASE_SERVICE_KEY -u SUPABASE_URL python3 supabase/upload_frames.py --selftest
   ```

   It must exit 0 and print `upload_frames self-check OK`. Anything else means
   the checkout still has the old stamp-based uploader, which ignores `--prune`
   and sends every `src/frames/*.jpg`, held takes included, to a public bucket:
   stop, and wait for a nightly after the site's photo work has merged. (This is
   the same check `site-photos.sh` makes before it runs the uploader.)

4. **Check that the build and the database both have photos**, in the same
   directory:

   ```bash
   python3 - <<'PY'
   import json
   ps = json.load(open('src/pipeline/work/places-geocoded.json'))
   print(len({d['img'] for p in ps if not p.get('held') for c in p['clips'] for d in c['ds'] if d.get('img')}), 'distinct published photos')
   PY
   /opt/homebrew/opt/libpq/bin/psql "$DB" -Atc "select count(*) filter (where img is not null), count(*) from dishes"
   ```

   Expected: a count in the tens of thousands, then `<n>|<total>` with `n`
   greater than 0. Zero in either means the photo work has not reached a nightly
   build yet: stop.

5. **Probe the bucket**, in the same directory:

   ```bash
   SUPABASE_URL="$SB" SUPABASE_SERVICE_KEY="$SK" python3 supabase/upload_frames.py --probe
   ```

   Expected: `probe OK: uploaded, served publicly, deleted (now HTTP 400)`; a 404
   in place of the 400 is just as good. If the upload itself fails with a 404,
   the `dish` bucket is missing: apply the schema, then probe again. (This also
   runs the nightly's load once; it is idempotent.)

   ```bash
   PATH="/opt/homebrew/opt/libpq/bin:$PATH" SUPABASE_DB_URL="$DB" python3 supabase/refresh_db.py --schema
   ```

6. **Look for strays in the bucket**, same directory. This lists the bucket and
   shows what is in it that is not a published photo; it deletes nothing, takes no
   lock and writes no manifest:

   ```bash
   SUPABASE_URL="$SB" SUPABASE_SERVICE_KEY="$SK" python3 supabase/upload_frames.py --reconcile --dry-run
   ```

   Why: the site's old stamp-based uploader (the one on the site repo's `main`
   until the photo work merged) sent every `src/frames/*.jpg`, held takes and
   below-threshold picks included, and nobody has checked whether it was ever run
   against the production bucket. If it was, those objects are not in the new
   manifest, `--prune` never sees them, and they stay public for good.

   Expected on an empty bucket, 0 strays: `0 objects in the bucket: 0 published (0
   of them not in the manifest), 0 not published`, then `dry run: nothing deleted,
   manifest not rewritten`. The number to read is the last one in the first line,
   `<s> not published`.

   If `s` is more than 0, run it for real before the first upload:

   ```bash
   SUPABASE_URL="$SB" SUPABASE_SERVICE_KEY="$SK" python3 supabase/upload_frames.py --reconcile
   ```

   It deletes the strays and **creates the manifest**, which opens the nightly's
   gate (see "Each night"), and it records every photo it keeps at mtime 0. The next
   normal run therefore re-sends all of them: expected, about 2.2 GB. So run step 8
   by hand right after, in the same sitting, and not through the nightly. (If either
   run says `not deleting <s> of <b> objects in one run`, that is the guard against
   a broken build: add `--force-prune` only if that many strays is what you expect.)

7. **Dry run**, same directory. It reads the manifest if there is one, takes no
   lock and sends nothing:

   ```bash
   SUPABASE_URL="$SB" SUPABASE_SERVICE_KEY="$SK" python3 supabase/upload_frames.py --dry-run
   ```

   Expected: `<n> published photos: <n> to upload (<n x 0.035> MB), 0 no longer
   published (kept: no --prune), <m> with no file in src/frames`, then
   `dry run: nothing sent`. `n` should match step 4's count and `m` be small (a
   photo with no file here is not sent, and hides its own thumbnail on the page).
   A large `m` means `src/frames` has not been synced: stop and look.

8. **Upload**, same directory. No `--prune`: this is the first upload.

   ```bash
   caffeinate -i env SUPABASE_URL="$SB" SUPABASE_SERVICE_KEY="$SK" python3 supabase/upload_frames.py
   ```

   Expected: a progress line every 1,000 photos, then `uploaded <n>, deleted 0;
   public prefix https://<id>.supabase.co/storage/v1/object/public/dish/`.
   The manifest appears as soon as it starts (after step 6's `--reconcile` it is
   already there): it lists every photo it is about to send, at mtime 0, before
   the first one goes. **If it is interrupted, rerun the
   same command by hand the same day.** It resumes: it sends what the manifest does
   not show as confirmed and saves the manifest every 1,000 photos. The rest of
   the story is under "Each night" below: left alone, the nightly would finish it.

9. **Spot check one photo**, same directory:

   ```bash
   KEY=$(python3 -c "import json; print(next(iter(json.load(open('supabase/.frames-uploaded.json')))))")
   curl -sI "$SB/storage/v1/object/public/dish/$KEY" | head -1
   ```

   Expected: `HTTP/2 200`. The site's page change that draws the photos should
   merge only after this (a photo missing from the bucket hides its own
   thumbnail, so merging earlier only wastes requests). The next nightly's
   `scheduled.log` should then show `site: photos (up): uploaded <n>, deleted 0`
   and `site: photos (prune): ...`; each night's output is in
   `../nomnom-publish.photos.log` (the second call overwrites the first's).

### Each night

`site-publish.sh` runs `site-photos.sh up` before the Supabase load (new photos
first, so no published row points at a photo that is not there yet) and
`site-photos.sh prune` after it (takedowns come down once no published row
points at them). Neither depends on `RUN_FRAMES=1`: that switch is the paid
frames pass, and with it off the build still publishes the photos it has, so
they still go up and a creator who asked to come down still comes down. (Only
the sync of `media/frames/` into the site checkout waits for the switch.)

Each call skips, and says so in `scheduled.log`, without the key in `.env`,
without the manifest, or when the site checkout's `upload_frames.py` does not
pass its `--selftest` (one that has not finished after `PHOTOS_SELFTEST_TIMEOUT`
seconds, default 60, counts as not passing). Neither call can fail the publish,
and neither can hold it up: each is stopped after `PHOTOS_TIMEOUT` seconds
(default 900; the load's `LOAD_TIMEOUT` defaults to 300) and the next night's run
picks up what is left.
A photo that is missing hides its own thumbnail.

Until the manifest exists the nightly skips the upload, but the manifest exists
as soon as the first upload starts, or step 6's `--reconcile` has run. An
interrupted hand run therefore opens the gate: the next nightly continues the
bulk upload, in `up` and again in `prune`
(each uploads what is missing), which can add up to 2 x `PHOTOS_TIMEOUT` to that
night's publish. So run the first upload when `ls /tmp/reel-publish.lock` finds
nothing and it can finish well before 19:30, and if it is interrupted, rerun it
by hand the same day.

### Turning it off

Remove `SUPABASE_SERVICE_KEY` from `.env` (or from the file `ENV_FILE` names) to
stop the uploads and the prunes: every nightly call then logs `skipped` in
`scheduled.log` and sends nothing. That does not stop the page drawing the photos.
They stop being drawn only when the site page stops using them, which means reverting
the page change (the site repo's `dish-photos-page` PR): there is no switch for
it, because the photo address comes from the same backend settings (`SUPABASE_URL`
and the anon key in the site build) that serve the search and the places, so blanking
them would turn all of that off. And the objects already in the
bucket stay, public, until they are pruned (a later `--prune`) or deleted by hand
in the Supabase dashboard (Storage, the `dish` bucket). While the key is
out nothing is taken down either: a creator who asks to come down stays in the
bucket until the key is back.

## 6. The archive, and deleting the videos

Once a reel has its transcript and -- if it is on the map -- its frames, the
video can go, replaced by its archive: every second of the reel as one
frame (HEVC at the video's own 800px) plus its audio (AAC 32 kbps mono), in
`media/archive/<shortcode>.mp4`. Every stage that reads a video reads the
archive once the video is gone -- the frames pass, transcription,
`reextract` -- so another model, prompt or whisper can always run again.

Measured 2026-10-10 on 30 published reels: the archive is ~29% of the
video (24% picture, 5% audio), at the same fidelity as the per-second JPEGs
it replaced (SSIM 0.964 against the original frame, vs 0.963), which took
48%. Two frames a second would be 60% -- most of what deleting the video was
meant to free.

```bash
.venv/bin/ingest prune --videos --archive --published ../nomnom-publish/src/places.json --dry-run
.venv/bin/ingest prune --videos --archive --published ../nomnom-publish/src/places.json   # IRREVERSIBLE
```

`--archive` builds each ready reel's archive and then deletes its video,
one reel at a time, so space frees as it goes -- there is no need for room
for every archive up front. A video is deleted only when:

- its archive reads back whole (one frame per whole second, audio present
  when the video had it) -- checked again right before the delete;
- if it is on the map (`--published`): it has a transcript with timestamps
  (or no speech), every current dish has a frame row and the post a
  hero/venue row -- its frames were cut from the original. A reel off the
  map needs nothing more: if it ever gets there, its timestamps and frames
  come from the archive;
- its extraction is finished and it is not in `extract_queue`;
- it was fetched more than 24 hours ago (`PRUNE_MIN_AGE_H`), so a worker in
  `ingest run` is never reading it.

Back up before a large prune: Instagram will not reliably serve these
reels again. `backup.sh` copies a dated snapshot of `reels.db`,
`media/frames/`, `media/archive/` and the videos themselves to Backblaze B2
(the `reelbackup:` rclone remote, set up once with `./b2-setup.sh`). It
copies and never deletes, so with the videos uploaded first the prune
removes only the local copy -- ~110 GB costs about $0.65 a month there.

```bash
caffeinate -i ./backup.sh >> backup.log 2>&1 &     # first time: ~6 h by day, 4 MiB/s cap
tail -f backup.log                                 # wait for "backup done"
```

`publish.sh` runs it every evening after the site is out, so the archives
the prune builds go up that night.

## 7. Recategorizing the reels that are not on the map

```bash
.venv/bin/ingest reextract --off-map ../nomnom-publish/src/places.json --batch
```

Re-extracts every reel the site does not show with the current extraction
model (Haiku 5.5), through the Batch API -- ~$10 for ~11.6k reels. A sample
of 150 (2026-10-10) suggests ~1,000-1,300 of them come back with a
restaurant and a city to geocode: 30% of the reels that named a restaurant
without a city found one, but only 5% of `other` turned out to be reviews.
The nightly geocode and site build then put whatever resolves on the map,
and the nightly frames pass frames it. The old extraction stays in the
table; the newest is the current one.

## Tuning after the fact

`FRAME_MIN` in the site repo decides which stored frames are *published*.
Every pick and its confidence stays in `reels.db` regardless, so raising or
lowering it is a rebuild, never a re-run of this pass.

The model is not a one-way door either: `--force --model claude-opus-5-5
--effort low --limit 50` reruns a subset, from the video or, once it is
gone, from the archive.

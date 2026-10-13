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
place, and the page shows them on the What to order rows. The plan:
`docs/superpowers/plans/2026-10-13-dish-photos-web.md` in the site repo.

The schema is already applied (`dishes.img`, the public `dish` bucket,
`place_json` returning `img`). The photos reach the bucket through the site
repo's `supabase/upload_frames.py`, which uploads exactly the photos the build
publishes and, with `--prune`, takes down the rest.

**First upload, by hand** (about 64,000 photos, 2.2 GB; it needs the service key,
so run it on the mini, never a laptop): add `SUPABASE_URL` and
`SUPABASE_SERVICE_KEY` to `.env`, then follow Task 4 of that plan. It creates the
manifest `supabase/.frames-uploaded.json` in the publish checkout; until the
manifest exists the nightly skips the upload, so a publish never waits on it.

**Nightly**: `site-publish.sh` runs `site-photos.sh up` before the Supabase
load (new photos first, so no published row points at a photo that is not there
yet) and `site-photos.sh prune` after it (takedowns come down once no published
row points at them). Neither depends on `RUN_FRAMES=1`: that switch is the paid
frames pass, and with it off the build still publishes the photos it has, so
they still go up and a creator who asked to come down still comes down. (Only
the sync of `media/frames/` into the site checkout waits for the switch.)
Neither can fail the publish, and neither can hold it up: each is stopped after
`PHOTOS_TIMEOUT` seconds (900, like the load's `LOAD_TIMEOUT`) and the next
night's run picks up what is left. A photo that is missing hides its own
thumbnail.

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

# Running the frames pass on the mini

> **Status: off.** The nightly job does not run this. The code is complete
> and tested; `run-ingest.sh` skips it unless `RUN_FRAMES=1` is set, because
> it costs a model call per reel. Everything below is how to turn it on when
> you want it. Nothing here happens on its own.

The last read of every stored video: a 1 fps archive strip, a transcript with
timestamps, and one frame per dish. After it, the videos can be deleted.

Run this on the machine that holds the full corpus
(`/Users/choclaw/tbd-social-food`), not on a laptop with a partial copy.

## 1. Get the code

```bash
cd /Users/choclaw/tbd-social-food
git fetch origin
git checkout dish-frames        # or: git merge origin/dish-frames
```

No new dependencies. The database migrates itself (v11 -> v12) on the next
`ingest` command; it is additive and keeps every existing row.

## 2. Pre-flight

```bash
which ffmpeg whisper-cli                     # both must resolve
ls models/ggml-large-v3-turbo.bin            # whisper weights
grep -q 'ANTHROPIC_API_KEY=.' .env && echo 'api key present'
source .venv/bin/activate && python test_frames.py
df -h .                                      # see the disk note below
```

**Disk.** Strips run about 2.4 MB per 90-second reel, roughly 27 KB a frame.
Budget **1.5 GB per thousand reels**, so about 8 GB for a 5,000-reel corpus.
That is a quarter of what the videos take, and unlike the videos it is what
every later feature reads. Check there is room before starting.

## 3. Count the work before paying for it

```bash
source .venv/bin/activate
python - <<'PY'
from ingest import cli, db, frames
conn = db.connect()
todo = cli.frames_todo(conn, None, None, False)
calls = [r for r in todo if r['content_type'] in frames.PUBLISHED_TYPES
         and db.latest_items(conn, r['id'])]
print(f"{len(todo)} reels need work; {len(calls)} of them need a model call")
print(f"about ${len(calls) * 0.015:.0f} on Sonnet 5, roughly {len(calls) * 13 / 3600:.0f} hours")
PY
```

## 4. Run it

Do **not** start this while the nightly job is running: `run-ingest.sh` holds
`/tmp/reel-ingest.lock`, and `ingest frames` on its own does not take that
lock, so the two would fetch and transcribe over each other.

```bash
ls -d /tmp/reel-ingest.lock 2>/dev/null && echo "nightly run in progress — wait" || echo "clear"

caffeinate -i env PYTHONUNBUFFERED=1 .venv/bin/ingest frames >> frames.log 2>&1 &
tail -f frames.log
```

To hand it to the nightly job instead, once you are happy with a sample:

```bash
RUN_FRAMES=1 ./run-ingest.sh      # one run
```

Set `RUN_FRAMES=1` in the launchd plist's `EnvironmentVariables` to make it
part of every nightly run. Leaving it unset keeps it off.

Safe to interrupt and rerun. A post counts as done only once its rows and
files all exist, so a killed run resumes rather than redoes, and a post that
is re-extracted later comes back on its own.

To try a handful first:

```bash
.venv/bin/ingest frames --limit 5
```

## 5. Publish

`run-ingest.sh` now does the frames pass and syncs `media/frames/` into the
site checkout, so the next nightly run publishes them by itself. To push them
sooner, by hand:

```bash
.venv/bin/ingest export-json  > ../nomnom/src/demo.json
.venv/bin/ingest export-places > ../nomnom/src/places.tsv
.venv/bin/ingest export-roster > ../nomnom/src/creators.txt
rsync -a --delete media/frames/ ../nomnom/src/frames/
cd ../nomnom && python3 src/export_db.py
```

Then, wherever the Supabase service key lives (NOT on a laptop):

```bash
psql "$SUPABASE_DB_URL" -f supabase/schema.sql     # adds dishes.img + the `dish` bucket
psql "$SUPABASE_DB_URL" -f supabase/serve.sql      # place_json returns img
SUPABASE_URL=... SUPABASE_SERVICE_KEY=... python3 supabase/upload_frames.py
SUPABASE_URL=... SUPABASE_SERVICE_KEY=... python3 supabase/seed_from_index.py
python3 src/build_all.py
```

`upload_frames.py` is incremental against `src/frames/.uploaded` and safe to
rerun; a failure leaves the stamp alone so the next run retries.

## 6. Only then, delete the videos

Irreversible. Instagram will not reliably serve these reels again.

```bash
# back the archive up OFF this machine first — together these ARE the archive
rsync -a reels.db media/strips/ /Volumes/<somewhere-else>/reel-archive/

.venv/bin/ingest prune --videos --dry-run    # read the list
.venv/bin/ingest prune --videos
```

A video is deleted only when all three hold: its transcript exists (or the
reel has no speech), its strip is complete, and — for a content type the site
publishes — every current dish has a frame row and the post has a hero/venue
row. Anything short of that is kept and reported.

## Tuning after the fact

`FRAME_MIN` in the site's `src/export_db.py` decides which stored frames are
*published*. Every pick and its confidence stays in `reels.db` regardless, so
raising or lowering it is a rebuild, never a re-run of this pass.

**The model is not a one-way door either.** `ingest frames` rebuilds the
model's input from the 1 fps strip when the video is gone, so a rerun on a
different model works after `prune --videos` has deleted every original:

    FRAMES_MODEL=claude-opus-5 .venv/bin/ingest frames --force --limit 50

Sonnet 5 is the default on cost. Opus 5 is roughly 2.7x the price and is
better on the hard reels -- the ones where the dish is ambiguous or the
creator shows several at once. If the published frames disappoint, rerunning
a subset on Opus costs only the calls, never a re-download.

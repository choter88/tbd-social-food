#!/bin/bash
# Unattended ingestion: pick up any new creators, collect their recent reels,
# then process everything not already in the database.
#
# Run by launchd (see README). Safe to run by hand too.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

# One at a time. mkdir is atomic on macOS, and a stale lock after a crash is
# obvious (delete the directory). Exiting 0 keeps launchd from retry-storming.
LOCK=/tmp/reel-ingest.lock
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "$(date '+%F %T') already running (lock: $LOCK) — skipping this run"
  exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

# Nobody is waiting on a scheduled run, so pace it far more politely than an
# interactive one. python-dotenv does not override real env vars, so these
# win over .env. Override by exporting before calling this script.
export BATCH_SLEEP_MIN="${BATCH_SLEEP_MIN:-8}"
export BATCH_SLEEP_MAX="${BATCH_SLEEP_MAX:-12}"
export COLLECT_PAUSE_MIN="${COLLECT_PAUSE_MIN:-8}"
export COLLECT_PAUSE_MAX="${COLLECT_PAUSE_MAX:-12}"
export PYTHONUNBUFFERED=1

# Hold sleep off for as long as this script runs. Without it the machine can
# doze mid-run and the job looks hung rather than paused -- and on a headless
# box that is easy to trigger, because a screen-sharing session counts as
# user activity and disconnecting it starts the idle timer. `-w $$` ties the
# assertion to this script's lifetime, so it releases on exit either way.
caffeinate -dimsu -w $$ &
echo "$(date '+%F %T') holding sleep off for the duration of this run"

# launchd fires at the same second every night, and nothing else in this
# pipeline can hide that. Start somewhere in the following ~45 minutes
# instead. Skipped when run by hand (stdin is a terminal): a person at the
# keyboard is their own jitter.
if [ ! -t 0 ]; then
  DELAY=$((RANDOM % 2700))
  echo "$(date '+%F %T') waiting ${DELAY}s before starting"
  sleep "$DELAY"
fi

echo "=== $(date '+%F %T') starting ==="

# Pick up creators.txt changes pushed from another machine. Non-fatal: a
# network blip should not stop the run, it just uses the local list.
git pull --quiet --ff-only 2>&1 || echo "git pull failed — using local creators.txt"

source .venv/bin/activate || { echo "no .venv — see README setup"; exit 1; }

# Collecting and fetching interleave in short bouts rather than running as
# two long phases -- see cmd_run. Depth is still decided per creator: newest
# FIRST_RUN_LIMIT for one never harvested, otherwise only until the scroll
# reaches reels already ingested.
echo "--- collecting and fetching ---"
ingest run --from creators.txt --urls urls.txt

# New downloads are re-encoded during fetch, so this is only a safety net:
# it catches anything downloaded before that existed, plus the occasional
# reel whose encode failed at fetch time and would otherwise stay oversized
# forever (a finished reel is never re-fetched). A no-op once everything is
# small -- it just checks heights.
echo "--- shrinking oversized videos ---"
ingest shrink

# Both of these only touch places that are not already resolved, so a night
# with no new restaurants costs nothing. Both commit per place and skip what
# is done, so an interrupted run just picks up where it stopped next time.
echo "--- geocoding ---"
ingest geocode

echo "--- contacts ---"
ingest contacts

echo "--- status ---"
ingest status
echo "=== $(date '+%F %T') done ==="

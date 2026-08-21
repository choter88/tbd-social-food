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
export BATCH_SLEEP_MIN="${BATCH_SLEEP_MIN:-20}"
export BATCH_SLEEP_MAX="${BATCH_SLEEP_MAX:-45}"
export COLLECT_PAUSE_MIN="${COLLECT_PAUSE_MIN:-30}"
export COLLECT_PAUSE_MAX="${COLLECT_PAUSE_MAX:-90}"
export PYTHONUNBUFFERED=1

# How many recent reels to look at per creator per run. Small is fine for a
# recurring job: new reels appear at the top of a profile, and anything
# already ingested is skipped by shortcode. Raise it (or run `ingest collect
# <handle> --limit 200` once by hand) when adding a creator from scratch.
LIMIT="${COLLECT_LIMIT:-50}"

echo "=== $(date '+%F %T') starting ==="

# Pick up creators.txt changes pushed from another machine. Non-fatal: a
# network blip should not stop the run, it just uses the local list.
git pull --quiet --ff-only 2>&1 || echo "git pull failed — using local creators.txt"

source .venv/bin/activate || { echo "no .venv — see README setup"; exit 1; }

echo "--- collecting (limit $LIMIT/creator) ---"
ingest collect --from creators.txt --limit "$LIMIT" >> urls.txt

echo "--- processing ---"
ingest batch urls.txt

echo "--- status ---"
ingest status
echo "=== $(date '+%F %T') done ==="

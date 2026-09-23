#!/bin/bash
# Unattended ingestion: pick up any new creators, collect their recent reels,
# then process everything not already in the database.
#
# Run by launchd (see README). Safe to run by hand too.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

# Everything lives in main() and the last line calls it. Bash executes a
# script as it reads it, by byte offset, so editing this file while a run
# is in progress (runs last all day) resumes the running copy somewhere
# random in the new text -- that once re-launched `ingest run` from the
# middle of a comment and left an orphan with no lock. A function is parsed
# whole before any of it executes, so the running copy is unaffected.
main() {

# One at a time: two runs scrolling the same profiles and fetching the same
# reels from one account is both wasted work and an obvious tell. mkdir is
# atomic on macOS, so it is the lock. Exiting 0 keeps launchd from
# retry-storming.
#
# A run can legitimately last more than a day -- a fresh creator is up to
# FIRST_RUN_LIMIT reels and there are breaks built in -- so there is no
# timeout here on purpose. The next night simply skips, which is correct.
LOCK=/tmp/reel-ingest.lock
if ! mkdir "$LOCK" 2>/dev/null; then
  OWNER=$(cat "$LOCK/pid" 2>/dev/null)
  if [ -n "$OWNER" ] && kill -0 "$OWNER" 2>/dev/null; then
    SINCE=$(cat "$LOCK/started" 2>/dev/null || echo "unknown")
    echo "$(date '+%F %T') already running (pid $OWNER, since $SINCE) — skipping this run"
    exit 0
  fi
  # No live owner: the previous run was killed hard enough that its EXIT
  # trap never fired. Left alone this lock blocks every future run
  # silently, which has happened -- so reclaim it rather than wait to be
  # noticed.
  echo "$(date '+%F %T') stale lock from pid ${OWNER:-unknown} — reclaiming"
  rm -rf "$LOCK"
  mkdir "$LOCK" || { echo "could not take lock — giving up"; exit 0; }
fi
echo $$ > "$LOCK/pid"
date '+%F %T' > "$LOCK/started"
trap 'rm -rf "$LOCK"' EXIT

# Reel pages are viewed logged out (see ingest/reelpage.py): a block there
# costs a cool-off, not the account, so the sleep between reels is the
# interactive default rather than the politer 8-12s it was while the
# account did the fetching. Each reel already carries a 3-8s dwell on the
# page plus its own transcription time, so Instagram sees a page view every
# ~30s either way. Profile scrolls still use the account and keep their
# wider pause. python-dotenv does not override real env vars, so these win
# over .env. Override by exporting before calling this script.
export BATCH_SLEEP_MIN="${BATCH_SLEEP_MIN:-3}"
export BATCH_SLEEP_MAX="${BATCH_SLEEP_MAX:-5}"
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

# launchd fires at the same second every morning, and nothing else in this
# pipeline can hide that. Start somewhere in the following ~45 minutes
# instead. Keyed on SCHEDULED=1, which only the plist sets: the scheduled
# run lives inside a Terminal.app window (for Full Disk Access), so "is
# stdin a terminal" said yes for it too and the delay never once applied --
# every run started at 06:30:00 exactly. A person at the keyboard is their
# own jitter and gets none.
if [ "${SCHEDULED:-0}" = "1" ]; then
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
# NO_INSTAGRAM=1 skips this one step -- the only one that talks to Instagram.
# Everything after it (geocode, contacts, publish) is local or third-party,
# so a paused account can still ship what is already processed.
if [ "${NO_INSTAGRAM:-0}" = "1" ]; then
  echo "--- collecting and fetching: SKIPPED (NO_INSTAGRAM=1) ---"
else
  echo "--- collecting and fetching ---"
  ingest run --from creators.txt --urls urls.txt
fi

# Everything after fetching -- shrink, geocode, contacts, publish -- is its
# own script with its own lock, also run every evening by
# com.reelingest.publish so the site updates while this run is asleep.
./publish.sh

echo "=== $(date '+%F %T') done ==="
}

main "$@"; exit $?

# `; exit` on the line above matters as much as main() itself: after main
# returns, bash reads on from its old byte offset, and in a file edited
# mid-run that lands mid-text and runs whatever fragment is there (it ran
# half an echo line once). Nothing below that line is ever read, so notes
# go here, and edits to this file should keep that line's start in place.

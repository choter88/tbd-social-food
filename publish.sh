#!/bin/bash
# Post-processing and publishing: shrink, (frames), geocode, contacts,
# status, then hand the data to the site repo. Nothing here talks to
# Instagram.
#
# Its own script, its own lock, its own launchd job (com.reelingest.publish,
# evenings). It used to be the tail of run-ingest.sh, which only reached it
# when `ingest run` exited -- and the run now works through the day and
# sleeps through the night without exiting, so the site went days without
# an update. run-ingest.sh still calls this on its way out.
#
# Safe while `ingest run` is alive: it is asleep in the evenings, and
# SQLite in WAL mode with a busy timeout lets the two share reels.db.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

# Everything lives in main() and the last line calls it: bash reads a
# script by byte offset as it runs, so editing this file mid-run would
# otherwise derail the running copy. See run-ingest.sh.
main() {
LOCK=/tmp/reel-publish.lock
if ! mkdir "$LOCK" 2>/dev/null; then
  OWNER=$(cat "$LOCK/pid" 2>/dev/null)
  if [ -n "$OWNER" ] && kill -0 "$OWNER" 2>/dev/null; then
    echo "$(date '+%F %T') publish already running (pid $OWNER) — skipping"
    exit 0
  fi
  echo "$(date '+%F %T') stale publish lock from pid ${OWNER:-unknown} — reclaiming"
  rm -rf "$LOCK"
  mkdir "$LOCK" || { echo "could not take publish lock — giving up"; exit 0; }
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT

echo "=== $(date '+%F %T') publish starting ==="
# launchd hands this a file, not a terminal, and Python block-buffers
# output to files -- progress would land in scheduled.log in 8 KB lumps,
# indistinguishable from a hang.
export PYTHONUNBUFFERED=1
source .venv/bin/activate || { echo "no .venv — see README setup"; exit 1; }

# New downloads are re-encoded during fetch, so this is only a safety net:
# it catches anything downloaded before that existed, plus the occasional
# reel whose encode failed at fetch time and would otherwise stay oversized
# forever (a finished reel is never re-fetched). A no-op once everything is
# small -- it just checks heights.
echo "--- shrinking oversized videos ---"
ingest shrink

# Reels are extracted through the Batch API (half price): the day's run
# queues them and submits between bouts. Store every result still out
# before anything below reads the extractions. Up to an hour; anything
# later than that is stored on the next run, and published the night after.
echo "--- extraction: storing batch results ---"
ingest extract-batch --drain --timeout "${EXTRACT_DRAIN_S:-3600}" || true

# Both of these only touch places that are not already resolved, so a night
# with no new restaurants costs nothing. Both commit per place and skip what
# is done, so an interrupted run just picks up where it stopped next time.
# Frame extraction: OFF by default.
#
# `ingest frames` picks one frame per dish (plus a hero and a venue frame)
# for every reel the site publishes, and stores a timestamped transcript.
# It costs real money per reel (a model call each, through the Batch API),
# so it does not run on a schedule without being asked for. The code is
# complete and tested; this is a switch, not a stub. To turn it on for a
# run, or permanently:
#
#     RUN_FRAMES=1 ./publish.sh             # one run
#     export RUN_FRAMES=1                   # or set it in the environment
#
# Run the backfill by hand first (FRAMES_RUNBOOK.md): here it would hold
# the night's site publish until every batch of ~17k reels came back.
#
# Scope is the site's last build -- exactly the reels on the map, which our
# own geocoded-place test both under- and over-counts (7.8k published reels
# it misses, 1.2k unpublished it includes; 2026-10-10). A reel first
# published tonight is framed tomorrow.
if [ "${RUN_FRAMES:-0}" = "1" ]; then
  echo "--- frames ---"
  SITE_INDEX="${NOMNOM_DIR:-$(cd .. && pwd)/nomnom-publish}/src/places.json"
  if [ -s "$SITE_INDEX" ]; then
    ingest frames --published "$SITE_INDEX"
  else
    ingest frames
  fi
else
  echo "--- frames: off (set RUN_FRAMES=1 to enable) ---"
fi

echo "--- geocoding ---"
ingest geocode

echo "--- contacts ---"
ingest contacts

echo "--- status ---"
ingest status

# Rebuild the site, self-test it, and push it to GitHub: after this the
# only step left is Replit's pull + Publish. Its own script -- see
# site-publish.sh. A failure there does not fail the rest of publishing.
./site-publish.sh || true

# Off-machine copy of reels.db, the frames, the archive and the videos
# (backup.sh; a no-op until ./b2-setup.sh has stored a key). Last, so a
# slow upload never holds up the site; it has its own lock, and the first
# full upload is run by hand.
echo "--- backup ---"
./backup.sh || echo "backup did not finish -- the next run picks up where it stopped"

echo "=== $(date '+%F %T') publish done ==="
}

main "$@"; exit $?

# `; exit` on the line above matters as much as main() itself: after main
# returns, bash reads on from its old byte offset, and in a file edited
# mid-run that lands mid-text and runs whatever fragment is there (it ran
# half an echo line once). Nothing below that line is ever read, so notes
# go here, and edits to this file should keep that line's start in place.

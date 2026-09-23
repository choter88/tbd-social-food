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

# Both of these only touch places that are not already resolved, so a night
# with no new restaurants costs nothing. Both commit per place and skip what
# is done, so an interrupted run just picks up where it stopped next time.
# Frame extraction: OFF by default.
#
# `ingest frames` is the last read of each stored video -- a 1 fps archive
# strip, a transcript with timestamps, and one dish frame per dish. It costs
# real money per reel (a model call each), so it does not run on a schedule
# without being asked for. The code is complete and tested; this is a switch,
# not a stub. To turn it on for a run, or permanently:
#
#     RUN_FRAMES=1 ./run-ingest.sh          # one run
#     export RUN_FRAMES=1                   # or set it in the environment
#
# See FRAMES_RUNBOOK.md before enabling it on a full corpus.
if [ "${RUN_FRAMES:-0}" = "1" ]; then
  echo "--- frames ---"
  ingest frames
else
  echo "--- frames: off (set RUN_FRAMES=1 to enable) ---"
fi

echo "--- geocoding ---"
ingest geocode

echo "--- contacts ---"
ingest contacts

echo "--- status ---"
ingest status

# Hand the finished data to the site repo, if it is checked out beside this
# one. Skipped silently when it is not, so this script stays runnable on a
# machine that only ingests.
#
# The three files are exactly what export_db.py reads. creators.txt is
# copied because its ROSTER is the same format as ours and is otherwise a
# second list to keep in sync by hand -- which it was, and it went stale.
NOMNOM="${NOMNOM_DIR:-$(cd .. && pwd)/nomnom}"
if [ -d "$NOMNOM/src" ]; then
  echo "--- publishing to $NOMNOM ---"
  # Export to temporaries first: a failed or half-written export would
  # otherwise leave a truncated demo.json that export_db.py happily reads,
  # quietly shrinking the published dataset.
  # No trap here: the EXIT trap already belongs to the lock, and setting a
  # second one would silently replace it and leak the lock every run.
  TMP=$(mktemp -d)
  if ingest export-json > "$TMP/demo.json" && ingest export-places > "$TMP/places.tsv" \
     && [ -s "$TMP/demo.json" ] && [ -s "$TMP/places.tsv" ]; then
    mv "$TMP/demo.json" "$NOMNOM/src/demo.json"
    mv "$TMP/places.tsv" "$NOMNOM/src/places.tsv"
    # Not a straight copy: this list says "harvest", the site's says "has
    # enough on the map to show". Copying one as the other put creators on
    # the site with zero places and no logo.
    ingest export-roster > "$NOMNOM/src/creators.txt"
    # The picked dish frames, for supabase/upload_frames.py to push to
    # storage. Strips are NOT synced: they are the local archive that
    # replaces the videos, not something the site serves. Gated on the same
    # switch, so "frames off" means nothing about them moves either.
    if [ "${RUN_FRAMES:-0}" = "1" ] && [ -d media/frames ]; then
      mkdir -p "$NOMNOM/src/frames"
      rsync -a --delete media/frames/ "$NOMNOM/src/frames/"
    fi
    ( cd "$NOMNOM" && python3 src/export_db.py ) \
      || echo "export_db.py failed — demo.json/places.tsv are current, places.json is not"
  else
    echo "export failed — leaving the previous files in place"
  fi
  rm -rf "$TMP"
else
  echo "no site checkout at $NOMNOM — skipping publish"
fi

echo "=== $(date '+%F %T') publish done ==="
}

main "$@"; exit $?

# `; exit` on the line above matters as much as main() itself: after main
# returns, bash reads on from its old byte offset, and in a file edited
# mid-run that lands mid-text and runs whatever fragment is there (it ran
# half an echo line once). Nothing below that line is ever read, so notes
# go here, and edits to this file should keep that line's start in place.

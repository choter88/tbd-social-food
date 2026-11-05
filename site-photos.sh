#!/bin/bash
# The dish photos tonight's build points at, into the public `dish` bucket, by
# the site repo's supabase/upload_frames.py. site-publish.sh runs this twice:
#
#   up     before the Supabase load: what is new goes up first, so no published
#          row the load writes points at a photo that is not there yet
#   prune  after the load: what nothing publishes any more (a takedown, a held
#          take, a pick under FRAME_MIN) comes down once no published row
#          points at it
#
# Never fails the publish: a photo that is not there hides its own thumbnail.
# Nor holds it up: the uploader is stopped after PHOTOS_TIMEOUT seconds
# (default 900; the load's LOAD_TIMEOUT defaults to 300), and the next run
# resumes where its manifest stands. Its --selftest check gets
# PHOTOS_SELFTEST_TIMEOUT (default 60); one that times out counts as failed.
# The first upload (tens of thousands of photos) is run by hand,
# FRAMES_RUNBOOK.md section 5, and the uploader creates the manifest before it
# sends the first photo; until that exists this skips.
# So an interrupted first upload leaves a manifest, and the nightly then
# carries on with it, up to PHOTOS_TIMEOUT per call: rerun it the same day.
#
#   SITE=/path/to/the/site/checkout ./site-photos.sh up|prune
set -uo pipefail
cd "$(dirname "$0")" || exit 0

# Everything lives in main() and the last line calls it: bash reads a script by
# byte offset as it runs, and this one runs for up to PHOTOS_TIMEOUT, so a git
# pull of the live checkout meanwhile would otherwise derail the running copy.
# See publish.sh.
main() {
[ -n "${SITE:-}" ] || { echo "site: photos: SITE is not set -- skipped"; return 0; }
MODE="${1:-}"
case "$MODE" in
  up) FLAG="" ;;
  prune) FLAG="--prune" ;;
  *) echo "usage: SITE=<site checkout> $0 up|prune" >&2; return 0 ;;
esac
ENV_FILE="${ENV_FILE:-.env}"
# Seconds each site uploader call may run, and the --selftest gate before it (no
# network, so it takes well under a second; the limit only bounds a hang).
LIMIT="${PHOTOS_TIMEOUT:-900}"
CHECK_LIMIT="${PHOTOS_SELFTEST_TIMEOUT:-60}"
# perl's alarm survives the exec and ends the program with SIGALRM (status 142);
# the failed-exec guard keeps a missing python3 from passing as a success.
ALARM='alarm shift; exec @ARGV or do { print STDERR "$ARGV[0]: $!\n"; exit 127 }'
# The keys are read with the venv's dotenv; without the venv every read comes back
# empty, which would look like missing keys.
if [ ! -x .venv/bin/python ]; then
  echo "site: photos ($MODE): no .venv/bin/python in $(pwd) to read $ENV_FILE with -- skipped"
  return 0
fi
val() { .venv/bin/python -c "import sys; from dotenv import dotenv_values as d; print(d(sys.argv[1]).get(sys.argv[2]) or '')" "$ENV_FILE" "$1"; }
SB=$(val SUPABASE_URL); SK=$(val SUPABASE_SERVICE_KEY)
if [ -z "$SB" ] || [ -z "$SK" ]; then
  echo "site: photos ($MODE): no SUPABASE_URL and SUPABASE_SERVICE_KEY in $ENV_FILE -- skipped"
  return 0
fi
if [ ! -f "$SITE/supabase/.frames-uploaded.json" ]; then
  echo "site: photos ($MODE): no first upload yet (FRAMES_RUNBOOK.md, section 5: run it by hand) -- skipped"
  return 0
fi
# Run the site's uploader only if it is the manifest-aware one. Before the
# site's photo work is on its main, upload_frames.py there is a stamp-based
# uploader that ignores --prune and sends every src/frames/*.jpg, held takes
# included, to a public bucket. The new one answers --selftest (no network,
# exit 0 and the line below); the old one does not. The key stays out of that
# call: a script that has not shown it is the right one never gets it. It runs
# while the publish lock is held, twice a night, so it is bounded too: one that
# does not finish counts as one that failed.
CHECK=$(cd "$SITE" && env -u SUPABASE_SERVICE_KEY -u SUPABASE_URL \
    /usr/bin/perl -e "$ALARM" "$CHECK_LIMIT" python3 supabase/upload_frames.py --selftest 2>&1)
CRC=$?
case "$CRC:$CHECK" in
  0:*"upload_frames self-check OK"*) ;;
  142:*) echo "site: photos ($MODE): the site's supabase/upload_frames.py --selftest timed out after ${CHECK_LIMIT}s; treated as failed, so it is not run -- skipped"
     return 0 ;;
  *) echo "site: photos ($MODE): the site's supabase/upload_frames.py did not pass --selftest (last line: ${CHECK##*$'\n'}); an older one would upload held photos too -- skipped"
     return 0 ;;
esac
LOG="$SITE.photos.log"
# The uploader's own limit is 60 s per request, so a network that stalls (the
# load hung 14 and 18 hours on 2026-10-01/02) would hold the publish lock for
# minutes to hours: LIMIT ends it. python3 -u: written to a file, its stdout
# would otherwise reach the log after its stderr, and the last lines below would
# not be the last things it said.
( cd "$SITE" && SUPABASE_URL="$SB" SUPABASE_SERVICE_KEY="$SK" \
    /usr/bin/perl -e "$ALARM" "$LIMIT" python3 -u supabase/upload_frames.py $FLAG ) > "$LOG" 2>&1
RC=$?
if [ "$RC" = 0 ]; then
  echo "site: photos ($MODE): $(tail -1 "$LOG")"
elif [ "$RC" = 142 ]; then
  echo "site: photos ($MODE): stopped after ${LIMIT}s (the publish goes ahead; the next one resumes)"
else
  echo "site: photos ($MODE): did not finish (the publish goes ahead; a missing photo hides itself). Last lines ($LOG):"
  # With many failures the "N failed; a rerun retries them:" header is further
  # up than the last three lines: show it too, once, in the log's order.
  awk '{ l[NR] = $0 } /^[0-9]+ failed/ { h[NR] = 1 }
       END { for (i = 1; i <= NR; i++) if (h[i] || i > NR - 3) print l[i] }' "$LOG"
fi
return 0
}

main "$@"; exit $?

# `; exit` on the line above keeps a copy of this script that is running
# while the file is edited from reading on into the new text once main
# returns (see publish.sh). Notes go below it, never above.

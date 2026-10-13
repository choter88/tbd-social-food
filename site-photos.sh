#!/bin/bash
# The dish photos tonight's build points at, into the public `dish` bucket, by
# the site repo's supabase/upload_frames.py. site-publish.sh runs this twice:
#
#   up     before the Supabase load: what is new goes up first, so the rows
#          the load writes never point at a photo that is not there yet
#   prune  after the load: what nothing publishes any more (a takedown, a held
#          take, a pick under FRAME_MIN) comes down once no row points at it
#
# Never fails the publish: a photo that is not there hides its own thumbnail.
# The first upload (tens of thousands of photos) is run by hand, which also
# creates the manifest; until that exists this skips, so a publish never waits
# on it.
#
#   SITE=/path/to/the/site/checkout ./site-photos.sh up|prune
set -uo pipefail
cd "$(dirname "$0")" || exit 0
SITE="${SITE:?SITE is the site checkout}"
MODE="${1:-}"
case "$MODE" in
  up) FLAG="" ;;
  prune) FLAG="--prune" ;;
  *) echo "usage: SITE=<site checkout> $0 up|prune" >&2; exit 0 ;;
esac
ENV_FILE="${ENV_FILE:-.env}"
val() { .venv/bin/python -c "import sys; from dotenv import dotenv_values as d; print(d(sys.argv[1]).get(sys.argv[2]) or '')" "$ENV_FILE" "$1"; }
SB=$(val SUPABASE_URL); SK=$(val SUPABASE_SERVICE_KEY)
if [ -z "$SB" ] || [ -z "$SK" ]; then
  echo "site: photos ($MODE): no SUPABASE_URL and SUPABASE_SERVICE_KEY in $ENV_FILE -- skipped"
  exit 0
fi
if [ ! -f "$SITE/supabase/.frames-uploaded.json" ]; then
  echo "site: photos ($MODE): no first upload yet (the site repo's docs/superpowers/plans/2026-10-13-dish-photos-web.md, Task 4: run it by hand) -- skipped"
  exit 0
fi
LOG="$SITE.photos.log"
if ( cd "$SITE" && SUPABASE_URL="$SB" SUPABASE_SERVICE_KEY="$SK" python3 supabase/upload_frames.py $FLAG ) > "$LOG" 2>&1; then
  echo "site: photos ($MODE): $(tail -1 "$LOG")"
else
  echo "site: photos ($MODE): did not finish (the publish goes ahead; a missing photo hides itself). Last lines ($LOG):"
  tail -3 "$LOG"
fi
exit 0

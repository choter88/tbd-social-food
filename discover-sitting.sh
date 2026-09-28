#!/bin/bash
# One-off: creator discovery's Instagram stage (`ingest profiles`) for a set
# of metros, in sittings, then `ingest score` for each.
#
# Profiles open in the account's browser (.pw-profile), the same one
# `ingest run` scrolls creators with, and Chromium cannot share a profile
# between two processes. So this holds the ingest lock for its whole
# duration: the daily run finds it held and stands aside ("already
# running"), and resumes once this releases it and kickstarts the job.
#
# Person hours only (profiles.py stops at 18:00 by itself; this sleeps to the
# next morning and carries on). Resumable: profiles only visits candidates
# still 'found'. Stops for good on a block -- never retries into one.
#
#   DISCOVER_CITIES="austin denver" ./discover-sitting.sh
set -uo pipefail
cd "$(dirname "$0")" || exit 1

main() {
source .venv/bin/activate || { echo "discover: no .venv"; return 1; }
export PYTHONUNBUFFERED=1
CITIES="${DISCOVER_CITIES:-austin denver miami nyc boston phoenix portland chicago nashville new-orleans atlanta minneapolis}"
IN_SQL="'$(echo $CITIES | sed "s/ /','/g")'"

LOCK=/tmp/reel-ingest.lock
if ! mkdir "$LOCK" 2>/dev/null; then
  OWNER=$(cat "$LOCK/pid" 2>/dev/null)
  if [ -n "$OWNER" ] && kill -0 "$OWNER" 2>/dev/null; then
    echo "$(date '+%F %T') discover: ingest run (pid $OWNER) holds the lock — not starting"; return 0
  fi
  rm -rf "$LOCK"; mkdir "$LOCK" || { echo "discover: could not take lock"; return 0; }
fi
echo $$ > "$LOCK/pid"
date '+%F %T' > "$LOCK/started"
trap 'rm -rf "$LOCK"' EXIT
echo "=== $(date '+%F %T') discover sitting: profiles for $CITIES ==="

while :; do
  # Called out more than vouched for: ranked last anyway, and not worth a
  # profile load on the account. Kept as 'dropped' with the reason.
  sqlite3 reels.db "UPDATE candidates SET status='dropped',
      reason='net called-out (endorsements < 0): not profiled'
    WHERE status='found' AND endorsements < 0 AND city IN ($IN_SQL)"
  TODO=$(sqlite3 reels.db "SELECT COUNT(*) FROM candidates WHERE status='found' AND city IN ($IN_SQL)")
  [ "$TODO" -eq 0 ] && break
  if BLOCK=$(python -c "from ingest import breaker; u=breaker.blocked_until(); print(u or '')") && [ -n "$BLOCK" ]; then
    WAIT=$(python -c "from datetime import datetime; from ingest import breaker; print(max(60, int((breaker.blocked_until()-datetime.now()).total_seconds())))")
    # A cool-off already in place (from the reel side) is waited out. One
    # tripped during this sitting stops it: see below.
    echo "discover: cooling off until $BLOCK — $TODO profiles left"; sleep "$WAIT"; continue
  fi
  NIGHT=$(python -c "import random; from datetime import datetime; from ingest import pace, profiles
print(int(pace.night_length(datetime.now(), profiles.WAKE + random.uniform(0.1, 0.6), profiles.BED)))")
  if [ "$NIGHT" -gt 0 ]; then
    echo "discover: $TODO profiles left — sleeping until morning ($(date -v+${NIGHT}S '+%a %H:%M'))"
    sleep "$NIGHT"; continue
  fi
  BEFORE=$TODO
  for c in $CITIES; do
    ingest profiles "$c"
    if [ -n "$(python -c "from ingest import breaker; print(breaker.blocked_until() or '')")" ]; then
      echo "discover: BLOCKED during profiles — stopping the sitting; nothing retries into a block"
      return 1
    fi
  done
  AFTER=$(sqlite3 reels.db "SELECT COUNT(*) FROM candidates WHERE status='found' AND city IN ($IN_SQL)")
  if [ "$AFTER" -ge "$BEFORE" ] && [ "$(python -c "from ingest import profiles; print(int(profiles.in_person_hours()))")" = "1" ]; then
    # A whole daytime pass that fetched nothing is a broken browser or
    # session, not a slow one: stop rather than relaunch it every minute.
    echo "discover: a full pass in person hours made no progress ($AFTER left) — stopping; see the lines above"
    return 1
  fi
  sleep 60
done

echo "--- discover: scoring ---"
for c in $CITIES; do ingest score "$c"; done
# Each metro's top N by the review sheet's rank, straight into creators.txt
# (committed and pushed) -- no hand review, by choice (2026-09-27).
echo "--- discover: keeping each metro's top ${DISCOVER_KEEP:-10} ---"
for c in $CITIES; do
  ingest keep "$c" --top "${DISCOVER_KEEP:-10}" || echo "discover: nothing kept for $c"
done
echo "=== $(date '+%F %T') discover sitting done: review-<city>.html written ==="
rm -rf "$LOCK"; trap - EXIT
# Hand the account's browser back to the daily run.
[ "${NO_KICKSTART:-0}" = "1" ] || launchctl kickstart "gui/$(id -u)/com.reelingest.daily" 2>/dev/null || true
# One-off: without its plist it does not come back at the next login.
rm -f "$HOME/Library/LaunchAgents/com.reelingest.discover.plist"
}

main "$@"; exit $?

# Notes go below the line above (see publish.sh for why).

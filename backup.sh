#!/bin/bash
# Off-machine backup to Backblaze B2, through rclone: a snapshot of
# reels.db, media/frames/, media/archive/ and the videos.
#
# One-time setup: ./b2-setup.sh stores the bucket and its key as the rclone
# remote `reelbackup:`. Until then this prints a line and exits 0, so
# publish.sh can call it every night regardless.
#
# Copy only, never sync: a video `prune --videos` deletes here stays in the
# bucket, so the prune removes the local copy, not the last one. B2 keeps
# every version of a file that changes, so nothing here overwrites a backup
# either. Safe to interrupt and rerun -- rclone skips what is already there.
#
# Extra arguments go to every rclone call: `./backup.sh --dry-run` lists
# what would be uploaded.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

# Same shape as run-ingest.sh: everything in main(), so editing this file
# while a long upload runs cannot change what the running copy does.
main() {

DEST="${BACKUP_DEST:-reelbackup:}"
if ! rclone listremotes 2>/dev/null | grep -qx "${DEST%%:*}:"; then
  echo "--- backup: no rclone remote ${DEST%%:*}: (see ./b2-setup.sh) -- skipped ---"
  exit 0
fi

# The first upload takes hours and publish.sh calls this every evening:
# one at a time.
LOCK=/tmp/reel-backup.lock
if ! mkdir "$LOCK" 2>/dev/null; then
  OWNER=$(cat "$LOCK/pid" 2>/dev/null)
  if [ -n "$OWNER" ] && kill -0 "$OWNER" 2>/dev/null; then
    echo "$(date '+%F %T') backup already running (pid $OWNER) -- skipping"
    exit 0
  fi
  rm -rf "$LOCK"
  mkdir "$LOCK" || { echo "could not take backup lock -- giving up"; exit 0; }
fi
echo $$ > "$LOCK/pid"
SNAP=$(mktemp -d)
trap 'rm -rf "$LOCK" "$SNAP"' EXIT

# Daytime uploads leave a third of the 50 Mbps uplink (measured 2026-10-11)
# to `ingest run` and the Batch API, whose uploads already stall when the
# line is busy. 4M is MiB/s, about 34 Mbps. Overnight, no limit.
FLAGS=(--fast-list --transfers 16 --checkers 16 --bwlimit "${BACKUP_BWLIMIT:-08:00,4M 23:00,off}"
       --retries 5 --low-level-retries 20
       --stats 10m --stats-one-line --stats-log-level NOTICE "$@")
FAILED=0

echo "=== $(date '+%F %T') backup to $DEST ==="

# sqlite's online backup copies the database as of one moment, beside a
# live writer (WAL mode); a plain file copy of reels.db mid-write is not a
# database. One snapshot a day, by date: ~1.4 GB, a few hundred MB gzipped.
echo "--- reels.db ---"
if .venv/bin/python - "$SNAP/reels.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect("reels.db")
dst = sqlite3.connect(sys.argv[1])
src.backup(dst)
dst.close()
PY
then
  gzip "$SNAP/reels.db" &&
    rclone copyto "$SNAP/reels.db.gz" "${DEST}db/reels-$(date +%F).db.gz" "${FLAGS[@]}" || FAILED=1
else
  FAILED=1
fi

echo "--- frames ---"
rclone copy media/frames "${DEST}frames" "${FLAGS[@]}" || FAILED=1

# <shortcode>.tmp.mp4 is an archive being built (frames.build_archive).
if [ -d media/archive ]; then
  echo "--- archive ---"
  rclone copy media/archive "${DEST}archive" --filter '- *.tmp.mp4' "${FLAGS[@]}" || FAILED=1
fi

# The videos sit at the top of media/ as <shortcode>.<ext>. A second dot is
# work in progress -- a download (.part, .f137.mp4) or a re-encode
# (.shrunk.mp4) -- and is left for the next run.
echo "--- videos ---"
rclone copy media "${DEST}videos" --max-depth 1 \
  --filter '- *.*.*' --filter '+ *.{mp4,webm,mkv,mov}' --filter '- *' "${FLAGS[@]}" || FAILED=1

echo "=== $(date '+%F %T') backup $([ $FAILED = 0 ] && echo done || echo 'FAILED -- rerun to retry') ==="
exit $FAILED
}

main "$@"; exit $?

# Nothing below the line above is ever read (see the end of run-ingest.sh).

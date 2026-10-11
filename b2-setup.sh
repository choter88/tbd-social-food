#!/bin/bash
# One-time: tell backup.sh where to write. Asks for a Backblaze B2 bucket
# and an application key for it, and stores them as the rclone remote
# `reelbackup:` (in ~/.config/rclone/rclone.conf, readable by you only).
#
# Use a key restricted to that one bucket (Backblaze -> Application Keys ->
# Add a New Application Key -> the bucket, Read and Write), not the master
# key: this machine runs unattended, and a key on it that can reach -- and
# delete -- every bucket in the account is a bigger thing to lose with it.
#
# Rerun to change the bucket or the key.
set -euo pipefail
command -v rclone >/dev/null || { echo "rclone is missing: brew install rclone"; exit 1; }

read -rp "B2 bucket name: " BUCKET
read -rp "keyID: " ID
read -rsp "applicationKey (not shown): " KEY; echo
[ -n "$BUCKET" ] && [ -n "$ID" ] && [ -n "$KEY" ] || { echo "all three are needed"; exit 1; }

rclone config create reelbackup-b2 b2 account "$ID" key "$KEY" --non-interactive >/dev/null
rclone config create reelbackup alias remote "reelbackup-b2:$BUCKET" --non-interactive >/dev/null
chmod 600 "$(rclone config file | tail -1)"

echo "checking that it can write to $BUCKET ..."
if echo "written by b2-setup.sh $(date '+%F %T')" | rclone rcat reelbackup:setup-check.txt &&
   rclone lsf reelbackup: | grep -qx setup-check.txt; then
  echo "ok -- ./backup.sh will upload to $BUCKET"
else
  echo "could not write to $BUCKET: check the keyID and key, the bucket name,"
  echo "and that the key is for that bucket"
  exit 1
fi

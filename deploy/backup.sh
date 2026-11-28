#!/usr/bin/env bash
# Daily backup (kronvenue-backup.timer starts kronvenue-backup.service, as root, with /etc/kronvenue/env loaded):
#  1. a consistent copy of the database, gzipped, into /var/backups/kronvenue (scripts/backup.py; old ones pruned);
#  2. when KRONVENUE_BACKUP_TARGET is set: rsync over SSH of those backups and of the media folder to the Storage Box.
# The master secret is NOT copied anywhere: keep it in your password manager (docs/DEPLOY.md).
set -euo pipefail

OUT=/var/backups/kronvenue
KEEP="${KRONVENUE_BACKUP_KEEP_DAYS:-14}"
/usr/bin/python3 /srv/kronvenue/scripts/backup.py --db "${KRONVENUE_DB:?KRONVENUE_DB is not set}" --out "$OUT" --keep-days "$KEEP"

TARGET="${KRONVENUE_BACKUP_TARGET:-}"
if [ -z "$TARGET" ]; then
  echo "off-site copy skipped: KRONVENUE_BACKUP_TARGET is empty"
  exit 0
fi

KEY=/etc/kronvenue/backup_key
HOSTS=/etc/kronvenue/backup_known_hosts
for f in "$KEY" "$HOSTS"; do
  if [ ! -r "$f" ]; then echo "off-site copy FAILED: $f is missing (docs/DEPLOY.md, step 7)" >&2; exit 1; fi
done
SSH="ssh -p 23 -i $KEY -o IdentitiesOnly=yes -o UserKnownHostsFile=$HOSTS -o StrictHostKeyChecking=yes -o BatchMode=yes"

# Database backups: mirror the local folder, so the Storage Box keeps the same number of days.
rsync -a --delete -e "$SSH" "$OUT/" "$TARGET/db/"
# Posters and images: copied, never deleted on the Storage Box by this job.
MEDIA="${KRONVENUE_MEDIA_DIR:-}"
if [ -n "$MEDIA" ] && [ -d "$MEDIA" ]; then
  rsync -a -e "$SSH" "$MEDIA/" "$TARGET/media/"
fi
echo "off-site copy ok: $TARGET"

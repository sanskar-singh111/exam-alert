#!/usr/bin/env bash
# Daily backup of data/notices.db, run by cron as the app user (see exam-alert.cron).
# Writes data/backups/notices-YYYY-MM-DD.db.gz (the date in IST) and keeps the newest 7.
# Also deletes one-off backups made by hand before a deploy (pre-*, e.g. pre-v7-notices-...)
# once they are more than 7 days old. Runs nightly, so a backup lasts at most about 8 days,
# as PRIVACY.md and /privacy say.
# sqlite3's .backup is safe while the app is running.
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/exam-alert}
DB="$APP_DIR/data/notices.db"
DEST="$APP_DIR/data/backups"
KEEP=7
MAX_AGE_MINUTES=$((7 * 24 * 60))

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

[ -f "$DB" ] || { echo "$(now) backup FAILED: $DB not found" >&2; exit 1; }
mkdir -p "$DEST"
# Work from a folder this user can read: run by hand via sudo, the starting folder may not
# be (find then fails).
cd "$DEST"

# One-off pre-deploy backups: delete those older than 7 days. Done before the daily
# backup, so it happens even on a day that backup fails.
find "$DEST" -maxdepth 1 -type f -name 'pre-*' -mmin +"$MAX_AGE_MINUTES" | while IFS= read -r old; do
  rm -f -- "$old"
  echo "$(now) deleted old pre-deploy backup: $(basename "$old")"
done

name="notices-$(TZ=Asia/Kolkata date +%Y-%m-%d).db"
tmp="$DEST/.$name.tmp"
rm -f "$tmp" "$tmp.gz"

sqlite3 -cmd ".timeout 30000" "$DB" ".backup '$tmp'"
check=$(sqlite3 "$tmp" "PRAGMA integrity_check;")
if [ "$check" != "ok" ]; then
  echo "$(now) backup FAILED integrity check: $check" >&2
  rm -f "$tmp"
  exit 1
fi
rows=$(sqlite3 "$tmp" "SELECT count(*) FROM notices;")
gzip -9 -c "$tmp" > "$tmp.gz"
mv -f "$tmp.gz" "$DEST/$name.gz"
rm -f "$tmp"

# Keep the newest $KEEP (file names sort by date).
ls -1 "$DEST"/notices-*.db.gz | sort -r | tail -n +$((KEEP + 1)) | while read -r old; do
  rm -f -- "$old"
done

echo "$(now) backup ok: $name.gz ($rows notices, $(ls -1 "$DEST"/notices-*.db.gz | wc -l) kept)"

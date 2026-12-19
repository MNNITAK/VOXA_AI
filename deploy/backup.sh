#!/usr/bin/env bash
# Back up the database: deploy/backup.sh [label]
#
# Writes $BACKUP_DIR/<label>-<time>.dump (default ~/voxa-backups) and reads it
# back. The nightly timer uses the label "daily"; only those are ever deleted,
# after BACKUP_KEEP_DAYS days, and the newest three always stay. With
# BACKUP_GCS_BUCKET in .env the dump is also copied off the server.
#
# A dump holds personal data and encrypted provider keys. It is useless without
# MASTER_KEY, which is not in it: keep that somewhere else.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

label="${1:-manual}"
[[ "$label" =~ ^[a-z-]+$ ]] || die "the label may contain only a-z and -"
keep_days="$(env_get BACKUP_KEEP_DAYS)"
keep_days="${keep_days:-14}"
[[ "$keep_days" =~ ^[0-9]+$ ]] || die "BACKUP_KEEP_DAYS must be a number"
bucket="$(env_get BACKUP_GCS_BUCKET)"
ping_url="$(env_get BACKUP_PING_URL)"

finished() {
  local status=$?
  shield
  [ "$status" = 0 ] || tell "The backup failed or was interrupted: exit status $status."
  [ -z "${file:-}" ] || rm -f "$file.partial"
  if [ "$label" = daily ] && [ -n "$ping_url" ]; then
    [ "$status" = 0 ] || ping_url="$ping_url/fail"
    curl -fsS -m 10 --retry 3 -o /dev/null "$ping_url" ||
      echo "warning: could not report to BACKUP_PING_URL" >&2
  fi
  exit "$status"
}
trap finished EXIT

take_lock wait
file="$BACKUP_DIR/$label-$(date -u +%Y%m%dT%H%M%SZ).dump"
dump_database "$file"
echo "backup: $file ($(wc -c < "$file" | tr -d ' ') bytes, read back)"

if [ -n "$bucket" ]; then
  # Its service account may only create objects (docs/HUMAN_TODO.md); a parallel
  # upload would also need to read and delete its parts.
  CLOUDSDK_STORAGE_PARALLEL_COMPOSITE_UPLOAD_ENABLED=False \
    gcloud storage cp --quiet "$file" "gs://${bucket#gs://}/" ||
    die "the dump is on this server, but the copy to $bucket failed."
  echo "copied to gs://${bucket#gs://}/"
fi

# Newest first, so the first three are skipped whatever their age. Runs last:
# if anything above failed, nothing is deleted.
kept=0
for old in $(ls -1r "$BACKUP_DIR" | grep -E '^daily-[0-9TZ]+\.dump$' || true); do
  kept=$((kept + 1))
  [ "$kept" -gt 3 ] || continue
  find "$BACKUP_DIR/$old" -mtime "+$keep_days" -print -delete | sed 's/^/deleted: /'
done

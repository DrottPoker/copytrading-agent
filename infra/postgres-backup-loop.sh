#!/usr/bin/env sh
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
BACKUP_INTERVAL_SECONDS="${BACKUP_INTERVAL_SECONDS:?BACKUP_INTERVAL_SECONDS must be configured}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:?BACKUP_RETENTION_DAYS must be configured}"
# A default, so a container still running with an older environment keeps backing up.
BACKUP_MAX_FILES="${BACKUP_MAX_FILES:-10}"
POSTGRES_HOST="${POSTGRES_HOST:-postgres}"

# Keep the newest dumps only. The timestamp in the name sorts by time.
prune_by_count() {
  ls -1 "$BACKUP_DIR"/copyagent-postgres-*.dump 2>/dev/null |
    sort -r |
    tail -n +"$((BACKUP_MAX_FILES + 1))" |
    while IFS= read -r old; do rm -f -- "$old"; done
}

umask 077
mkdir -p "$BACKUP_DIR"

while true; do
  timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
  target="${BACKUP_DIR}/copyagent-postgres-${timestamp}.dump"

  partial="$(mktemp "$target.XXXXXX")"
  if PGPASSWORD="$POSTGRES_PASSWORD" pg_dump \
    -h "$POSTGRES_HOST" \
    -U "$POSTGRES_USER" \
    -d "$POSTGRES_DB" \
    --format=custom \
    --no-owner \
    --no-privileges \
    > "$partial" &&
    pg_restore --exit-on-error --file=/dev/null "$partial" &&
    mv -f -- "$partial" "$target"; then
    find "$BACKUP_DIR" -type f -name 'copyagent-postgres-*.dump' -mtime +"$BACKUP_RETENTION_DAYS" -delete
    prune_by_count
    echo "Backup completed: $target"
  else
    rm -f -- "$partial"
    echo "Backup or archive validation failed." >&2
  fi

  sleep "$BACKUP_INTERVAL_SECONDS"
done

#!/usr/bin/env sh
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
BACKUP_INTERVAL_SECONDS="${BACKUP_INTERVAL_SECONDS:?BACKUP_INTERVAL_SECONDS must be configured}"
export BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:?BACKUP_RETENTION_DAYS must be configured}"
export BACKUP_RECENT_FILES="${BACKUP_RECENT_FILES:?BACKUP_RECENT_FILES must be configured}"
POSTGRES_HOST="${POSTGRES_HOST:-postgres}"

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
    echo "Backup completed: $target"
    # Exiting here would restart the container, which writes a new dump each time.
    sh "$(dirname "$0")/prune-backups.sh" "$BACKUP_DIR" ||
      echo "Could not prune old backups." >&2
  else
    rm -f -- "$partial"
    echo "Backup or archive validation failed." >&2
  fi

  sleep "$BACKUP_INTERVAL_SECONDS"
done

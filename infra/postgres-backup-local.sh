#!/usr/bin/env bash
set -euo pipefail

COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.vps.yml}"
BACKUP_DIR="${BACKUP_DIR:-backups/postgres}"
BACKUP_CONFIG_FILE="${BACKUP_CONFIG_FILE:-backend/config/backup.env}"

if [ ! -f "$COMPOSE_FILE" ]; then
  echo "Run this script from the repository root or set COMPOSE_FILE." >&2
  exit 1
fi
if [ ! -f "$BACKUP_CONFIG_FILE" ]; then
  echo "Backup config was not found at $BACKUP_CONFIG_FILE." >&2
  exit 1
fi

# shellcheck disable=SC1090
. "$BACKUP_CONFIG_FILE"
export BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:?BACKUP_RETENTION_DAYS must be configured}"
export BACKUP_RECENT_FILES="${BACKUP_RECENT_FILES:?BACKUP_RECENT_FILES must be configured}"

umask 077
mkdir -p "$BACKUP_DIR"

timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
target="${BACKUP_DIR}/copyagent-postgres-${timestamp}.dump"

partial="$(mktemp "$target.XXXXXX")"
trap 'rm -f -- "$partial"' EXIT

docker compose -f "$COMPOSE_FILE" exec -T postgres sh -c \
  'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-owner --no-privileges' \
  > "$partial"
# Decode the full archive without executing any of its SQL.
docker compose -f "$COMPOSE_FILE" exec -T postgres \
  pg_restore --exit-on-error --file=/dev/null < "$partial"
mv -f -- "$partial" "$target"

# The dump is complete here, so failed pruning must not stop a deployment.
sh "$(dirname "$0")/prune-backups.sh" "$BACKUP_DIR" ||
  echo "Warning: could not prune old backups in $BACKUP_DIR." >&2

echo "$target"

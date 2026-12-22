#!/usr/bin/env sh
# Delete old dumps from one directory. Keeps the newest BACKUP_RECENT_FILES dumps
# plus the newest dump of each of the latest BACKUP_RETENTION_DAYS days that have
# one, so many deployments in one day never push out the daily history.
#
# Usage: sh infra/prune-backups.sh <directory>
set -eu

dir="${1:?Usage: prune-backups.sh <directory>}"
days="${BACKUP_RETENTION_DAYS:?BACKUP_RETENTION_DAYS must be configured}"
recent="${BACKUP_RECENT_FILES:?BACKUP_RECENT_FILES must be configured}"

# A bad limit must never delete anything.
for limit in "$days" "$recent"; do
  case "$limit" in
    '' | *[!0-9]*) limit=0 ;;
  esac
  if [ "$limit" -lt 1 ]; then
    echo "Backup limits must be whole numbers of at least 1. Nothing was deleted." >&2
    exit 1
  fi
done

cd "$dir"
# The UTC timestamp in the name sorts by time and holds the day.
ls -1 | sort -r | awk -v days="$days" -v recent="$recent" '
  !/^copyagent-postgres-[0-9]+T[0-9]+Z\.dump$/ { next }
  {
    day = substr($0, length("copyagent-postgres-") + 1, 8)
    keep = ++files <= recent
    if (day != latest_day) {
      latest_day = day
      if (++days_seen <= days) keep = 1
    }
    if (!keep) print
  }
' | while IFS= read -r old; do rm -f -- "$old"; done

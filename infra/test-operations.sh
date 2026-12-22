#!/usr/bin/env bash
# Exercise the path filter and both publication paths without a daemon or network.
set -euo pipefail
repo="$PWD"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
cd "$tmp"
git init -q
git config user.name test
git config user.email test@example.invalid
commit_fixture() {
  git add -A
  git -c commit.gpgsign=false commit -qm fixture
}
mkdir docs
touch app.py
commit_fixture
touch docs/notes.md README.md
commit_fixture
bash "$repo/infra/docs-only.sh" HEAD~ HEAD
git mv app.py docs/code.md
commit_fixture
if bash "$repo/infra/docs-only.sh" HEAD~ HEAD; then exit 1; fi
touch docs/start.sh
commit_fixture
if bash "$repo/infra/docs-only.sh" HEAD~ HEAD; then exit 1; fi

mkdir bin
export PATH="$tmp/bin:$PATH"
export BACKUP_DIR="$tmp/dumps" BACKUP_CONFIG_FILE="$tmp/config" COMPOSE_FILE="$tmp/compose"
export BACKUP_INTERVAL_SECONDS=5 BACKUP_RETENTION_DAYS=7 BACKUP_RECENT_FILES=4
export POSTGRES_PASSWORD="" POSTGRES_USER="" POSTGRES_DB=""
printf '%s\n' BACKUP_RETENTION_DAYS=7 BACKUP_RECENT_FILES=4 > config
touch compose
cat > bin/docker <<'SH'
#!/bin/sh
case "$*" in
  *pg_dump*) pg_dump ;;
  *pg_restore*) pg_restore ;;
  *) exit 1 ;;
esac
SH
printf '%s\n' '#!/bin/sh' 'echo archive' > bin/pg_dump
printf '%s\n' '#!/bin/sh' 'exit 42' > bin/sleep
cat > bin/pg_restore <<'SH'
#!/bin/sh
[ -z "$(find "$BACKUP_DIR" -name '*.dump')" ] || exit 1
[ "$VALID" = yes ]
SH
chmod +x bin/*
for script in postgres-backup-loop postgres-backup-local; do
  export BACKUP_DIR="$tmp/$script"
  for VALID in no yes; do
    export VALID
    result=0
    bash "$repo/infra/$script.sh" || result=$?
    if [ "$script" = postgres-backup-loop ]; then
      [ "$result" = 42 ]
    elif [ "$VALID" = yes ]; then
      [ "$result" = 0 ]
    else
      [ "$result" != 0 ]
    fi
    if [ "$VALID" = no ]; then
      [ -z "$(ls -A "$BACKUP_DIR")" ]
    else
      [ "$(cat "$BACKUP_DIR"/*.dump)" = archive ]
    fi
  done
done

# Eight deployments in one day must not push out the daily history.
dumps="$tmp/prune"
mkdir "$dumps"
run_prune() { sh "$repo/infra/prune-backups.sh" "$dumps"; }
touch "$dumps"/copyagent-postgres-202612{11,12,13,14,15,16,17,18,19}T220000Z.dump
touch "$dumps"/copyagent-postgres-20261220T{02,03,04,05,06,10,11,22}0000Z.dump
touch "$dumps/manual-20261201.dump" "$dumps/copyagent-postgres-20261220T230000Z.dump.partial"
expected="$(printf '%s\n' \
  copyagent-postgres-202612{14,15,16,17,18,19}T220000Z.dump \
  copyagent-postgres-20261220T{06,10,11,22}0000Z.dump \
  copyagent-postgres-20261220T230000Z.dump.partial manual-20261201.dump)"
run_prune
[ "$(ls -1 "$dumps" | LC_ALL=C sort)" = "$(LC_ALL=C sort <<<"$expected")" ]
# A second run and invalid limits delete nothing.
run_prune
for limit in 0 00 -1 x 1.5; do
  if BACKUP_RETENTION_DAYS="$limit" run_prune 2>/dev/null; then exit 1; fi
  if BACKUP_RECENT_FILES="$limit" run_prune 2>/dev/null; then exit 1; fi
done
[ "$(ls -1 "$dumps" | LC_ALL=C sort)" = "$(LC_ALL=C sort <<<"$expected")" ]
echo "Operations checks passed."

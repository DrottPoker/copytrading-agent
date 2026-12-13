#!/usr/bin/env bash
# Read a trusted custom-format dump from stdin. No host files, published ports or workers.
set -euo pipefail

[ "$#" = 1 ] || { echo "Usage: bash infra/rehearse-restore.sh EXPECTED_REVISION < trusted.dump" >&2; exit 1; }
revision="$1"
[[ "$revision" =~ ^[0-9a-f]{12}$ ]] || exit 1
started=$SECONDS
db="$(docker run --pull=never --rm -d --network none -e POSTGRES_HOST_AUTH_METHOD=trust \
  postgres:18.6-alpine postgres -c listen_addresses='' -c shared_preload_libraries=pg_stat_statements)"
trap 'docker rm -fv "$db" >/dev/null 2>&1 || true' EXIT

# The temporary init server must finish before the final server is ready.
for _ in $(seq 1 60); do
  if docker exec "$db" sh -c 'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U postgres'; then
    break
  fi
  sleep 1
done
docker exec -i "$db" pg_restore -U postgres -d postgres --single-transaction --no-owner --no-privileges
docker exec -i "$db" psql -X -U postgres -v ON_ERROR_STOP=1 -v expected="$revision" <<'SQL'
BEGIN READ ONLY;
SELECT set_config('restore.expected', :'expected', true);
DO $$
BEGIN
  IF (SELECT count(*) <> 1 OR min(version_num) <> current_setting('restore.expected')
      FROM alembic_version) THEN
    RAISE EXCEPTION 'Unexpected schema revision';
  END IF;
END $$;
SELECT (SELECT count(*) FROM paper_trading_accounts) AS accounts,
       (SELECT count(*) FROM paper_positions) AS positions,
       (SELECT count(*) FROM paper_copy_fills) AS decisions,
       (SELECT count(*) FROM wallet_fills) AS source_fills,
       (SELECT max(received_at) FROM wallet_fills) AS latest_receipt;
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM paper_cash_epochs e
    LEFT JOIN (SELECT account_id, epoch, sum(amount_usd) AS total FROM paper_cash_events
               GROUP BY account_id, epoch) t USING (account_id, epoch)
    WHERE e.cash_usd IS DISTINCT FROM t.total
  ) OR EXISTS (
    SELECT 1 FROM paper_trading_accounts a
    LEFT JOIN paper_cash_epochs e ON (e.account_id, e.epoch) = (a.account_id, a.balance_epoch)
    WHERE e.cash_usd IS NULL OR abs(a.cash_balance_usd - e.cash_usd) > 0.01
  ) THEN
    RAISE EXCEPTION 'Paper ledger mismatch';
  END IF;
END $$;
SELECT count(*) AS visible_accounts, sum(equity_usd) AS paper_equity
FROM paper_trading_accounts WHERE archived_at IS NULL;
ROLLBACK;
SQL
echo "Restore and read-only checks completed in $((SECONDS - started)) seconds."

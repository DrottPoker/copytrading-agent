"""Preserve paper identities and journal movements without balancing historical drift."""

from alembic import op

revision = "e51f8c3a6021"
down_revision = "d4e6f8a0b2c3"

CHILDREN = (
    "paper_copy_allocations",
    "paper_positions",
    "paper_copy_fills",
    "paper_funding_payments",
)


def upgrade() -> None:
    op.execute("""
        ALTER TABLE paper_trading_accounts
        ADD COLUMN account_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
        ADD COLUMN balance_epoch bigint NOT NULL DEFAULT 1,
        ADD COLUMN archived_at timestamptz,
        ADD COLUMN ledger_blocked_at timestamptz
    """)
    op.execute("""
        CREATE TABLE paper_quarantine (
            account_key text NOT NULL, relation text NOT NULL, record_id text NOT NULL,
            original jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (account_key, relation, record_id)
        )
    """)
    for table in CHILDREN:
        # Keep the original row verbatim, outside all active read paths.
        op.execute(f"""
            WITH unmatched AS (
                DELETE FROM {table} AS child
                WHERE NOT EXISTS (SELECT FROM paper_trading_accounts a
                                  WHERE a.key = child.account_key)
                RETURNING *
            )
            INSERT INTO paper_quarantine (account_key, relation, record_id, original)
            SELECT account_key, '{table}', id::text, to_jsonb(unmatched) FROM unmatched
        """)
        op.create_foreign_key(
            f"fk_{table}_account",
            table,
            "paper_trading_accounts",
            ["account_key"],
            ["key"],
            deferrable=True,
            initially="DEFERRED",
        )
    op.execute("""
        INSERT INTO paper_quarantine (account_key, relation, record_id, original)
        SELECT key, 'trading_accounts', key, to_jsonb(t) FROM trading_accounts t
        WHERE account_type = 'paper' AND NOT EXISTS
            (SELECT FROM paper_trading_accounts a WHERE a.key = t.key)
    """)
    op.execute("""
        UPDATE trading_accounts SET archived_at = coalesce(archived_at, now()), status = 'disabled'
        WHERE account_type = 'paper' AND key IN
            (SELECT account_key FROM paper_quarantine WHERE relation = 'trading_accounts')
    """)
    op.execute("""
        CREATE TABLE paper_cash_epochs (
            account_id uuid NOT NULL REFERENCES paper_trading_accounts(account_id),
            epoch bigint NOT NULL, cash_usd numeric NOT NULL DEFAULT 0,
            created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (account_id, epoch)
        )
    """)
    op.execute("""
        CREATE TABLE paper_cash_events (
            account_id uuid NOT NULL, epoch bigint NOT NULL, event_key text NOT NULL,
            kind text NOT NULL CHECK (kind IN
                ('opening','realized','fee','funding','external','adjustment')),
            amount_usd numeric NOT NULL, reason text,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (account_id, epoch, event_key, kind),
            FOREIGN KEY (account_id, epoch) REFERENCES paper_cash_epochs(account_id, epoch),
            CHECK (kind NOT IN ('external','adjustment') OR length(trim(coalesce(reason,''))) > 0),
            CHECK ((kind = 'opening') = (event_key = 'opening'))
        )
    """)
    op.execute("""
        INSERT INTO paper_cash_epochs (account_id, epoch, created_at)
        SELECT account_id, balance_epoch, coalesce(balance_reset_at, created_at)
        FROM paper_trading_accounts
    """)
    op.execute("""
        INSERT INTO paper_cash_events (account_id,epoch,event_key,kind,amount_usd,created_at)
        SELECT account_id,balance_epoch,'opening','opening',starting_balance_usd,
               coalesce(balance_reset_at, created_at) FROM paper_trading_accounts
        UNION ALL
        SELECT a.account_id,a.balance_epoch,'fill:' || f.id,v.kind,v.amount,f.created_at
        FROM paper_copy_fills f JOIN paper_trading_accounts a ON a.key = f.account_key
        CROSS JOIN LATERAL
          (VALUES ('fee',-f.fee_usd),('realized',f.realized_pnl_usd)) v(kind,amount)
        WHERE f.action <> 'skip' AND v.amount <> 0
          AND f.created_at >= coalesce(a.balance_reset_at, a.created_at)
        UNION ALL
        SELECT a.account_id,a.balance_epoch,'funding:' || f.id,'funding',f.amount_usd,f.created_at
        FROM paper_funding_payments f JOIN paper_trading_accounts a ON a.key = f.account_key
        WHERE f.created_at >= coalesce(a.balance_reset_at, a.created_at)
    """)
    op.execute("""
        UPDATE paper_cash_epochs e SET cash_usd = totals.cash
        FROM (SELECT account_id,epoch,sum(amount_usd) cash FROM paper_cash_events
              GROUP BY account_id, epoch) totals
        WHERE (e.account_id,e.epoch) = (totals.account_id,totals.epoch)
    """)
    op.execute("""
        CREATE FUNCTION paper_project_cash() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'Paper events are immutable'; END IF;
            UPDATE paper_cash_epochs SET cash_usd = cash_usd + NEW.amount_usd
              WHERE account_id = NEW.account_id AND epoch = NEW.epoch;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER paper_cash_projection AFTER INSERT OR UPDATE OR DELETE
        ON paper_cash_events FOR EACH ROW EXECUTE FUNCTION paper_project_cash()
    """)
    op.execute("""
        CREATE FUNCTION paper_open_epoch() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF (NEW.key,NEW.account_id) IS DISTINCT FROM (OLD.key,OLD.account_id)
                    OR OLD.archived_at IS NOT NULL THEN
                    RAISE EXCEPTION 'Paper identity is immutable';
                END IF;
                IF NEW.balance_reset_at IS NOT DISTINCT FROM OLD.balance_reset_at THEN
                    IF NEW.balance_epoch <> OLD.balance_epoch THEN
                        RAISE EXCEPTION 'Epoch change without reset';
                    END IF;
                    RETURN NEW;
                END IF;
                IF NEW.balance_epoch <> OLD.balance_epoch + 1 OR NEW.enabled OR
                   EXISTS (SELECT FROM paper_positions WHERE account_key = NEW.key) THEN
                    RAISE EXCEPTION 'Invalid paper reset';
                END IF;
            ELSIF EXISTS (SELECT FROM paper_quarantine WHERE account_key = NEW.key) THEN
                RAISE EXCEPTION 'Reserved paper identity';
            END IF;
            INSERT INTO paper_cash_epochs (account_id,epoch)
            VALUES (NEW.account_id,NEW.balance_epoch);
            INSERT INTO paper_cash_events (account_id,epoch,event_key,kind,amount_usd)
            VALUES (NEW.account_id,NEW.balance_epoch,'opening','opening',NEW.starting_balance_usd);
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER paper_epoch AFTER INSERT OR UPDATE ON paper_trading_accounts
        FOR EACH ROW EXECUTE FUNCTION paper_open_epoch()
    """)
    op.execute("""
        CREATE FUNCTION paper_journal_movement() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE owner_id uuid; current_epoch bigint;
        BEGIN
            SELECT account_id,balance_epoch INTO STRICT owner_id,current_epoch
            FROM paper_trading_accounts WHERE key = NEW.account_key AND archived_at IS NULL
            FOR UPDATE;
            IF TG_TABLE_NAME = 'paper_funding_payments' THEN
                INSERT INTO paper_cash_events (account_id,epoch,event_key,kind,amount_usd)
                VALUES (owner_id,current_epoch,'funding:' || NEW.id,'funding',NEW.amount_usd);
            ELSE
                INSERT INTO paper_cash_events (account_id,epoch,event_key,kind,amount_usd)
                SELECT owner_id,current_epoch,'fill:' || NEW.id,kind,amount
                FROM (VALUES ('fee',-NEW.fee_usd),('realized',NEW.realized_pnl_usd)) v(kind,amount)
                WHERE amount <> 0;
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER paper_fill_cash AFTER INSERT ON paper_copy_fills
        FOR EACH ROW WHEN (NEW.action <> 'skip') EXECUTE FUNCTION paper_journal_movement()
    """)
    op.execute("""
        CREATE TRIGGER paper_funding_cash AFTER INSERT ON paper_funding_payments
        FOR EACH ROW EXECUTE FUNCTION paper_journal_movement()
    """)


def downgrade() -> None:
    # Old code can reuse identities and open archived accounts. Refuse a lossy rollback.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM paper_trading_accounts)
                OR EXISTS (SELECT FROM paper_quarantine) THEN
                RAISE EXCEPTION 'Restore the pre-upgrade backup to preserve paper history';
            END IF;
        END $$
    """)
    for function in ("paper_journal_movement", "paper_open_epoch", "paper_project_cash"):
        op.execute(f"DROP FUNCTION {function}() CASCADE")
    for table in ("paper_cash_events", "paper_cash_epochs", "paper_quarantine"):
        op.drop_table(table)
    for table in CHILDREN:
        op.drop_constraint(f"fk_{table}_account", table)
    for column in ("ledger_blocked_at", "archived_at", "balance_epoch", "account_id"):
        op.drop_column("paper_trading_accounts", column)

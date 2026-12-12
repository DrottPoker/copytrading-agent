"""Record independent marks and freeze inventory at crossed funding boundaries."""

from alembic import op

revision = "2b7ec0908c11"
down_revision = "0a37ef51cd24"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE paper_trading_accounts
        ADD COLUMN valuation_issue text,
        ADD COLUMN valuation_issue_since timestamptz,
        ADD COLUMN last_marked_equity_usd numeric,
        ADD COLUMN last_marked_at timestamptz
    """)
    op.execute("""
        CREATE TABLE paper_risk_quotes (
            coin text PRIMARY KEY, dex text NOT NULL, asset_id integer,
            collateral_token integer, mid numeric, mark numeric, oracle numeric,
            funding_rate numeric, source_at timestamptz, received_at timestamptz NOT NULL,
            tiers jsonb NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE paper_funding_hours (
            coin text, boundary timestamptz, oracle numeric CHECK (oracle>0),
            observed_at timestamptz, rate numeric, checked_at timestamptz,
            PRIMARY KEY (coin,boundary)
        )
    """)
    op.execute("""
        CREATE TABLE paper_funding_exposures (
            position_id uuid, boundary timestamptz, account_key text NOT NULL
                REFERENCES paper_trading_accounts(key),
            epoch bigint NOT NULL, source_wallet text NOT NULL, coin text NOT NULL,
            side text NOT NULL, size numeric NOT NULL CHECK (size>0),
            retained_fraction numeric NOT NULL DEFAULT 1 CHECK (retained_fraction BETWEEN 0 AND 1),
            status text NOT NULL DEFAULT 'captured'
                CHECK (status IN ('captured','pending','settled','disabled','superseded')),
            PRIMARY KEY (position_id,boundary)
        )
    """)
    op.execute("""
        CREATE INDEX ix_paper_due_market ON paper_funding_exposures (coin,boundary)
        WHERE status IN ('pending','captured')
    """)
    # Start at deployment. Existing inventory cannot prove earlier boundary sizes.
    op.execute("""
        ALTER TABLE paper_positions ADD COLUMN funding_through timestamptz
        NOT NULL DEFAULT clock_timestamp(),
        ADD COLUMN released_funding_usd numeric NOT NULL DEFAULT 0
    """)
    op.execute("""
        CREATE FUNCTION paper_freeze_hours() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE cutoff timestamptz := clock_timestamp();
        BEGIN
            IF TG_OP='UPDATE' AND NEW.size=OLD.size THEN
                cutoff := least(cutoff,NEW.funding_through);
            END IF;
            IF cutoff >= date_trunc('hour',OLD.funding_through,'UTC') + interval '1 hour' THEN
                INSERT INTO paper_funding_exposures
                    (position_id,boundary,account_key,epoch,source_wallet,coin,side,size)
                SELECT OLD.id,h,OLD.account_key,a.balance_epoch,OLD.source_wallet,
                       OLD.coin,OLD.side,OLD.size
                FROM paper_trading_accounts a CROSS JOIN generate_series(
                    date_trunc('hour',OLD.funding_through,'UTC') + interval '1 hour',
                    cutoff,interval '1 hour') h
                WHERE a.key=OLD.account_key;
            END IF;
            IF TG_OP='DELETE' THEN RETURN OLD; END IF;
            IF NEW.size < OLD.size THEN
                UPDATE paper_funding_exposures
                SET retained_fraction=retained_fraction*NEW.size/OLD.size
                WHERE position_id=OLD.id AND status IN ('captured','pending');
            END IF;
            NEW.funding_through := greatest(OLD.funding_through,cutoff);
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER paper_freeze_funding BEFORE UPDATE OF size,funding_through OR DELETE
        ON paper_positions FOR EACH ROW EXECUTE FUNCTION paper_freeze_hours()
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM paper_funding_exposures
                     WHERE status IN ('pending','captured')) THEN
              RAISE EXCEPTION 'Pending funding requires a backup restore';
          END IF;
        END $$
    """)
    op.execute("DROP TRIGGER paper_freeze_funding ON paper_positions")
    op.execute("DROP FUNCTION paper_freeze_hours()")
    op.drop_column("paper_positions", "released_funding_usd")
    op.drop_column("paper_positions", "funding_through")
    op.drop_table("paper_funding_exposures")
    op.drop_table("paper_funding_hours")
    op.drop_table("paper_risk_quotes")
    for field in (
        "valuation_issue",
        "valuation_issue_since",
        "last_marked_equity_usd",
        "last_marked_at",
    ):
        op.drop_column("paper_trading_accounts", field)

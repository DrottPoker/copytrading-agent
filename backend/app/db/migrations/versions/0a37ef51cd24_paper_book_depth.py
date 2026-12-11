"""Persist the remaining simulated book and outstanding reduce-only quantities."""

from alembic import op

revision = "0a37ef51cd24"
down_revision = "f62a8c4de013"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE paper_book_depth (
            account_key text REFERENCES paper_trading_accounts(key),
            coin text NOT NULL,
            exchange_ms bigint, received_at timestamptz,
            bids jsonb NOT NULL DEFAULT '[]', asks jsonb NOT NULL DEFAULT '[]',
            depleted_orders bigint NOT NULL DEFAULT 0,
            unpriced_since timestamptz, unpriced_ms bigint NOT NULL DEFAULT 0,
            PRIMARY KEY (account_key, coin)
        )
    """)
    op.execute("""
        ALTER TABLE paper_copy_fills
        ADD COLUMN retry_size numeric CHECK (retry_size > 0),
        ADD COLUMN retry_attempted_at timestamptz
    """)
    op.execute("""
        ALTER TABLE paper_positions ADD COLUMN manual_close_requested_at timestamptz
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM paper_copy_fills
                       WHERE retry_size IS NOT NULL AND retry_position_id IS NOT NULL)
               OR EXISTS (SELECT FROM paper_positions WHERE manual_close_requested_at IS NOT NULL)
            THEN RAISE EXCEPTION 'Outstanding paper exits require a backup restore';
            END IF;
        END $$
    """)
    op.drop_column("paper_positions", "manual_close_requested_at")
    op.drop_column("paper_copy_fills", "retry_attempted_at")
    op.drop_column("paper_copy_fills", "retry_size")
    op.drop_table("paper_book_depth")

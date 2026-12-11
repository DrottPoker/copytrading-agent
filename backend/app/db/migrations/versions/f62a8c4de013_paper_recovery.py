"""Persist paper replay windows, ingestion revisions and position-bound exit retries."""

from alembic import op

revision = "f62a8c4de013"
down_revision = "e51f8c3a6021"


def upgrade() -> None:
    # Keep the existing wallet history in place. Its initial revision is zero.
    op.execute("""
        CREATE TABLE paper_fill_changes (
            fill_id uuid PRIMARY KEY REFERENCES wallet_fills(id) ON DELETE CASCADE,
            source_wallet text NOT NULL, revision bigserial NOT NULL
        )
    """)
    op.create_index("ix_paper_change_revision", "paper_fill_changes", ["source_wallet", "revision"])
    op.execute("""
        CREATE FUNCTION paper_note_fill_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock_shared(
                hashtext('paper_ingest'),hashtext(NEW.wallet_address));
            INSERT INTO paper_fill_changes(fill_id,source_wallet)
            VALUES (NEW.id,NEW.wallet_address)
            ON CONFLICT (fill_id) DO UPDATE SET revision=excluded.revision,
                                                source_wallet=excluded.source_wallet;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER paper_ingest AFTER INSERT OR UPDATE OF wallet_address, external_fill_id,
            timestamp_ms, source_timestamp_ms, coin, side, size, price, notional_usd, raw_json
        ON wallet_fills FOR EACH ROW EXECUTE FUNCTION paper_note_fill_change()
    """)
    op.execute("""
        CREATE TABLE paper_recovery_cursors (
            source_wallet text PRIMARY KEY, completed bigint NOT NULL DEFAULT -1,
            window_start_ms bigint NOT NULL DEFAULT 0,
            high_water bigint, after_key jsonb, pending jsonb, generation bigint NOT NULL DEFAULT 0,
            last_attempt_at timestamptz, last_progress_at timestamptz, pending_since timestamptz,
            discovered bigint NOT NULL DEFAULT 0, duplicates bigint NOT NULL DEFAULT 0,
            stalled_passes bigint NOT NULL DEFAULT 0
        )
    """)
    op.execute("""
        ALTER TABLE paper_copy_fills
        ADD COLUMN balance_epoch bigint,
        ADD COLUMN activation_at timestamptz,
        ADD COLUMN retry_started_at timestamptz,
        ADD COLUMN retry_position_id uuid REFERENCES paper_positions(id) ON DELETE SET NULL
    """)
    op.execute("""
        CREATE INDEX ix_paper_retry_position ON paper_copy_fills (retry_position_id)
        WHERE retry_position_id IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX ix_paper_retry_source ON paper_copy_fills (source_wallet,created_at,id)
        WHERE retry_position_id IS NOT NULL
    """)
    op.execute("""
        UPDATE paper_copy_fills f SET retry_position_id=p.id,retry_started_at=f.created_at
        FROM paper_positions p WHERE f.action='skip' AND f.planned_action IN ('close','flip_close')
        AND f.skipped_reason IN ('execution_price_unavailable','paper_ioc_unfilled',
           'source_account_state_missing','source_account_state_fetch_failed',
           'source_account_margin_summary_missing','source_account_mode_unavailable',
           'source_perp_equity_missing','source_perp_equity_zero','source_unified_equity_unavailable')
        AND f.account_key=p.account_key AND f.source_wallet=p.source_wallet
        AND f.coin=p.coin AND f.side=p.side AND f.filled_at>=p.opened_at
        AND f.raw_payload->'sourceFill'->>'externalFillId' = f.source_fill_id
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM paper_recovery_cursors WHERE pending IS NOT NULL)
               OR EXISTS (SELECT FROM paper_copy_fills WHERE retry_position_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Pending recovery work requires a backup restore';
            END IF;
        END $$
    """)
    op.execute("DROP TRIGGER paper_ingest ON wallet_fills")
    op.execute("DROP FUNCTION paper_note_fill_change()")
    op.drop_table("paper_fill_changes")
    op.drop_table("paper_recovery_cursors")
    for column in ("retry_position_id", "retry_started_at", "activation_at", "balance_epoch"):
        op.drop_column("paper_copy_fills", column)

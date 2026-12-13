"""Keep policy boundaries, sampled portfolio evidence and order attempt clocks."""

from alembic import op

revision = "925c2f71d848"
down_revision = "87b429e6a10c"


def upgrade() -> None:
    op.execute("ALTER TABLE trading_order_dispatches ADD COLUMN execution_trace jsonb")
    op.execute("ALTER TABLE paper_positions ADD COLUMN origin_policy text")
    op.execute("ALTER TABLE paper_positions ADD COLUMN simulated_open_at timestamptz")
    op.execute("""CREATE TABLE paper_execution_events(
        id bigserial PRIMARY KEY,account_key text NOT NULL,balance_epoch bigint NOT NULL,
        observed_at timestamptz NOT NULL DEFAULT clock_timestamp(), data jsonb NOT NULL)""")
    op.execute("""CREATE INDEX ix_paper_execution_epoch
        ON paper_execution_events(account_key,balance_epoch,id)""")
    op.execute("""CREATE TRIGGER immutable_events BEFORE UPDATE OR DELETE
        ON paper_execution_events FOR EACH STATEMENT
        EXECUTE FUNCTION reject_decision_history_change()""")
    op.execute("""CREATE FUNCTION append_execution_event() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO paper_execution_events(account_key,balance_epoch,data)
        VALUES(NEW.account_key, NEW.balance_epoch, jsonb_build_object(
            'id',NEW.id,'source',NEW.source_wallet,'sourceId',NEW.source_fill_id,
            'coin',NEW.coin,'side',NEW.side,'action',NEW.action,'plan',NEW.planned_action,
            'reason',NEW.skipped_reason,'size',NEW.size::text,'price',NEW.price::text,
            'sourcePrice',NEW.source_price::text,'notional',NEW.notional_usd::text,
            'fee',NEW.fee_usd::text,'realized',NEW.realized_pnl_usd::text,
            'leverage',NEW.leverage::text,'policy',NEW.policy_fingerprint,
            'research',NEW.raw_payload->'research',
            'trace',NEW.raw_payload->'trace','opening',NEW.raw_payload->'opening',
            'start',NEW.raw_payload->'sourceStart','closeRatio',NEW.raw_payload->'sourceCloseRatio',
            'request',NEW.raw_payload->'requestedSize','book',NEW.raw_payload->'depth',
            'execution',NEW.raw_payload->'execution','originPolicy',NEW.raw_payload->'originPolicy'
        ));
        RETURN NEW;
    END; $$""")
    op.execute("""CREATE TRIGGER record_paper_execution AFTER INSERT ON paper_copy_fills
        FOR EACH ROW WHEN (NEW.balance_epoch IS NOT NULL)
        EXECUTE FUNCTION append_execution_event()""")
    op.execute("""CREATE TABLE paper_attribution_points (
      id bigserial PRIMARY KEY,account_key text NOT NULL,balance_epoch bigint NOT NULL,
      observed_at timestamptz NOT NULL,policy text,boundary boolean NOT NULL,state jsonb NOT NULL
    )""")
    op.execute("""CREATE INDEX ix_paper_attribution_epoch
        ON paper_attribution_points(account_key,balance_epoch,observed_at,id)""")
    op.execute("""CREATE TRIGGER immutable_points BEFORE UPDATE OR DELETE
        ON paper_attribution_points FOR EACH STATEMENT
        EXECUTE FUNCTION reject_decision_history_change()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER record_paper_execution ON paper_copy_fills")
    op.execute("DROP FUNCTION append_execution_event()")
    op.drop_table("paper_execution_events")
    op.drop_column("paper_positions", "simulated_open_at")
    op.drop_table("paper_attribution_points")
    op.drop_column("paper_positions", "origin_policy")
    op.drop_column("trading_order_dispatches", "execution_trace")

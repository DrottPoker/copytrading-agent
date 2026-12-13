"""Preserve scoring generations and allocation observations without historical backfill."""

from alembic import op

revision = "87b429e6a10c"
down_revision = "15cf8e710da2"


def upgrade() -> None:
    op.execute("""CREATE TABLE score_runs (
        id uuid PRIMARY KEY, operation_id text NOT NULL, cutoff_at timestamptz NOT NULL,
        completed_at timestamptz NOT NULL, policy text NOT NULL, inputs jsonb NOT NULL,
        CHECK (completed_at >= cutoff_at))""")
    op.execute("CREATE INDEX ix_score_runs_completed ON score_runs(completed_at,id)")
    op.execute("""CREATE TABLE score_run_members (
        run_id uuid REFERENCES score_runs(id), wallet_address text,
        score numeric, pool_rank integer, admission text NOT NULL,
        inputs jsonb NOT NULL, PRIMARY KEY(run_id,wallet_address))""")
    op.execute(
        "CREATE INDEX ix_score_run_members_wallet ON score_run_members(wallet_address,run_id)"
    )
    op.execute("CREATE INDEX ix_score_run_members_rank ON score_run_members(run_id,pool_rank)")
    op.execute("ALTER TABLE wallet_scores ADD COLUMN history_run_id uuid REFERENCES score_runs(id)")
    op.execute("""CREATE TABLE selection_frames (
        id bigserial PRIMARY KEY, effective_at timestamptz NOT NULL,
        observed_at timestamptz NOT NULL,
        fingerprint text NOT NULL, state jsonb NOT NULL, CHECK (observed_at >= effective_at))""")
    op.execute("CREATE INDEX ix_selection_frames_observed ON selection_frames(observed_at,id)")
    op.execute("""CREATE FUNCTION reject_decision_history_change() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'Decision history is append-only'; END; $$""")
    for table in ("score_runs", "score_run_members", "selection_frames"):
        op.execute(f"""CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION reject_decision_history_change()""")


def downgrade() -> None:
    op.drop_column("wallet_scores", "history_run_id")
    for table in ("selection_frames", "score_run_members", "score_runs"):
        op.drop_table(table)
    op.execute("DROP FUNCTION reject_decision_history_change()")

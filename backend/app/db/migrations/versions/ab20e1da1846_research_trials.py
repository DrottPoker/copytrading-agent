"""Persist one active protocol, its progress and immutable weekly observations."""

from alembic import op

revision = "ab20e1da1846"
down_revision = "925c2f71d848"


def upgrade() -> None:
    op.execute("""CREATE TABLE research_trials(
        id uuid PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(), status text NOT NULL,
        protocol jsonb NOT NULL, fingerprint text NOT NULL,
        progress jsonb NOT NULL, result jsonb)""")
    op.execute("""CREATE UNIQUE INDEX uq_one_running_trial
        ON research_trials(status) WHERE status = 'running'""")
    op.execute("""CREATE TABLE research_records(
        trial_id uuid NOT NULL REFERENCES research_trials(id),
        week integer NOT NULL, sequence integer NOT NULL, payload jsonb NOT NULL,
        fingerprint text NOT NULL, PRIMARY KEY(trial_id, week, sequence))""")
    op.execute("""CREATE TRIGGER immutable_observations BEFORE UPDATE OR DELETE
        ON research_records FOR EACH STATEMENT EXECUTE FUNCTION reject_decision_history_change()""")
    op.execute("""CREATE TRIGGER immutable_protocol BEFORE UPDATE OF protocol, fingerprint OR DELETE
        ON research_trials FOR EACH STATEMENT EXECUTE FUNCTION reject_decision_history_change()""")


def downgrade() -> None:
    op.execute("DROP TABLE research_records")
    op.execute("DROP TABLE research_trials")

"""enable query statistics with pg_stat_statements

Revision ID: b3c5d7e9f1a2
Revises: a2b4c6d8e0f1
Create Date: 2026-12-05 10:30:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b3c5d7e9f1a2"
down_revision: str | None = "a2b4c6d8e0f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The statistics are a diagnostic aid. A database that does not ship the
    # extension, or a role that may not create it, must still migrate.
    op.execute(
        """
        do $$
        begin
          create extension if not exists pg_stat_statements;
        exception
          when insufficient_privilege or undefined_file or feature_not_supported then
            raise notice 'pg_stat_statements was not enabled: %', sqlerrm;
        end
        $$
        """
    )


def downgrade() -> None:
    op.execute("drop extension if exists pg_stat_statements")

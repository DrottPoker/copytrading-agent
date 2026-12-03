"""let a paper account run experiment copy rules

Revision ID: e6a8c0d2f4b5
Revises: d5f7a9c1e3b4
Create Date: 2026-12-04 01:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e6a8c0d2f4b5"
down_revision: str | None = "d5f7a9c1e3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Null keeps every existing account on the live rules.
    op.add_column(
        "paper_trading_accounts",
        sa.Column("experiment_rules", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "paper_positions",
        sa.Column(
            "joined_preexisting",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "paper_positions",
        sa.Column("source_retained_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("paper_positions", "source_retained_at")
    op.drop_column("paper_positions", "joined_preexisting")
    op.drop_column("paper_trading_accounts", "experiment_rules")

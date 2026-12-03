"""record when a paper account was last started

Revision ID: f1c3e5a7b9d2
Revises: e6a8c0d2f4b5
Create Date: 2026-12-04 02:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f1c3e5a7b9d2"
down_revision: str | None = "e6a8c0d2f4b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "paper_trading_accounts",
        sa.Column(
            "copy_started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    # An existing account has decided every fill it saw, so its start may lie
    # as far back as its creation or its last balance reset.
    op.execute(
        """
        update paper_trading_accounts
        set copy_started_at = coalesce(balance_reset_at, created_at)
        """
    )


def downgrade() -> None:
    op.drop_column("paper_trading_accounts", "copy_started_at")

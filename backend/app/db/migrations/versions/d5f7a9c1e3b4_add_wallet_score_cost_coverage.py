"""store how far each wallet's realized edge covers the cost of copying it

Revision ID: d5f7a9c1e3b4
Revises: c4e6a8b0d2f3
Create Date: 2026-12-03 23:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d5f7a9c1e3b4"
down_revision: str | None = "c4e6a8b0d2f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Gross realized PnL over the modeled cost of copying the same trades. Rows
    # stay null until the next scoring run writes them.
    op.add_column("wallet_scores", sa.Column("cost_coverage_ratio", sa.Numeric(), nullable=True))


def downgrade() -> None:
    op.drop_column("wallet_scores", "cost_coverage_ratio")

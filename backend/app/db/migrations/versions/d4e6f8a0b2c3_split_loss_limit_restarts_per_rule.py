"""split the loss limit restart per rule

Revision ID: d4e6f8a0b2c3
Revises: c1d3e5f7a9b2
Create Date: 2026-12-05 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e6f8a0b2c3"
down_revision: str | None = "c1d3e5f7a9b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("trading_accounts", "paper_trading_accounts")
RULE_COLUMNS = ("daily_loss_reset_at", "weekly_loss_reset_at", "drawdown_reset_at")


def upgrade() -> None:
    # One restart for all limits let a start after a 24 hour loss also restart
    # the 7 day window and the drawdown peak. Each rule now has its own restart.
    # An earlier restart applied to every rule, so it is copied to all three.
    for table in TABLES:
        for column in RULE_COLUMNS:
            op.add_column(table, sa.Column(column, sa.DateTime(timezone=True), nullable=True))
        assignments = ", ".join(f"{column} = loss_limits_reset_at" for column in RULE_COLUMNS)
        op.execute(f"update {table} set {assignments} where loss_limits_reset_at is not null")
        op.drop_column(table, "loss_limits_reset_at")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.add_column(
            table,
            sa.Column("loss_limits_reset_at", sa.DateTime(timezone=True), nullable=True),
        )
        # The latest restart is the one every limit has measured from at least.
        op.execute(
            f"update {table} set loss_limits_reset_at = "
            "greatest(daily_loss_reset_at, weekly_loss_reset_at, drawdown_reset_at)"
        )
        for column in reversed(RULE_COLUMNS):
            op.drop_column(table, column)

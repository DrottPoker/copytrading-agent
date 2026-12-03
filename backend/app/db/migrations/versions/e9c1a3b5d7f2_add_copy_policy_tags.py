"""tag paper accounts and fills with the app version and copy policy

Revision ID: e9c1a3b5d7f2
Revises: d2a4c6e8f0b3
Create Date: 2026-12-03 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e9c1a3b5d7f2"
down_revision: str | None = "d2a4c6e8f0b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Paper results are only comparable under one copy policy, so every paper
    # decision records the policy fingerprint and the app version behind it.
    op.create_table(
        "copy_policies",
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("engine_version", sa.Text(), nullable=False),
        sa.Column("settings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("first_app_version", sa.Text(), nullable=False),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("fingerprint"),
    )
    for table in ("paper_trading_accounts", "paper_copy_fills"):
        op.add_column(table, sa.Column("app_version", sa.Text(), nullable=True))
        op.add_column(table, sa.Column("policy_fingerprint", sa.Text(), nullable=True))
    op.add_column(
        "paper_trading_accounts",
        sa.Column("policy_started_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("paper_trading_accounts", "policy_started_at")
    for table in ("paper_copy_fills", "paper_trading_accounts"):
        op.drop_column(table, "policy_fingerprint")
        op.drop_column(table, "app_version")
    op.drop_table("copy_policies")

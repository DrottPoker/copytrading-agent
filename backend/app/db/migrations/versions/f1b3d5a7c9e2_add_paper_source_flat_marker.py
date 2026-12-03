"""mark when paper recovery first saw a source flat

Revision ID: f1b3d5a7c9e2
Revises: e9c1a3b5d7f2
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f1b3d5a7c9e2"
down_revision: str | None = "e9c1a3b5d7f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Paper recovery closes a copy only after its source stayed flat for the
    # same grace period live waits, so it keeps when it first saw the source flat.
    op.add_column(
        "paper_positions",
        sa.Column("source_flat_observed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("paper_positions", "source_flat_observed_at")

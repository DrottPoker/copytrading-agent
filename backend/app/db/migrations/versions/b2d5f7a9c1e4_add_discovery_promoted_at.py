"""Store when a discovery candidate was admitted to the wallet pool.

last_backfilled_at is the end of the fetched fill window, which can lie well
before the admission.
"""

import sqlalchemy as sa
from alembic import op

revision = "b2d5f7a9c1e4"
down_revision = "7c1d94e5a3f8"


def upgrade() -> None:
    op.add_column(
        "discovery_wallet_candidates",
        sa.Column("promoted_at", sa.DateTime(timezone=True), nullable=True),
    )
    # The promotion is the last change to a candidate, so it set updated_at.
    op.execute(
        "update discovery_wallet_candidates set promoted_at = updated_at where status = 'promoted'"
    )


def downgrade() -> None:
    op.drop_column("discovery_wallet_candidates", "promoted_at")

"""Store how long each scored wallet typically holds a position."""

import sqlalchemy as sa
from alembic import op

revision = "7c1d94e5a3f8"
down_revision = "4f0e2c167ba9"


def upgrade() -> None:
    op.add_column("wallet_scores", sa.Column("typical_hold_hours", sa.Numeric(), nullable=True))


def downgrade() -> None:
    op.drop_column("wallet_scores", "typical_hold_hours")

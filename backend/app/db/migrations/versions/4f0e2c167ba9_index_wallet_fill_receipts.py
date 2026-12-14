"""Find the most recently received wallet fill without scanning the history."""

from alembic import op

revision = "4f0e2c167ba9"
down_revision = "ab20e1da1846"


def upgrade() -> None:
    op.create_index("ix_wallet_fills_received_at", "wallet_fills", ["received_at"])


def downgrade() -> None:
    op.drop_index("ix_wallet_fills_received_at", table_name="wallet_fills")

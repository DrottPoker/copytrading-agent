"""drop two partial wallet fill indexes that the plain wallet and time index covers

Revision ID: a2b4c6d8e0f1
Revises: f1c3e5a7b9d2
Create Date: 2026-12-05 10:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a2b4c6d8e0f1"
down_revision: str | None = "f1c3e5a7b9d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Both conditions hold for more than 99% of the fills, so each index was a
    # second and third copy of ix_wallet_fills_wallet_timestamp, at 1.1 GB.
    with op.get_context().autocommit_block():
        op.execute("drop index concurrently if exists ix_wallet_fills_source_trade_order")
        op.execute(
            "drop index concurrently if exists ix_wallet_fills_nonliquidation_wallet_timestamp"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "create index concurrently if not exists "
            "ix_wallet_fills_nonliquidation_wallet_timestamp "
            "on wallet_fills (wallet_address, timestamp_ms) "
            "where not (raw_json ? 'liquidation')"
        )
        op.execute(
            "create index concurrently if not exists "
            "ix_wallet_fills_source_trade_order "
            "on wallet_fills (wallet_address, timestamp_ms, external_fill_id) "
            "where (raw_json->>'dir') in ("
            "'Open Long', 'Close Long', 'Open Short', 'Close Short', "
            "'Long > Short', 'Short > Long'"
            ")"
        )

"""record long and short exposure and the BTC price with each paper equity snapshot

Revision ID: c4e6a8b0d2f3
Revises: b2d4f6a8c0e1
Create Date: 2026-12-03 21:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4e6a8b0d2f3"
down_revision: str | None = "b2d4f6a8c0e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "paper_account_equity_snapshots"
EXPOSURE_CHECK = (
    "(long_notional_usd is null or long_notional_usd >= 0) "
    "and (short_notional_usd is null or short_notional_usd >= 0)"
)
BTC_PRICE_CHECK = "btc_price is null or btc_price > 0"


def upgrade() -> None:
    # Net exposure over time, next to BTC over the same time, is read from the
    # equity snapshots. Earlier snapshots recorded neither and stay null.
    op.add_column(TABLE, sa.Column("long_notional_usd", sa.Numeric(), nullable=True))
    op.add_column(TABLE, sa.Column("short_notional_usd", sa.Numeric(), nullable=True))
    op.add_column(TABLE, sa.Column("btc_price", sa.Numeric(), nullable=True))
    op.create_check_constraint(
        "ck_paper_account_equity_snapshots_exposure",
        TABLE,
        EXPOSURE_CHECK,
    )
    op.create_check_constraint(
        "ck_paper_account_equity_snapshots_btc_price",
        TABLE,
        BTC_PRICE_CHECK,
    )


def downgrade() -> None:
    op.drop_constraint("ck_paper_account_equity_snapshots_btc_price", TABLE, type_="check")
    op.drop_constraint("ck_paper_account_equity_snapshots_exposure", TABLE, type_="check")
    op.drop_column(TABLE, "btc_price")
    op.drop_column(TABLE, "short_notional_usd")
    op.drop_column(TABLE, "long_notional_usd")

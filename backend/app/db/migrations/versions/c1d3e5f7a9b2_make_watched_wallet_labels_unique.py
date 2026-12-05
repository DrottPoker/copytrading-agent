"""make watched wallet labels unique

Revision ID: c1d3e5f7a9b2
Revises: b3c5d7e9f1a2
Create Date: 2026-12-05 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c1d3e5f7a9b2"
down_revision: str | None = "b3c5d7e9f1a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MAX_LABEL_LENGTH = 120


def label_with_address_tail(label: str, address: str, taken: set[str]) -> str:
    """Append ever longer tails of the address until no wallet has the label."""

    hex_digits = address.lower().removeprefix("0x")
    candidate = label
    for length in range(4, 41, 4):
        suffix = f" ({hex_digits[-length:]})"
        candidate = label[: MAX_LABEL_LENGTH - len(suffix)].rstrip() + suffix
        if candidate not in taken:
            break
    return candidate


def upgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "update watched_wallets set label = nullif(btrim(label), '') "
            "where label is not null and label <> btrim(label)"
        )
    )
    # Discovery named wallets after their source rank, which repeats between
    # runs. The oldest wallet keeps the name, later ones get an address tail.
    rows = connection.execute(
        sa.text(
            "select address, label from watched_wallets "
            "where label is not null order by created_at, address"
        )
    ).all()
    taken = {str(label) for _, label in rows}
    seen: set[str] = set()
    for address, label in rows:
        if label not in seen:
            seen.add(label)
            continue
        unique_label = label_with_address_tail(label, address, taken)
        taken.add(unique_label)
        connection.execute(
            sa.text("update watched_wallets set label = :label where address = :address"),
            {"label": unique_label, "address": address},
        )
    op.create_index("ux_watched_wallets_label", "watched_wallets", ["label"], unique=True)


def downgrade() -> None:
    # The renamed wallets keep their unique names.
    op.drop_index("ux_watched_wallets_label", table_name="watched_wallets")

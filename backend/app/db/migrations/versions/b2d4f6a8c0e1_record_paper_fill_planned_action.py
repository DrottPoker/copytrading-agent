"""record the action the copy engine planned for each paper fill

Revision ID: b2d4f6a8c0e1
Revises: f1b3d5a7c9e2
Create Date: 2026-12-03 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b2d4f6a8c0e1"
down_revision: str | None = "f1b3d5a7c9e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PLANNED_ACTION_CHECK = (
    "planned_action is null or planned_action in ('open', 'close', 'flip_close', 'flip_open')"
)

# Earlier rows get the plan the engine made from the source fill direction it
# stored, the same way `plan_source_fill` reads it: copies from their action,
# skips from the direction and, for a flip, from the part's sequence. Paper
# liquidations and directions the engine could not plan stay null.
BACKFILL_PLANNED_ACTION_SQL = """
update paper_copy_fills
set planned_action = case
    when action in ('open', 'add') then 'open'
    when action in ('reduce', 'close') then 'close'
    when action in ('flip_close', 'flip_open') then action
    when raw_payload #>> '{sourceFill,rawJson,dir}' in ('Open Long', 'Open Short') then 'open'
    when raw_payload #>> '{sourceFill,rawJson,dir}' in ('Close Long', 'Close Short') then 'close'
    when raw_payload #>> '{sourceFill,rawJson,dir}' in ('Long > Short', 'Short > Long') then
        case when sequence_index = 1 then 'flip_open' else 'flip_close' end
    -- A liquidation or auto-deleveraging of the source is planned as a close.
    when raw_payload #>> '{sourceFill,rawJson,dir}' is not null
        and skipped_reason is distinct from 'unsupported_source_fill_direction' then 'close'
end
where action <> 'liquidation'
  and planned_action is null
"""


def upgrade() -> None:
    # Analytics count a skip as a missed entry or exit by what the engine planned,
    # which the skip row did not keep.
    op.add_column("paper_copy_fills", sa.Column("planned_action", sa.Text(), nullable=True))
    op.execute(BACKFILL_PLANNED_ACTION_SQL)
    op.create_check_constraint(
        "ck_paper_copy_fills_planned_action",
        "paper_copy_fills",
        PLANNED_ACTION_CHECK,
    )


def downgrade() -> None:
    op.drop_constraint("ck_paper_copy_fills_planned_action", "paper_copy_fills", type_="check")
    op.drop_column("paper_copy_fills", "planned_action")

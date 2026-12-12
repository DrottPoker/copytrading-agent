"""Allow one waiting experimental opening per account, source and market."""

from alembic import op

revision = "15cf8e710da2"
down_revision = "2b7ec0908c11"


def upgrade() -> None:
    op.execute("ALTER TABLE paper_copy_fills ADD COLUMN pending_entry_until timestamptz")
    op.execute("""
        CREATE UNIQUE INDEX ux_paper_pending_opening
        ON paper_copy_fills(account_key,source_wallet,coin)
        WHERE pending_entry_until IS NOT NULL
    """)


def downgrade() -> None:
    op.drop_index("ux_paper_pending_opening", table_name="paper_copy_fills")
    op.drop_column("paper_copy_fills", "pending_entry_until")

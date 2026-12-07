"""snapshots remember the schedule that took them

Revision ID: block_store_0005
Revises: block_store_0004
Create Date: 2026-12-07

NULL means a snapshot somebody took, which a schedule's retention must not delete. Until this revision a schedule only wrote a
record (`auto-snap-...`, available, no path) and took no snapshot; those records become `error`, so that nobody relies on them.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0005"
down_revision = "block_store_0004"
branch_labels = None
depends_on = None

TABLE = "block_store_snapshots"


def upgrade() -> None:
    if "schedule_id" not in {c["name"] for c in inspect(op.get_bind()).get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column("schedule_id", sa.String(), nullable=True))
    op.execute(f"UPDATE {TABLE} SET status = 'error' WHERE name LIKE 'auto-snap-%' AND status = 'available' AND (path IS NULL OR path = '')")


def downgrade() -> None:
    op.drop_column(TABLE, "schedule_id")

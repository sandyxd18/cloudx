"""snapshots remember where they stayed when their volume moved

Revision ID: block_store_0006
Revises: block_store_0005
Create Date: 2026-12-07

`kept_volume` is the name the old volume was kept under (the snapshot depends on it), `host` the storage node that holds it
(LVM). NULL in both: the snapshot is where its volume is, which is every snapshot taken before this revision.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0006"
down_revision = "block_store_0005"
branch_labels = None
depends_on = None

TABLE = "block_store_snapshots"
COLUMNS = ("host", "kept_volume")


def upgrade() -> None:
    present = {c["name"] for c in inspect(op.get_bind()).get_columns(TABLE)}
    for column in COLUMNS:
        if column not in present:
            op.add_column(TABLE, sa.Column(column, sa.String(), nullable=True))


def downgrade() -> None:
    for column in COLUMNS:
        op.drop_column(TABLE, column)

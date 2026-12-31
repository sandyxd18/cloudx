"""a volume remembers the backup it was made from

Revision ID: block_store_0013
Revises: block_store_0012
Create Date: 2026-12-31

backup_id: a backup is not deleted while a volume is being made from it. NULL for the volumes that are there already.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0013"
down_revision = "block_store_0012"
branch_labels = None
depends_on = None

TABLE, NAME = "block_store_volumes", "backup_id"


def upgrade() -> None:
    if NAME not in {c["name"] for c in inspect(op.get_bind()).get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column(NAME, sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column(NAME)

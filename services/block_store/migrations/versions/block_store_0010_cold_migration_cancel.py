"""a cold migration can be cancelled

Revision ID: block_store_0010
Revises: block_store_0009
Create Date: 2026-12-16

New volume column migration_cancel_requested_at: os-migrate_volume_cancel on a detached volume's move notes the time here,
and the worker that copies the volume reads it every few seconds and stops. Empty for every volume there is.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0010"
down_revision = "block_store_0009"
branch_labels = None
depends_on = None

VOLUMES = "block_store_volumes"
COLUMN = "migration_cancel_requested_at"


def upgrade() -> None:
    if COLUMN not in {c["name"] for c in inspect(op.get_bind()).get_columns(VOLUMES)}:
        with op.batch_alter_table(VOLUMES) as batch:
            batch.add_column(sa.Column(COLUMN, sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(VOLUMES) as batch:
        batch.drop_column(COLUMN)

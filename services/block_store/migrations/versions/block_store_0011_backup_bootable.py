"""a backup keeps whether its volume was bootable and its image

Revision ID: block_store_0011
Revises: block_store_0010
Create Date: 2026-12-17

New backup columns bootable and image_id, copied from the volume when the backup is made and given to the volume a restore
makes (restores used to come out not bootable). Backups made before stay NULL: nobody knows any more what they held, and
os-set_bootable sets the flag of what they restore.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0011"
down_revision = "block_store_0010"
branch_labels = None
depends_on = None

BACKUPS = "block_store_backups"
COLUMNS = (("bootable", sa.Boolean()), ("image_id", sa.String()))


def upgrade() -> None:
    have = {c["name"] for c in inspect(op.get_bind()).get_columns(BACKUPS)}
    missing = [(name, kind) for name, kind in COLUMNS if name not in have]
    if missing:
        with op.batch_alter_table(BACKUPS) as batch:
            for name, kind in missing:
                batch.add_column(sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(BACKUPS) as batch:
        for name, _ in reversed(COLUMNS):
            batch.drop_column(name)

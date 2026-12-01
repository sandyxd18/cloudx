"""backups remember the key-manager secret that unlocks the volume they were taken from

Revision ID: block_store_0004
Revises: block_store_0003
Create Date: 2026-12-02

NULL means the backup is of a volume that was not encrypted, which is every backup made before this revision. Only the id of
the key is stored; the passphrase stays in key-manager.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0004"
down_revision = "block_store_0003"
branch_labels = None
depends_on = None

TABLE = "block_store_backups"


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    if "encryption_key_id" not in {c["name"] for c in inspector.get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column("encryption_key_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column(TABLE, "encryption_key_id")

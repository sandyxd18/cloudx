"""volumes and snapshots remember the key-manager secret that unlocks them

Revision ID: block_store_0003
Revises: block_store_0002
Create Date: 2026-12-01

NULL means the volume is not encrypted, which is every volume created before this revision. Only the id of the key is
stored here; the passphrase stays in key-manager.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0003"
down_revision = "block_store_0002"
branch_labels = None
depends_on = None

TABLES = ("block_store_volumes", "block_store_snapshots")


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    for table in TABLES:
        if "encryption_key_id" not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("encryption_key_id", sa.String(), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "encryption_key_id")

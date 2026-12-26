"""a volume may belong to a container

Revision ID: block_store_0012
Revises: block_store_0011
Create Date: 2026-12-26

attached_to_container_id: the container that has the volume. used_by: "server" or "container", whoever had it first; nobody can say
that of the volumes and backups that are there already, so they count as used by a server. filesystem: what a node made on it.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0012"
down_revision = "block_store_0011"
branch_labels = None
depends_on = None

NEW = {"block_store_volumes": ("attached_to_container_id", "used_by", "filesystem"), "block_store_backups": ("used_by", "filesystem")}


def upgrade() -> None:
    for table, names in NEW.items():
        have = {c["name"] for c in inspect(op.get_bind()).get_columns(table)}
        for name in names:
            if name not in have:
                op.add_column(table, sa.Column(name, sa.String(), nullable=True))
        if "used_by" not in have:
            op.execute(f"UPDATE {table} SET used_by = 'server'")


def downgrade() -> None:
    for table, names in NEW.items():
        with op.batch_alter_table(table) as batch:
            for name in names:
                batch.drop_column(name)

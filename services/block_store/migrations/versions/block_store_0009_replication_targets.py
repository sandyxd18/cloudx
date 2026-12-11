"""volume replication to another backend, incremental, on a schedule

Revision ID: block_store_0009
Revises: block_store_0008
Create Date: 2026-12-11

New volume columns: replication_target_type (the volume type of the replica; its backend says where the replica is),
replication_interval (minutes between scheduled syncs, NULL = manual), replication_next_at, replication_started_at (of the
running or last sync), last_replication_bytes (what the last good sync sent) and replication_error.

A volume that has replication already gets its own type as the target type: its replica is on the LVM of another node.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0009"
down_revision = "block_store_0008"
branch_labels = None
depends_on = None

VOLUMES = "block_store_volumes"
COLUMNS = (
    ("replication_target_type", sa.String()),
    ("replication_interval", sa.Integer()),
    ("replication_next_at", sa.DateTime()),
    ("replication_started_at", sa.DateTime()),
    ("last_replication_bytes", sa.BigInteger()),
    ("replication_error", sa.String()),
)


def upgrade() -> None:
    have = {c["name"] for c in inspect(op.get_bind()).get_columns(VOLUMES)}
    with op.batch_alter_table(VOLUMES) as batch:
        for name, kind in COLUMNS:
            if name not in have:
                batch.add_column(sa.Column(name, kind, nullable=True))
    op.execute(f"UPDATE {VOLUMES} SET replication_target_type = volume_type "
               "WHERE replication_target IS NOT NULL AND replication_status <> 'disabled'")


def downgrade() -> None:
    with op.batch_alter_table(VOLUMES) as batch:
        for name, _ in reversed(COLUMNS):
            batch.drop_column(name)

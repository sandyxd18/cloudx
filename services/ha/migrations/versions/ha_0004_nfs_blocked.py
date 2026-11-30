"""ha_hosts.nfs_blocked

Revision ID: ha_0004
Revises: ha_0003
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "ha_0004"
down_revision = "ha_0003"
branch_labels = None
depends_on = None

def upgrade() -> None:
    cols = {c["name"] for c in inspect(op.get_bind()).get_columns("ha_hosts")}
    if "nfs_blocked" not in cols:
        op.add_column("ha_hosts", sa.Column("nfs_blocked", sa.Boolean(), nullable=False, server_default=sa.false()))

def downgrade() -> None:
    pass

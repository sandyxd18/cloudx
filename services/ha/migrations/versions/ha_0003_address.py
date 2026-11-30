"""ha_hosts.address

Revision ID: ha_0003
Revises: ha_0002
Create Date: 2026-11-30
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "ha_0003"
down_revision = "ha_0002"
branch_labels = None
depends_on = None

def upgrade() -> None:
    cols = {c["name"] for c in inspect(op.get_bind()).get_columns("ha_hosts")}
    if "address" not in cols:
        op.add_column("ha_hosts", sa.Column("address", sa.String(), nullable=True))

def downgrade() -> None:
    pass

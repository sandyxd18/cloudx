"""ha_hosts: what does not work on a node

Revision ID: ha_0007
Revises: ha_0006
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "ha_0007"
down_revision = "ha_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    there = {c["name"] for c in inspect(op.get_bind()).get_columns("ha_hosts")}
    for column in (sa.Column("watchdog_port", sa.Integer(), nullable=True), sa.Column("reported", sa.String(), nullable=True),
                   sa.Column("faults", sa.String(), nullable=True), sa.Column("closed", sa.Boolean(), nullable=False, server_default=sa.false())):
        if column.name not in there:
            op.add_column("ha_hosts", column)


def downgrade() -> None:
    pass

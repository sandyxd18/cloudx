"""Ports that were there before their server, and stay after it

Revision ID: networking_0017
Revises: networking_0016
Create Date: 2026-12-31
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0017"
down_revision = "networking_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if "networking_ports" in insp.get_table_names() and "keep" not in {c["name"] for c in insp.get_columns("networking_ports")}:
        op.add_column("networking_ports", sa.Column("keep", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    # ponytail: the added column stays (SQLite cannot drop columns without batch mode), like networking_0014
    pass

"""The port that a port forwarding rule leads to

Revision ID: networking_0018
Revises: networking_0017
Create Date: 2026-12-31
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0018"
down_revision = "networking_0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if "networking_port_forwardings" in insp.get_table_names() and "internal_port_id" not in {c["name"] for c in insp.get_columns("networking_port_forwardings")}:
        op.add_column("networking_port_forwardings", sa.Column("internal_port_id", sa.String(), nullable=True))   # networking-api fills it at its start


def downgrade() -> None:
    # ponytail: the added column stays (SQLite cannot drop columns without batch mode), like networking_0014
    pass

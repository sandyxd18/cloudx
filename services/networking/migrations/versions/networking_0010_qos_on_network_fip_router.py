"""QoS policy on a network, a floating IP and a router

Revision ID: networking_0010
Revises: networking_0009
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0010"
down_revision = "networking_0009"
branch_labels = None
depends_on = None

TABLES = ("networking_networks", "networking_routers", "networking_floating_ips")


def upgrade() -> None:
    insp = inspect(op.get_bind())
    tables = insp.get_table_names()
    for table in TABLES:
        if table not in tables:
            continue
        if "qos_policy_id" not in {c["name"] for c in insp.get_columns(table)}:
            op.add_column(table, sa.Column("qos_policy_id", sa.String(), nullable=True))
            op.create_index(f"ix_{table}_qos_policy_id", table, ["qos_policy_id"])


def downgrade() -> None:
    # ponytail: the added columns stay (SQLite cannot drop columns without batch mode), like networking_0008
    pass

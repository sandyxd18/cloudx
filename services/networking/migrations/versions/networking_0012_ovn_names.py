"""The name of a network's logical switch and of a router's logical router in OVN

New ones are named by their id (net-<id>, router-<id>): names users give are unique within a project only. Existing
rows get their name, which is what their OVN objects are called (networks and routers cannot be renamed).

Revision ID: networking_0012
Revises: networking_0011
Create Date: 2026-12-05
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0012"
down_revision = "networking_0011"
branch_labels = None
depends_on = None

TABLES = ("networking_networks", "networking_routers")


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table in TABLES:
        if table not in insp.get_table_names():
            continue
        if "ovn_name" not in {c["name"] for c in insp.get_columns(table)}:
            op.add_column(table, sa.Column("ovn_name", sa.String(), nullable=True))
        op.execute(f"UPDATE {table} SET ovn_name = name WHERE ovn_name IS NULL")


def downgrade() -> None:
    # ponytail: the added column stays (SQLite cannot drop columns without batch mode), like networking_0011
    pass

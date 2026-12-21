"""The DNS domain of a network

Ports of the network with a dns_name are registered under it in a DNS zone of their project.

Revision ID: networking_0014
Revises: networking_0013
Create Date: 2026-12-21
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0014"
down_revision = "networking_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if "networking_networks" in insp.get_table_names() and "dns_domain" not in {c["name"] for c in insp.get_columns("networking_networks")}:
        op.add_column("networking_networks", sa.Column("dns_domain", sa.String(), nullable=True))


def downgrade() -> None:
    # ponytail: the added column stays (SQLite cannot drop columns without batch mode), like networking_0013
    pass

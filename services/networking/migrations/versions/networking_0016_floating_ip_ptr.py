"""The host name that a floating IP leads back to (PTR)

Revision ID: networking_0016
Revises: networking_0015
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0016"
down_revision = "networking_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if "networking_floating_ips" in insp.get_table_names() and "ptr" not in {c["name"] for c in insp.get_columns("networking_floating_ips")}:
        op.add_column("networking_floating_ips", sa.Column("ptr", sa.String(), nullable=True))


def downgrade() -> None:
    # ponytail: the added column stays (SQLite cannot drop columns without batch mode), like networking_0014
    pass

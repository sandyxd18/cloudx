"""security groups that a service keeps, for example those of load balancers

Revision ID: networking_0015
Revises: networking_0014
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0015"
down_revision = "networking_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if "networking_security_groups" in insp.get_table_names() and "managed_by" not in {c["name"] for c in insp.get_columns("networking_security_groups")}:
        op.add_column("networking_security_groups", sa.Column("managed_by", sa.String(), nullable=True))


def downgrade() -> None:
    pass   # the added column stays, like networking_0014

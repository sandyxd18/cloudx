"""Bind a subnet to a network segment (routed provider networks)

Revision ID: networking_0011
Revises: networking_0010
Create Date: 2026-12-04
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0011"
down_revision = "networking_0010"
branch_labels = None
depends_on = None

TABLE = "networking_subnets"


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if TABLE in insp.get_table_names() and "segment_id" not in {c["name"] for c in insp.get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column("segment_id", sa.String(), nullable=True))
        op.create_index(f"ix_{TABLE}_segment_id", TABLE, ["segment_id"])


def downgrade() -> None:
    # ponytail: the added column stays (SQLite cannot drop columns without batch mode), like networking_0010
    pass

"""the lease of a server

Revision ID: compute_0010
Revises: compute_0009
Create Date: 2026-12-26

The reservation-api lease a server was made in. Older servers have none.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "compute_0010"
down_revision = "compute_0009"
branch_labels = None
depends_on = None

TABLE = "compute_servers"


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if TABLE not in insp.get_table_names():
        return
    if "lease_id" not in {c["name"] for c in insp.get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column("lease_id", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("lease_id")

"""reservation id and launch index of a server

Revision ID: compute_0008
Revises: compute_0007
Create Date: 2026-12-20

The servers made by one POST /servers share a reservation id and are numbered from 0. A server made before this was the
only one of its request: number 0, with a reservation id made from its own id.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "compute_0008"
down_revision = "compute_0007"
branch_labels = None
depends_on = None

TABLE = "compute_servers"
INDEX = "ix_compute_servers_reservation_id"


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if TABLE not in insp.get_table_names():
        return
    have = {c["name"] for c in insp.get_columns(TABLE)}
    if "launch_index" not in have:
        op.add_column(TABLE, sa.Column("launch_index", sa.Integer(), nullable=False, server_default="0"))
    if "reservation_id" not in have:
        op.add_column(TABLE, sa.Column("reservation_id", sa.String(), nullable=True))
    if INDEX not in {i["name"] for i in insp.get_indexes(TABLE)}:
        op.create_index(INDEX, TABLE, ["reservation_id"])
    op.execute(f"UPDATE {TABLE} SET reservation_id = 'r-' || substr(id, 1, 8) WHERE reservation_id IS NULL")


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("reservation_id")
        batch.drop_column("launch_index")

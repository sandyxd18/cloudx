"""what happens at the end of a lease, and whether its owner was told that it is near

Revision ID: reservation_0003
Revises: reservation_0002
Create Date: 2026-12-26
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "reservation_0003"
down_revision = "reservation_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    there = {c["name"] for c in inspect(op.get_bind()).get_columns("rsv_leases")}
    for column in (sa.Column("on_end", sa.String(), nullable=False, server_default="keep"), sa.Column("warned_for", sa.DateTime(), nullable=True)):
        if column.name not in there:
            op.add_column("rsv_leases", column)


def downgrade() -> None:
    with op.batch_alter_table("rsv_leases") as batch:
        for name in ("warned_for", "on_end"):
            batch.drop_column(name)

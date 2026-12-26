"""what a lease holds on the nodes

Revision ID: reservation_0002
Revises: reservation_0001
Create Date: 2026-12-26

A lease that runs while this is upgraded gets its room from then on, as far as there is any. Those that ended are done.
"""
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "reservation_0002"
down_revision = "reservation_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    there = {c["name"] for c in inspect(op.get_bind()).get_columns("rsv_leases")}
    for column in (sa.Column("held", sa.Integer(), nullable=True), sa.Column("used", sa.Integer(), nullable=False, server_default="0"),
                   sa.Column("closed", sa.Boolean(), nullable=False, server_default=sa.false())):
        if column.name not in there:
            op.add_column("rsv_leases", column)
    leases = sa.table("rsv_leases", sa.column("end_at", sa.DateTime()), sa.column("closed", sa.Boolean()))
    op.execute(leases.update().where(leases.c.end_at < datetime.now(timezone.utc).replace(tzinfo=None)).values(closed=True))


def downgrade() -> None:
    with op.batch_alter_table("rsv_leases") as batch:
        for name in ("closed", "used", "held"):
            batch.drop_column(name)

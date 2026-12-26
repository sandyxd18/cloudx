"""allocations of a lease

Revision ID: placement_0002
Revises: placement_0001
Create Date: 2026-12-26

An allocation can belong to a lease of reservation-api: a slot (lease_slot) keeps the room until a server of the lease
takes it over. Allocations that exist belong to none.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "placement_0002"
down_revision = "placement_0001"
branch_labels = None
depends_on = None

TABLE = "placement_allocations"
INDEX = "ix_placement_allocations_lease_id"


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if TABLE not in insp.get_table_names():
        return
    have = {c["name"] for c in insp.get_columns(TABLE)}
    for column in (sa.Column("lease_id", sa.String(), nullable=True),
                   sa.Column("lease_until", sa.DateTime(), nullable=True),
                   sa.Column("lease_slot", sa.Boolean(), nullable=False, server_default=sa.false())):
        if column.name not in have:
            op.add_column(TABLE, column)
    if INDEX not in {i["name"] for i in insp.get_indexes(TABLE)}:
        op.create_index(INDEX, TABLE, ["lease_id"])


def downgrade() -> None:
    op.execute(sa.text(f"DELETE FROM {TABLE} WHERE lease_slot"))   # room that nothing uses
    op.drop_index(INDEX, TABLE)
    with op.batch_alter_table(TABLE) as batch:
        for name in ("lease_slot", "lease_until", "lease_id"):
            batch.drop_column(name)

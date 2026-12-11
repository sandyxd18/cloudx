"""names of volumes, snapshots, groups and group snapshots are unique per project

Revision ID: block_store_0007
Revises: block_store_0006
Create Date: 2026-12-11

The unique index on `name` becomes a plain index, and (project_id, name) is unique instead. Snapshots get a
`project_id`, taken from their volume (NULL when the volume is gone: such a snapshot is for admins, as before).
Rows without a project (from old versions) are not limited by the constraint.

The downgrade puts the cloud-wide unique index back; it fails while two projects use one name.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "block_store_0007"
down_revision = "block_store_0006"
branch_labels = None
depends_on = None

TABLES = ("block_store_volumes", "block_store_snapshots", "block_store_consistency_groups", "block_store_cgsnapshots")


def _constraint(table: str) -> str:
    return f"uq_{table}_project_name"


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if "project_id" not in {c["name"] for c in insp.get_columns("block_store_snapshots")}:
        with op.batch_alter_table("block_store_snapshots") as batch:
            batch.add_column(sa.Column("project_id", sa.String(), nullable=True))
        op.create_index("ix_block_store_snapshots_project_id", "block_store_snapshots", ["project_id"])
    op.execute("UPDATE block_store_snapshots SET project_id = (SELECT v.project_id FROM block_store_volumes v "
               "WHERE v.id = block_store_snapshots.volume_id) WHERE project_id IS NULL")
    for table in TABLES:
        insp = inspect(op.get_bind())
        index = f"ix_{table}_name"
        unique_index = any(i["name"] == index and i["unique"] for i in insp.get_indexes(table))
        has_constraint = any(u["name"] == _constraint(table) for u in insp.get_unique_constraints(table))
        if unique_index:
            op.drop_index(index, table_name=table)
            op.create_index(index, table, ["name"])
        if not has_constraint:
            with op.batch_alter_table(table) as batch:
                batch.create_unique_constraint(_constraint(table), ["project_id", "name"])


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(_constraint(table), type_="unique")
        op.drop_index(f"ix_{table}_name", table_name=table)
        op.create_index(f"ix_{table}_name", table, ["name"], unique=True)
    op.drop_index("ix_block_store_snapshots_project_id", table_name="block_store_snapshots")
    with op.batch_alter_table("block_store_snapshots") as batch:
        batch.drop_column("project_id")

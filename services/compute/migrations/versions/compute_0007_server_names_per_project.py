"""server names are unique per project

Revision ID: compute_0007
Revises: compute_0006
Create Date: 2026-12-17

The unique index on compute_servers.name becomes a plain index and (project_id, name) is unique instead.

The downgrade puts the cloud-wide unique index back; it fails while two projects use one server name.
"""
from alembic import op
from sqlalchemy import inspect

revision = "compute_0007"
down_revision = "compute_0006"
branch_labels = None
depends_on = None

TABLE = "compute_servers"
INDEX = "ix_compute_servers_name"
CONSTRAINT = "uq_compute_servers_project_name"


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if TABLE not in insp.get_table_names():
        return
    if any(i["name"] == INDEX and i["unique"] for i in insp.get_indexes(TABLE)):
        op.drop_index(INDEX, table_name=TABLE)
        op.create_index(INDEX, TABLE, ["name"])
    if not any(u["name"] == CONSTRAINT for u in insp.get_unique_constraints(TABLE)):
        with op.batch_alter_table(TABLE) as batch:
            batch.create_unique_constraint(CONSTRAINT, ["project_id", "name"])


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_constraint(CONSTRAINT, type_="unique")
    op.drop_index(INDEX, table_name=TABLE)
    op.create_index(INDEX, TABLE, ["name"], unique=True)

"""replicas: which instance reads from which, the address of a group, and the change of its primary

Revision ID: database_0008
Revises: database_0007
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "database_0008"
down_revision = "database_0007"
branch_labels = None
depends_on = None

COLUMNS = (("primary_id", sa.String()), ("member", sa.JSON()), ("synced_at", sa.DateTime()), ("balancer", sa.JSON()), ("turn", sa.JSON()),
           ("rules", sa.JSON()), ("tended_at", sa.DateTime()), ("copy_id", sa.String()))


def upgrade() -> None:
    insp = inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("db_instances")}
    for name, kind in COLUMNS:
        if name not in have:
            op.add_column("db_instances", sa.Column(name, kind, nullable=True))
    if "fenced" not in have:
        op.add_column("db_instances", sa.Column("fenced", sa.Boolean(), nullable=False, server_default=sa.false()))
    if "ix_db_instances_primary_id" not in {i["name"] for i in insp.get_indexes("db_instances")}:
        op.create_index("ix_db_instances_primary_id", "db_instances", ["primary_id"])


def downgrade() -> None:
    pass   # a downgrade never drops data

"""the agent on the server of an instance, and what it has to do

Revision ID: database_0006
Revises: database_0005
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "database_0006"
down_revision = "database_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("db_instances")}
    for name, kind in (("agent_hash", sa.String()), ("agent_seen_at", sa.DateTime()), ("seen", sa.JSON()), ("agent_error", sa.String()), ("settings", sa.JSON())):
        if name not in have:
            op.add_column("db_instances", sa.Column(name, kind, nullable=True))
    if "db_tasks" not in insp.get_table_names():
        op.create_table(
            "db_tasks",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("instance_id", sa.String(), nullable=False, index=True),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("target", sa.String(), nullable=False),
            sa.Column("args", sa.JSON(), nullable=False),
            sa.Column("error", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )


def downgrade() -> None:
    pass   # a downgrade never drops data

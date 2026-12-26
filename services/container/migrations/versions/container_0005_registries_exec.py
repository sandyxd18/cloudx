"""registry logins, sessions for a command in a container

Revision ID: container_0005
Revises: container_0004
Create Date: 2026-12-26
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "container_0005"
down_revision = "container_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    tables = set(insp.get_table_names())
    for table, column in (("ct_containers", "registry_id"), ("ct_hosts", "exec_url")):
        if column not in {c["name"] for c in insp.get_columns(table)}:
            op.add_column(table, sa.Column(column, sa.String(), nullable=True))
    if "ct_registries" not in tables:
        op.create_table(
            "ct_registries",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("project_id", sa.String(), nullable=False, index=True),
            sa.Column("domain", sa.String(), nullable=False),
            sa.Column("username", sa.String(), nullable=False),
            sa.Column("secret_id", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("project_id", "name"),
        )
    if "ct_execs" not in tables:
        op.create_table(
            "ct_execs",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("container_id", sa.String(), nullable=False),
            sa.Column("host", sa.String(), nullable=False),
            sa.Column("command", sa.JSON(), nullable=False),
            sa.Column("tty", sa.Boolean(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
        )


def downgrade() -> None:
    pass   # a downgrade never drops data

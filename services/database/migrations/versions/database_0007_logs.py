"""the logs of an instance in the object store, for a point in time

Revision ID: database_0007
Revises: database_0006
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "database_0007"
down_revision = "database_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table, columns in (("db_instances", (("log_series", sa.String()), ("keep_days", sa.Integer()), ("recover", sa.JSON()))),
                           ("db_backups", (("log_series", sa.String()), ("log_after", sa.Integer()), ("from_at", sa.DateTime())))):
        have = {c["name"] for c in insp.get_columns(table)}
        for name, kind in columns:
            if name not in have:
                op.add_column(table, sa.Column(name, kind, nullable=True))
    tables = insp.get_table_names()
    if "db_log_series" not in tables:
        op.create_table(
            "db_log_series",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("instance_id", sa.String(), nullable=False, index=True),
            sa.Column("project_id", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("engine", sa.String(), nullable=False),
            sa.Column("size_gb", sa.Integer(), nullable=False),
            sa.Column("bucket_id", sa.String(), nullable=False),
            sa.Column("until", sa.DateTime(), nullable=True),
            sa.Column("error", sa.String(), nullable=True),
            sa.Column("late_at", sa.DateTime(), nullable=True),
            sa.Column("told", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
    if "db_logs" not in tables:
        op.create_table(
            "db_logs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("series_id", sa.String(), nullable=False, index=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("mark", sa.String(), nullable=False),
            sa.Column("cut_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("series_id", "name"),
        )


def downgrade() -> None:
    pass   # a downgrade never drops data

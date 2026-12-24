"""ha_segments, and what a host and a recovery have to do with them

Revision ID: ha_0006
Revises: ha_0005
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "ha_0006"
down_revision = "ha_0005"
branch_labels = None
depends_on = None


def _add(look, table: str, *columns) -> None:
    there = {c["name"] for c in look.get_columns(table)}
    for column in columns:
        if column.name not in there:
            op.add_column(table, column)


def upgrade() -> None:
    look = inspect(op.get_bind())
    if "ha_segments" not in look.get_table_names():
        op.create_table(
            "ha_segments",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False, unique=True),
            sa.Column("description", sa.String(), nullable=True),
            sa.Column("recovery_method", sa.String(), nullable=False),
            sa.Column("max_down_percent", sa.Integer(), nullable=False, server_default="50"),
            sa.Column("protect_all", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    _add(look, "ha_hosts", sa.Column("segment_id", sa.String(), nullable=True),
         *(sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false()) for name in ("reserved", "maintenance", "held")))
    if "ix_ha_hosts_segment_id" not in {i["name"] for i in look.get_indexes("ha_hosts")}:
        op.create_index("ix_ha_hosts_segment_id", "ha_hosts", ["segment_id"])
    _add(look, "ha_notifications", sa.Column("reserves", sa.String(), nullable=True))
    _add(look, "ha_recoveries", sa.Column("refused", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    pass

"""ha_notifications, and what a recovery needs to be tried again

Revision ID: ha_0005
Revises: ha_0004
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "ha_0005"
down_revision = "ha_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    look = inspect(op.get_bind())
    if "ha_notifications" not in look.get_table_names():
        op.create_table(
            "ha_notifications",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("host", sa.String(), nullable=False),
            sa.Column("source", sa.String(), nullable=False),
            sa.Column("payload", sa.String(), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("message", sa.String(), nullable=True),
            sa.Column("prepared", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_ha_notifications_host", "ha_notifications", ["host"])
        op.create_index("ix_ha_notifications_created_at", "ha_notifications", ["created_at"])
    there = {c["name"] for c in look.get_columns("ha_recoveries")}
    for column in (
        sa.Column("notification_id", sa.String(), nullable=True),
        sa.Column("want", sa.String(), nullable=False, server_default="ACTIVE"),
        sa.Column("cut", sa.String(), nullable=True),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("since", sa.DateTime(), nullable=True),
        sa.Column("next_at", sa.DateTime(), nullable=True),
        sa.Column("moved_at", sa.DateTime(), nullable=True),
    ):
        if column.name not in there:
            op.add_column("ha_recoveries", column)
    if "ix_ha_recoveries_notification_id" not in {i["name"] for i in look.get_indexes("ha_recoveries")}:
        op.create_index("ix_ha_recoveries_notification_id", "ha_recoveries", ["notification_id"])
    # A recovery of before that was open belongs to no notification. Its host is still `recovering`, and gets a new one.
    op.execute("UPDATE ha_recoveries SET status = 'failed', message = 'ha-api was upgraded; the server is tried again' WHERE status IN ('running', 'pending')")


def downgrade() -> None:
    pass

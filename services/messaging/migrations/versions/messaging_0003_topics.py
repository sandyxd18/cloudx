"""topics, subscriptions and deliveries to webhooks

Revision ID: messaging_0003
Revises: messaging_0002
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "messaging_0003"
down_revision = "messaging_0002"
branch_labels = None
depends_on = None


def _index(table: str, *columns: str) -> None:
    for column in columns:
        op.create_index(f"ix_{table}_{column}", table, [column])


def upgrade() -> None:
    have = set(inspect(op.get_bind()).get_table_names())
    if "msg_topics" not in have:
        op.create_table(
            "msg_topics",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("project_id", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("description", sa.String(), nullable=False, server_default=""),
            sa.Column("meta", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("project_id", "name"),
        )
        _index("msg_topics", "project_id")
    if "msg_subscriptions" not in have:
        op.create_table(
            "msg_subscriptions",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("topic_id", sa.String(), sa.ForeignKey("msg_topics.id", ondelete="CASCADE"), nullable=False),
            sa.Column("project_id", sa.String(), nullable=False),
            sa.Column("queue_id", sa.String(), nullable=True),
            sa.Column("url", sa.String(), nullable=True),
            sa.Column("secret", sa.String(), nullable=True),
            sa.Column("dead_letter_id", sa.String(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("waiting", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("waiting_bytes", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        _index("msg_subscriptions", "topic_id", "project_id", "queue_id", "dead_letter_id")
    if "msg_deliveries" not in have:
        op.create_table(
            "msg_deliveries",
            sa.Column("id", sa.BigInteger().with_variant(sa.Integer, "sqlite"), primary_key=True, autoincrement=True),
            sa.Column("subscription_id", sa.String(), sa.ForeignKey("msg_subscriptions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("project_id", sa.String(), nullable=False),
            sa.Column("message_id", sa.String(), nullable=False),
            sa.Column("body", sa.JSON(), nullable=True),
            sa.Column("size", sa.Integer(), nullable=False),
            sa.Column("state", sa.String(), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("next_try_at", sa.DateTime(), nullable=True),
            sa.Column("holder", sa.String(), nullable=True),
            sa.Column("response_code", sa.Integer(), nullable=True),
            sa.Column("error", sa.String(), nullable=True),
            sa.Column("published_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
        )
        _index("msg_deliveries", "holder", "finished_at")
        op.create_index("ix_msg_deliveries_due", "msg_deliveries", ["subscription_id", "state", "next_try_at"])


def downgrade() -> None:
    pass   # a downgrade never drops data

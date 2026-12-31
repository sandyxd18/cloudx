"""signals for stacks

Revision ID: orchestration_0009
Revises: orchestration_0008
Create Date: 2026-12-31
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "orchestration_0009"
down_revision = "orchestration_0008"
branch_labels = None
depends_on = None

TIME = sa.DateTime(timezone=True)


def upgrade() -> None:
    have = set(inspect(op.get_bind()).get_table_names())
    if "orchestration_signal_handles" not in have:
        op.create_table(
            "orchestration_signal_handles", sa.Column("id", sa.String(64), primary_key=True), sa.Column("project_id", sa.String(64), nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False), sa.Column("created_at", TIME, nullable=False))
        op.create_index("ix_orchestration_signal_handles_token_hash", "orchestration_signal_handles", ["token_hash"], unique=True)
    if "orchestration_signals" not in have:
        op.create_table(
            "orchestration_signals",
            sa.Column("handle_id", sa.String(64), sa.ForeignKey("orchestration_signal_handles.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("name", sa.String(64), primary_key=True), sa.Column("status", sa.String(16), nullable=False), sa.Column("reason", sa.String(255), nullable=True),
            sa.Column("data", sa.Text(), nullable=True), sa.Column("created_at", TIME, nullable=False))


def downgrade() -> None:
    pass

"""schedules and webhooks of scaling groups

Revision ID: orchestration_0008
Revises: orchestration_0007
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "orchestration_0008"
down_revision = "orchestration_0007"
branch_labels = None
depends_on = None

TIME = sa.DateTime(timezone=True)


def _group() -> sa.Column:
    return sa.Column("group_id", sa.String(64), sa.ForeignKey("orchestration_scaling_groups.id", ondelete="CASCADE"), nullable=False)


def upgrade() -> None:
    have = set(inspect(op.get_bind()).get_table_names())
    if "orchestration_group_schedules" not in have:
        op.create_table(
            "orchestration_group_schedules", sa.Column("id", sa.String(64), primary_key=True), _group(),
            sa.Column("cron", sa.String(255), nullable=False), sa.Column("timezone", sa.String(64), nullable=False),
            sa.Column("min_instances", sa.Integer(), nullable=True), sa.Column("max_instances", sa.Integer(), nullable=True),
            sa.Column("desired_instances", sa.Integer(), nullable=True), sa.Column("next_at", TIME, nullable=True), sa.Column("last_at", TIME, nullable=True),
            sa.Column("problem", sa.String(255), nullable=True), sa.Column("created_at", TIME, nullable=False))
        op.create_index("ix_orchestration_group_schedules_group_id", "orchestration_group_schedules", ["group_id"])
    if "orchestration_group_webhooks" not in have:
        op.create_table(
            "orchestration_group_webhooks", sa.Column("id", sa.String(64), primary_key=True), _group(),
            sa.Column("name", sa.String(100), nullable=True), sa.Column("token_hash", sa.String(64), nullable=False),
            sa.Column("change", sa.String(8), nullable=False), sa.Column("amount", sa.Integer(), nullable=False), sa.Column("unit", sa.String(8), nullable=False),
            sa.Column("window_at", TIME, nullable=True), sa.Column("window_calls", sa.Integer(), nullable=False),
            sa.Column("last_called_at", TIME, nullable=True), sa.Column("last_result", sa.String(255), nullable=True), sa.Column("created_at", TIME, nullable=False))
        op.create_index("ix_orchestration_group_webhooks_group_id", "orchestration_group_webhooks", ["group_id"])
        op.create_index("ix_orchestration_group_webhooks_token_hash", "orchestration_group_webhooks", ["token_hash"], unique=True)


def downgrade() -> None:
    pass

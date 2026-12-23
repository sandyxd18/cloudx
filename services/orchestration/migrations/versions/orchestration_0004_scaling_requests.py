"""scaling groups without a CPU target, and scaling that alarms ask for

Revision ID: orchestration_0004
Revises: orchestration_0003
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "orchestration_0004"
down_revision = "orchestration_0003"
branch_labels = None
depends_on = None

NEW = [sa.Column("requested_action", sa.String(16), nullable=True), sa.Column("requested_reason", sa.String(255), nullable=True),
       sa.Column("requested_at", sa.DateTime(timezone=True), nullable=True)]


def upgrade() -> None:
    columns = {c["name"]: c for c in inspect(op.get_bind()).get_columns("orchestration_scaling_groups")}
    with op.batch_alter_table("orchestration_scaling_groups") as t:
        for c in NEW:
            if c.name not in columns:
                t.add_column(c.copy())
        if not columns["target_cpu_percent"]["nullable"]:
            t.alter_column("target_cpu_percent", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    pass

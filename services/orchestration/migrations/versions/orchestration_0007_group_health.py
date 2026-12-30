"""scaling groups replace broken servers and renew old ones

Revision ID: orchestration_0007
Revises: orchestration_0006
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "orchestration_0007"
down_revision = "orchestration_0006"
branch_labels = None
depends_on = None

TIME = sa.DateTime(timezone=True)
OFF = sa.false()
NEW = {
    "orchestration_scaling_groups": [   # the groups that are there go on without replacing
        sa.Column("replace_broken", sa.Boolean(), nullable=False, server_default=OFF),
        sa.Column("health_check", sa.String(16), nullable=False, server_default="server"),
        sa.Column("grace_seconds", sa.Integer(), nullable=False, server_default="300"),
        sa.Column("refresh", sa.JSON(), nullable=True)],
    "orchestration_scaling_group_instances": [
        sa.Column("leave_action", sa.String(16), nullable=True),
        sa.Column("detached", sa.Boolean(), nullable=False, server_default=OFF),
        sa.Column("protected", sa.Boolean(), nullable=False, server_default=OFF),
        sa.Column("replacement", sa.Boolean(), nullable=False, server_default=OFF),
        sa.Column("ready_at", TIME, nullable=True),
        sa.Column("broken_since", TIME, nullable=True),
        sa.Column("problem", sa.String(255), nullable=True)]}


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table, columns in NEW.items():
        had = {c["name"] for c in insp.get_columns(table)}
        with op.batch_alter_table(table) as t:
            for c in columns:
                if c.name not in had:
                    t.add_column(c.copy())


def downgrade() -> None:
    pass

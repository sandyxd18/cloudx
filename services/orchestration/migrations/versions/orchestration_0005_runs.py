"""runs of stacks that another instance can go on with

Revision ID: orchestration_0005
Revises: orchestration_0004
Create Date: 2026-12-25
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "orchestration_0005"
down_revision = "orchestration_0004"
branch_labels = None
depends_on = None

NEW = [sa.Column("run_id", sa.String(36), nullable=True), sa.Column("run_tries", sa.Integer(), nullable=False, server_default="0"),
       sa.Column("run_input", sa.Text(), nullable=True), sa.Column("run_cancel", sa.Boolean(), nullable=False, server_default=sa.false()),
       sa.Column("trust_id", sa.String(64), nullable=True)]


def upgrade() -> None:
    have = {c["name"] for c in inspect(op.get_bind()).get_columns("orchestration_stacks")}
    for c in NEW:
        if c.name not in have:
            op.add_column("orchestration_stacks", c.copy())


def downgrade() -> None:
    pass

"""per-project policy rules (shared.policy): one rule per project and action, ANDed with the effective rule

Revision ID: auth_0011
Revises: auth_0010
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "auth_0011"
down_revision = "auth_0010"
branch_labels = None
depends_on = None

TABLE = "auth_project_policy_rules"


def upgrade() -> None:
    if TABLE in inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        TABLE,
        sa.Column("project_id", sa.String(), sa.ForeignKey("auth_projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("action", sa.String(), primary_key=True),
        sa.Column("rule", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    if TABLE in inspect(op.get_bind()).get_table_names():
        op.drop_table(TABLE)

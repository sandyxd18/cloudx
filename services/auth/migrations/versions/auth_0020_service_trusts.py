"""trusts to a service instead of a user

Revision ID: auth_0020
Revises: auth_0019
Create Date: 2026-12-25
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "auth_0020"
down_revision = "auth_0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {c["name"]: c for c in inspect(op.get_bind()).get_columns("auth_trusts")}
    with op.batch_alter_table("auth_trusts") as t:
        if "service" not in columns:
            t.add_column(sa.Column("service", sa.String(64), nullable=True))
        if not columns["trustee_user_id"]["nullable"]:
            t.alter_column("trustee_user_id", existing_type=sa.String(), nullable=True)


def downgrade() -> None:
    pass

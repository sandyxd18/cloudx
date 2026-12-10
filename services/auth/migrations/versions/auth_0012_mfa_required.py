"""mfa_required on domains and projects: their users need a second factor

Revision ID: auth_0012
Revises: auth_0011
Create Date: 2026-12-10

Every existing domain and project comes out with the flag off.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "auth_0012"
down_revision = "auth_0011"
branch_labels = None
depends_on = None

TABLES = ("auth_domains", "auth_projects")


def upgrade() -> None:
    for table in TABLES:
        if "mfa_required" not in {c["name"] for c in inspect(op.get_bind()).get_columns(table)}:
            op.add_column(table, sa.Column("mfa_required", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "mfa_required")

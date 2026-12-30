"""quota of scaling groups

Revision ID: auth_0025
Revises: auth_0024
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "auth_0025"
down_revision = "auth_0024"
branch_labels = None
depends_on = None

PROJECT = {"max_scaling_groups": 10}


def upgrade() -> None:
    insp = inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("auth_project_quotas")}
    for name, default in PROJECT.items():
        if name not in have:
            op.add_column("auth_project_quotas", sa.Column(name, sa.Integer(), nullable=False, server_default=str(default)))
    have = {c["name"] for c in insp.get_columns("auth_domain_quotas")}
    for name in PROJECT:
        if name not in have:
            op.add_column("auth_domain_quotas", sa.Column(name, sa.Integer(), nullable=True))


def downgrade() -> None:
    pass   # a downgrade never drops data

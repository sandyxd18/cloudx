"""quota of containers

Revision ID: auth_0021
Revises: auth_0020
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "auth_0021"
down_revision = "auth_0020"
branch_labels = None
depends_on = None

PROJECT = {"max_containers": 20, "max_container_vcpus": 20, "max_container_ram_mb": 20480}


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

"""quotas of messaging: queues, and MiB of messages

Revision ID: auth_0017
Revises: auth_0016
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "auth_0017"
down_revision = "auth_0016"
branch_labels = None
depends_on = None

PROJECT = {"max_queues": 100, "max_message_mb": 1024}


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

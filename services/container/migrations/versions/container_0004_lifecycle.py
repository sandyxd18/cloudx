"""restart policy and exit code of a container, memory of a node

Revision ID: container_0004
Revises: container_0003
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "container_0004"
down_revision = "container_0003"
branch_labels = None
depends_on = None

NEW = {
    "ct_containers": [("restart_policy", sa.String(), {"nullable": False, "server_default": "always"}), ("exit_code", sa.Integer(), {"nullable": True})],
    "ct_hosts": [("memory_mb", sa.Integer(), {"nullable": True})],
}


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table, columns in NEW.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for name, kind, how in columns:
            if name not in have:
                op.add_column(table, sa.Column(name, kind, **how))


def downgrade() -> None:
    pass   # a downgrade never drops data

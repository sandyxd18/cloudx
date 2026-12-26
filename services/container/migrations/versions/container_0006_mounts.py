"""volumes and shares in a container

Revision ID: container_0006
Revises: container_0005
Create Date: 2026-12-26
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "container_0006"
down_revision = "container_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table, column, kind in (("ct_containers", "mounts", sa.JSON()), ("ct_hosts", "mounts", sa.Boolean())):
        if column not in {c["name"] for c in insp.get_columns(table)}:
            op.add_column(table, sa.Column(column, kind, nullable=True))


def downgrade() -> None:
    pass   # a downgrade never drops data

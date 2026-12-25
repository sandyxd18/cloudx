"""who works on an instance or backup, and when that was last heard

Revision ID: database_0005
Revises: database_0004
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "database_0005"
down_revision = "database_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table in ("db_instances", "db_backups"):
        have = {c["name"] for c in insp.get_columns(table)}
        for name, kind in (("worker", sa.String()), ("beat_at", sa.DateTime())):
            if name not in have:
                op.add_column(table, sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    pass   # a downgrade never drops data

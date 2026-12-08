"""buckets have a backend bucket of their own

Revision ID: object_store_0002
Revises: object_store_0001
Create Date: 2026-12-08

`backend_name` is the bucket's name in the storage backend. NULL: the backend bucket has the bucket's own name, which is every bucket
made before this revision. Two projects could make such buckets with one name, and then shared the backend bucket.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "object_store_0002"
down_revision = "object_store_0001"
branch_labels = None
depends_on = None

TABLE = "object_store_buckets"


def upgrade() -> None:
    if "backend_name" not in {c["name"] for c in inspect(op.get_bind()).get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column("backend_name", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column(TABLE, "backend_name")

"""who a bucket is shared with, its limits, and the key of its signed URLs

Revision ID: object_store_0005
Revises: object_store_0004
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "object_store_0005"
down_revision = "object_store_0004"
branch_labels = None
depends_on = None

BUCKETS, GRANTS = "object_store_buckets", "object_store_grants"


def upgrade() -> None:
    have = inspect(op.get_bind())
    present = {c["name"] for c in have.get_columns(BUCKETS)}
    for column in (sa.Column("max_bytes", sa.BigInteger()), sa.Column("max_objects", sa.Integer()), sa.Column("signing_key", sa.String())):
        if column.name not in present:
            op.add_column(BUCKETS, column)
    if not have.has_table(GRANTS):
        op.create_table(
            GRANTS,
            sa.Column("bucket_id", sa.String(), sa.ForeignKey(f"{BUCKETS}.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("permission", sa.String(), primary_key=True),
            sa.Column("kind", sa.String(), primary_key=True),
            sa.Column("grantee", sa.String(), primary_key=True),
        )
        op.create_index("ix_object_store_grants_grantee", GRANTS, ["grantee"])


def downgrade() -> None:
    pass   # a downgrade never drops data

"""old versions, objects in parts, lifecycle rules

Revision ID: object_store_0004
Revises: object_store_0003
Create Date: 2026-12-22

New columns have defaults in the database, so an API that does not know them can still write.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql

revision = "object_store_0004"
down_revision = "object_store_0003"
branch_labels = None
depends_on = None

BUCKETS, OBJECTS = "object_store_buckets", "object_store_objects"
VERSIONS, UPLOADS, PARTS = "object_store_versions", "object_store_uploads", "object_store_parts"
Key = sa.String().with_variant(postgresql.VARCHAR(collation="C"), "postgresql")   # compared in byte order


def _bucket() -> sa.Column:
    return sa.Column("bucket_id", sa.String(), sa.ForeignKey(f"{BUCKETS}.id", ondelete="CASCADE"), nullable=False)


def upgrade() -> None:
    have = inspect(op.get_bind())
    new = {
        BUCKETS: [sa.Column("other_bytes", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
                  sa.Column("versioning", sa.String(), nullable=False, server_default="off"),
                  sa.Column("lifecycle_json", sa.Text()), sa.Column("lifecycle_at", sa.DateTime())],
        OBJECTS: [sa.Column("version_id", sa.String()), sa.Column("part_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
                  sa.Column("versioned", sa.Boolean(), nullable=False, server_default=sa.false())],
    }
    for table, columns in new.items():
        present = {c["name"] for c in have.get_columns(table)}
        for column in columns:
            if column.name not in present:
                op.add_column(table, column)

    if not have.has_table(VERSIONS):
        op.create_table(
            VERSIONS,
            sa.Column("seq", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("version_id", sa.String(), nullable=False, unique=True),
            _bucket(),
            sa.Column("key", Key, nullable=False),
            sa.Column("is_marker", sa.Boolean(), nullable=False),
            sa.Column("retired_at", sa.DateTime(), nullable=False),
            sa.Column("backend_key", sa.String()),
            sa.Column("part_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("size", sa.BigInteger(), nullable=False),
            sa.Column("content_type", sa.String(), nullable=False),
            sa.Column("etag", sa.String()),
            sa.Column("meta_json", sa.Text()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_object_store_versions_bucket_key", VERSIONS, ["bucket_id", "key", "seq"])
    if not have.has_table(UPLOADS):
        op.create_table(
            UPLOADS,
            sa.Column("id", sa.String(), primary_key=True),
            _bucket(),
            sa.Column("key", Key, nullable=False),
            sa.Column("content_type", sa.String(), nullable=False),
            sa.Column("meta_json", sa.Text()),
            sa.Column("expires_at", sa.DateTime()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        for column in ("bucket_id", "created_at"):
            op.create_index(f"ix_object_store_uploads_{column}", UPLOADS, [column])
    if not have.has_table(PARTS):
        op.create_table(
            PARTS,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            _bucket(),
            sa.Column("version_id", sa.String(), nullable=False),
            sa.Column("number", sa.Integer(), nullable=False),
            sa.Column("backend_key", sa.String(), nullable=False),
            sa.Column("size", sa.BigInteger(), nullable=False),
            sa.Column("etag", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_object_store_parts_bucket_id", PARTS, ["bucket_id"])
        op.create_index("uq_object_store_parts_version_number", PARTS, ["version_id", "number"], unique=True)


def downgrade() -> None:
    pass   # a downgrade never drops data

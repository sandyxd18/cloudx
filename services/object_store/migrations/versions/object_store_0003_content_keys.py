"""content has backend keys of its own, sizes over 2 GiB, one row per key

Revision ID: object_store_0003
Revises: object_store_0002
Create Date: 2026-12-22

Objects that are there keep their content where it is (`backend_key` NULL: the backend has it as `key`). Two rows for one key could be made by
two uploads at once: the newest stays, and the counters of every bucket are taken from its rows.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "object_store_0003"
down_revision = "object_store_0002"
branch_labels = None
depends_on = None

TYPES, BUCKETS, OBJECTS, GARBAGE = "object_store_bucket_types", "object_store_buckets", "object_store_objects", "object_store_garbage"


def upgrade() -> None:
    bind = op.get_bind()
    have = inspect(bind)
    columns = {t: {c["name"] for c in have.get_columns(t)} for t in (TYPES, OBJECTS)}

    with op.batch_alter_table(BUCKETS) as batch:
        batch.alter_column("size_bytes", type_=sa.BigInteger(), existing_type=sa.Integer(), existing_nullable=False)
    with op.batch_alter_table(OBJECTS) as batch:
        batch.alter_column("size", type_=sa.BigInteger(), existing_type=sa.Integer(), existing_nullable=False)
        for column in (sa.Column("backend_key", sa.String()), sa.Column("etag", sa.String()), sa.Column("meta_json", sa.Text()),
                       sa.Column("expires_at", sa.DateTime())):
            if column.name not in columns[OBJECTS]:
                batch.add_column(column)
    if bind.dialect.name == "postgresql":
        op.execute(f'ALTER TABLE {OBJECTS} ALTER COLUMN key TYPE VARCHAR COLLATE "C"')   # listed in byte order

    op.execute(f"""DELETE FROM {OBJECTS} WHERE id IN (SELECT id FROM (
        SELECT id, row_number() OVER (PARTITION BY bucket_id, key ORDER BY created_at DESC, id DESC) AS n FROM {OBJECTS}) d WHERE n > 1)""")
    op.execute(f"""UPDATE {BUCKETS} SET
        size_bytes = (SELECT coalesce(sum(o.size), 0) FROM {OBJECTS} o WHERE o.bucket_id = {BUCKETS}.id),
        object_count = (SELECT count(*) FROM {OBJECTS} o WHERE o.bucket_id = {BUCKETS}.id)""")
    indexes = {i["name"] for i in inspect(bind).get_indexes(OBJECTS)}
    if "uq_object_store_objects_bucket_key" not in indexes:
        op.create_index("uq_object_store_objects_bucket_key", OBJECTS, ["bucket_id", "key"], unique=True)
    if "ix_object_store_objects_expires_at" not in indexes:
        op.create_index("ix_object_store_objects_expires_at", OBJECTS, ["expires_at"])

    if "is_default" not in columns[TYPES]:
        op.add_column(TYPES, sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()))
        op.execute(f"UPDATE {TYPES} SET is_default = true WHERE id = (SELECT id FROM {TYPES} ORDER BY created_at, id LIMIT 1)")

    if not have.has_table(GARBAGE):
        op.create_table(
            GARBAGE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("bucket_type_id", sa.String(), sa.ForeignKey(f"{TYPES}.id"), nullable=False),
            sa.Column("backend_bucket", sa.String(), nullable=False),
            sa.Column("backend_key", sa.String()),
            sa.Column("pending", sa.Boolean(), nullable=False),
            sa.Column("not_before", sa.DateTime(), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("last_error", sa.Text()),
        )
        for column in ("bucket_type_id", "backend_bucket", "not_before"):
            op.create_index(f"ix_object_store_garbage_{column}", GARBAGE, [column])


def downgrade() -> None:
    pass   # a downgrade never drops data

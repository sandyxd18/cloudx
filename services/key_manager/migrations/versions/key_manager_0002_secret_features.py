"""secrets get an expiry, a creator, metadata and a content type; a payload may come later; orders

Revision ID: key_manager_0002
Revises: key_manager_0001
Create Date: 2026-12-22

Existing secrets keep their payload and get no creator and no expiry. Containers get `creator_id`. `key_manager_orders` is new.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "key_manager_0002"
down_revision = "key_manager_0001"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    have = _columns("key_manager_secrets")
    with op.batch_alter_table("key_manager_secrets") as batch:
        for name, type_ in (("creator_id", sa.String(64)), ("expiration", sa.DateTime(timezone=True)),
                            ("payload_content_type", sa.String(64)), ("payload_content_encoding", sa.String(16)),
                            ("meta_json", sa.Text())):
            if name not in have:
                batch.add_column(sa.Column(name, type_, nullable=True))
        batch.alter_column("encrypted_payload", existing_type=sa.Text(), nullable=True)
    if "creator_id" not in _columns("key_manager_containers"):
        with op.batch_alter_table("key_manager_containers") as batch:
            batch.add_column(sa.Column("creator_id", sa.String(64), nullable=True))
    if not inspect(op.get_bind()).has_table("key_manager_orders"):
        op.create_table(
            "key_manager_orders",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("order_type", sa.String(32), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("meta_json", sa.Text(), nullable=False),
            sa.Column("secret_id", sa.String(64)),
            sa.Column("container_id", sa.String(64)),
            sa.Column("project_id", sa.String(64), nullable=False),
            sa.Column("creator_id", sa.String(64)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_key_manager_orders_project_id", "key_manager_orders", ["project_id"])


def downgrade() -> None:
    pass   # a downgrade never drops data

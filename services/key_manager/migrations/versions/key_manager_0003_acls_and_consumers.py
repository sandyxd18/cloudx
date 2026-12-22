"""read ACLs and consumers of secrets and containers

Revision ID: key_manager_0003
Revises: key_manager_0002
Create Date: 2026-12-22

Two new tables. Nothing changes for what exists: a secret without an ACL row is read by its whole project, as before.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "key_manager_0003"
down_revision = "key_manager_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    have = inspect(op.get_bind())
    if not have.has_table("key_manager_acls"):
        op.create_table(
            "key_manager_acls",
            sa.Column("entity_type", sa.String(16), primary_key=True),
            sa.Column("entity_id", sa.String(64), primary_key=True),
            sa.Column("operation", sa.String(16), primary_key=True),
            sa.Column("project_access", sa.Boolean(), nullable=False),
            sa.Column("users_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    if not have.has_table("key_manager_consumers"):
        op.create_table(
            "key_manager_consumers",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("entity_type", sa.String(16), nullable=False),
            sa.Column("entity_id", sa.String(64), nullable=False),
            sa.Column("service", sa.String(64), nullable=False),
            sa.Column("resource_type", sa.String(64), nullable=False),
            sa.Column("resource_id", sa.String(128), nullable=False),
            sa.Column("resource_url", sa.String(512)),
            sa.Column("creator_id", sa.String(64)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("entity_type", "entity_id", "service", "resource_type", "resource_id", name="uq_key_manager_consumer"),
        )
        op.create_index("ix_key_manager_consumers_entity", "key_manager_consumers", ["entity_type", "entity_id"])


def downgrade() -> None:
    pass   # a downgrade never drops data

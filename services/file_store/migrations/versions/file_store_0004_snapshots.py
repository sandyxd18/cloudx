"""snapshots, reasons, usage, and the security group of share networks

Revision ID: file_store_0004
Revises: file_store_0003
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "file_store_0004"
down_revision = "file_store_0003"
branch_labels = None
depends_on = None

NEW = {
    "fs_share_networks": (("status_reason", sa.String(500)), ("ingress", sa.Text())),
    "fs_shares": (("status_reason", sa.String(500)), ("snapshot_id", sa.String()), ("revert_to", sa.String()), ("task", sa.String()), ("used_bytes", sa.BigInteger())),
}


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table, columns in NEW.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for name, kind in columns:
            if name not in have:
                op.add_column(table, sa.Column(name, kind, nullable=True))
    if not insp.has_table("fs_snapshots"):
        op.create_table(
            "fs_snapshots",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("project_id", sa.String(), nullable=False, index=True),
            sa.Column("share_id", sa.String(), sa.ForeignKey("fs_shares.id"), nullable=False, index=True),
            sa.Column("size_gb", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("status_reason", sa.String(500), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("project_id", "name"),
        )


def downgrade() -> None:
    pass   # a downgrade never drops data

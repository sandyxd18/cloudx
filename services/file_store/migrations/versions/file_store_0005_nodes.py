"""file store nodes, share types, and the move of a share network

Revision ID: file_store_0005
Revises: file_store_0004
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "file_store_0005"
down_revision = "file_store_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("fs_share_networks")}
    for c in (sa.Column("share_type", sa.String(), nullable=False, server_default="lvm"), sa.Column("move_to", sa.String(), nullable=True),
              sa.Column("move_at", sa.DateTime(), nullable=True), sa.Column("chassis", sa.String(), nullable=True)):
        if c.name not in have:
            op.add_column("fs_share_networks", c)
    if not insp.has_table("fs_nodes"):
        op.create_table(
            "fs_nodes",
            sa.Column("host", sa.String(), primary_key=True),
            sa.Column("chassis", sa.String(), nullable=True),
            sa.Column("room", sa.Text(), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("last_seen", sa.DateTime(), nullable=False),
            sa.Column("up_since", sa.DateTime(), nullable=False),
        )


def downgrade() -> None:
    pass   # a downgrade never drops data

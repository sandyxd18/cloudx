"""share networks that speak smb

Revision ID: file_store_0006
Revises: file_store_0005
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "file_store_0006"
down_revision = "file_store_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table, c in (("fs_share_networks", sa.Column("protocol", sa.String(), nullable=False, server_default="nfs")),
                     ("fs_share_networks", sa.Column("smb_hash", sa.String(), nullable=True)),
                     ("fs_nodes", sa.Column("protocols", sa.String(), nullable=False, server_default="nfs"))):
        if c.name not in {x["name"] for x in insp.get_columns(table)}:
            op.add_column(table, c)


def downgrade() -> None:
    pass   # a downgrade never drops data

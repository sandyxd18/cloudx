"""trusted image certificates of a server

Revision ID: compute_0009
Revises: compute_0008
Create Date: 2026-12-21

The key-manager certificates a server trusts for its image (trusted_image_certificates, as in Nova), checked by whoever
reads the image: block-store-worker for the root volume, compute-worker for rebuild and rescue. Older servers have none.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "compute_0009"
down_revision = "compute_0008"
branch_labels = None
depends_on = None

TABLE = "compute_servers"


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if TABLE not in insp.get_table_names():
        return
    if "trusted_image_certificates" not in {c["name"] for c in insp.get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column("trusted_image_certificates", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("trusted_image_certificates")

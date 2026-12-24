"""Whether a zone's name is proven to be its owner's

Revision ID: dns_0002
Revises: dns_0001
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "dns_0002"
down_revision = "dns_0001"
branch_labels = None
depends_on = None

COLUMNS = {"proof": sa.String, "proof_checked_at": sa.DateTime, "proof_failed_since": sa.DateTime}


def upgrade() -> None:
    have = {c["name"] for c in inspect(op.get_bind()).get_columns("dns_zones")}
    for name, kind in COLUMNS.items():
        if name not in have:
            op.add_column("dns_zones", sa.Column(name, kind(), nullable=True))
    if "proof" not in have:   # names in use do not disappear with the upgrade; an admin can list and distrust them
        op.execute("UPDATE dns_zones SET proof = 'legacy' WHERE kind = 'user'")


def downgrade() -> None:
    for name in COLUMNS:
        op.drop_column("dns_zones", name)

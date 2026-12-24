"""Signed zones, zones copied from a server elsewhere, keys of secondaries

Revision ID: dns_0004
Revises: dns_0003
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "dns_0004"
down_revision = "dns_0003"
branch_labels = None
depends_on = None

S = sa.String
NEW = {
    "dns_zones": lambda: [sa.Column("type", S(), nullable=False, server_default="primary"), sa.Column("masters", sa.JSON()), sa.Column("master_key", sa.JSON())],
    "dns_secondaries": lambda: [sa.Column("key_name", S()), sa.Column("secret_id", S())],
}
ZONE = lambda: sa.Column("zone_id", S(), sa.ForeignKey("dns_zones.id", ondelete="CASCADE"), primary_key=True)   # noqa: E731


def _tables():
    return {
        "dns_keys": [ZONE(), sa.Column("secret_id", S(), nullable=False), sa.Column("public_key", S(), nullable=False), sa.Column("tag", sa.Integer(), nullable=False),
                     sa.Column("ds", S(), nullable=False), sa.Column("created_at", sa.DateTime(), nullable=False)],
        "dns_files": [ZONE(), sa.Column("serial", sa.BigInteger()), sa.Column("content", sa.Text()), sa.Column("made_at", sa.DateTime()), sa.Column("expires_at", sa.DateTime()),
                      sa.Column("next_at", sa.DateTime(), nullable=False), sa.Column("error", S())],
    }


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table, columns in NEW.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for c in columns():
            if c.name not in have:
                op.add_column(table, c)
    # the version of a copied zone is any number of 32 bits
    for table in ("dns_zones", "dns_served"):
        with op.batch_alter_table(table) as batch:
            batch.alter_column("serial", type_=sa.BigInteger(), existing_type=sa.Integer(), existing_nullable=False)
    have = set(insp.get_table_names())
    for table, columns in _tables().items():
        if table not in have:
            op.create_table(table, *columns)


def downgrade() -> None:
    for table in _tables():
        op.drop_table(table)
    op.execute("DELETE FROM dns_zones WHERE type = 'secondary'")
    for table, columns in NEW.items():
        for c in columns():
            op.drop_column(table, c.name)

"""certificates in key-manager, several of them on a listener, and TLS to the members

Revision ID: load_balancer_0008
Revises: load_balancer_0007
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "load_balancer_0008"
down_revision = "load_balancer_0007"
branch_labels = None
depends_on = None

S, B, J, F = sa.String, sa.Boolean, sa.JSON, sa.false()
COLUMNS = {
    "lb_certificates": [("container_id", S), ("stored", B, F), ("digest", S), ("not_after", sa.DateTime), ("dns_names", J), ("warned", sa.Integer)],
    "lb_listeners": [("sni_certificate_ids", J), ("tls_min_version", S), ("tls_ciphers", J), ("http2", B)],
    "lb_pools": [("member_tls", B, F), ("member_ca_pem", S), ("member_tls_name", S)],
}


def upgrade() -> None:
    bind = op.get_bind()
    for table, columns in COLUMNS.items():
        have = {c["name"] for c in inspect(bind).get_columns(table)}
        for name, kind, *default in columns:
            if name not in have:
                op.add_column(table, sa.Column(name, kind(), nullable=not default, server_default=default[0] if default else None))
    # load-balancer-api moves the keys to key-manager and empties these, once no older version of it runs any more
    if any(not c["nullable"] for c in inspect(bind).get_columns("lb_certificates") if c["name"].endswith("_pem")):
        with op.batch_alter_table("lb_certificates") as table:
            table.alter_column("certificate_pem", existing_type=S(), nullable=True)
            table.alter_column("private_key_pem", existing_type=S(), nullable=True)


def downgrade() -> None:
    pass   # a downgrade never drops data

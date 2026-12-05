"""A router's own address on its external network

Routers set their gateway from now on with an address of their own from the external pool. Existing routers with a
gateway get the address they use: the one all of them shared, just below the subnet's allocation pool, or the upstream
gateway address when the network has no pool. Nothing changes in OVN.

Revision ID: networking_0013
Revises: networking_0012
Create Date: 2026-12-05
"""
import ipaddress

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0013"
down_revision = "networking_0012"
branch_labels = None
depends_on = None


def _shared_address(conn, network_id: str) -> str | None:
    # as ipam.shared_router_ip
    start = conn.execute(sa.text("SELECT allocation_start FROM networking_subnets WHERE network_id = :n AND allocation_start IS NOT NULL"),
                         {"n": network_id}).scalar()
    if start:
        return str(ipaddress.ip_address(start) - 1)
    return conn.execute(sa.text("SELECT gateway_ip FROM networking_networks WHERE id = :n"), {"n": network_id}).scalar()


def upgrade() -> None:
    conn = op.get_bind()
    insp = inspect(conn)
    if "networking_routers" not in insp.get_table_names():
        return
    if "external_ip" not in {c["name"] for c in insp.get_columns("networking_routers")}:
        op.add_column("networking_routers", sa.Column("external_ip", sa.String(), nullable=True))
    rows = conn.execute(sa.text("SELECT id, external_network_id FROM networking_routers "
                                "WHERE external_network_id IS NOT NULL AND external_ip IS NULL")).all()
    for router_id, network_id in rows:
        address = _shared_address(conn, network_id)
        if address:
            conn.execute(sa.text("UPDATE networking_routers SET external_ip = :a WHERE id = :r"), {"a": address, "r": router_id})


def downgrade() -> None:
    # ponytail: the added column stays (SQLite cannot drop columns without batch mode), like networking_0011 and 0012
    pass

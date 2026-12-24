"""fs_shares.export_id, fs_share_networks.last_export_id: a share keeps the export number it got

Revision ID: file_store_0003
Revises: file_store_0002
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "file_store_0003"
down_revision = "file_store_0002"
branch_labels = None
depends_on = None

def new() -> tuple:
    return (("fs_shares", sa.Column("export_id", sa.Integer(), nullable=True)),
            ("fs_share_networks", sa.Column("last_export_id", sa.Integer(), nullable=False, server_default="0")))

def upgrade() -> None:
    conn = op.get_bind()
    for table, column in new():
        if column.name not in {c["name"] for c in inspect(conn).get_columns(table)}:
            op.add_column(table, column)
    # The worker used to number the shares it served 1, 2, 3 in the order of their ids: the same numbers again, so a client
    # that has one mounted keeps it. What it did not serve (never ready, or being deleted) comes after them.
    last = dict(conn.execute(sa.text("SELECT id, last_export_id FROM fs_share_networks")).all())
    rows = conn.execute(sa.text("SELECT id, share_network_id, ready_at, status FROM fs_shares WHERE export_id IS NULL")).all()
    for sid, net, ready, status in sorted(rows, key=lambda r: (r[2] is None or r[3] == "deleting", r[0])):
        last[net] += 1
        conn.execute(sa.text("UPDATE fs_shares SET export_id = :n WHERE id = :i"), {"n": last[net], "i": sid})
    for net, n in last.items():
        conn.execute(sa.text("UPDATE fs_share_networks SET last_export_id = :n WHERE id = :i"), {"n": n, "i": net})

def downgrade() -> None:
    for table, column in new():
        op.drop_column(table, column.name)

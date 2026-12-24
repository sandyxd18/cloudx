"""ALBs on two nodes, and statistics

Revision ID: load_balancer_0009
Revises: load_balancer_0008
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "load_balancer_0009"
down_revision = "load_balancer_0008"
branch_labels = None
depends_on = None

S, I, B = sa.String, sa.Integer, sa.BigInteger


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(inspect(bind).get_table_names())
    for table, columns in {
        "lb_load_balancers": [sa.Column("topology", S(), nullable=False, server_default="SINGLE"), sa.Column("wanted_host", S()), sa.Column("wanted_at", sa.DateTime())],
        "lb_agent_hosts": [sa.Column("standby", sa.Boolean(), nullable=False, server_default=sa.false())],
    }.items():
        have = {c["name"] for c in inspect(bind).get_columns(table)}
        for column in columns:
            if column.name not in have:
                op.add_column(table, column)
    if "lb_sides" not in tables:
        op.create_table(
            "lb_sides", sa.Column("id", S(), primary_key=True), sa.Column("load_balancer_id", S(), sa.ForeignKey("lb_load_balancers.id"), nullable=False),
            sa.Column("host", S(), nullable=False), sa.Column("port_id", S()), sa.Column("port_name", S()), sa.Column("mac", S()), sa.Column("address", S()),
            sa.Column("applied_revision", I(), nullable=False, server_default="0"), sa.Column("error", S()),
            sa.Column("stopped", sa.Boolean(), nullable=False, server_default=sa.false()), sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("load_balancer_id", "host", name="uq_lb_sides_load_balancer_id_host"))
    if "lb_statistics" not in tables:
        op.create_table(
            "lb_statistics", sa.Column("object_id", S(), primary_key=True), sa.Column("host", S(), primary_key=True), sa.Column("load_balancer_id", S(), nullable=False, index=True),
            *(sa.Column(c, B(), nullable=False, server_default="0") for c in ("active_connections", "total_connections", "requests", "errors", "bytes_in", "bytes_out")),
            sa.Column("updated_at", sa.DateTime(), nullable=False))


def downgrade() -> None:
    pass   # a downgrade never drops data

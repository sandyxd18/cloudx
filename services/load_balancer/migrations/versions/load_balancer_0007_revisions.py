"""what is wanted and what is there, and the options of listeners, pools, members and monitors

Revision ID: load_balancer_0007
Revises: load_balancer_0006
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "load_balancer_0007"
down_revision = "load_balancer_0006"
branch_labels = None
depends_on = None

S, I, B, J, F = sa.String, sa.Integer, sa.Boolean, sa.JSON, sa.false()
COLUMNS = {
    "lb_load_balancers": [("status_reason", S), ("revision", I, "1"), ("applied_revision", I, "0"), ("network_revision", I, "0"),
                          ("managed_security_group", B, F), ("delete_requested_at", sa.DateTime), ("deleted_by", J)],
    "lb_listeners": [("connection_limit", I), ("timeout_client", I), ("timeout_connect", I), ("timeout_server", I), ("insert_headers", J), ("allowed_cidrs", J)],
    "lb_pools": [("protocol_port", I), ("session_persistence", J), ("proxy_protocol", S)],
    "lb_members": [("name", S), ("backup", B, F), ("monitor_address", S), ("monitor_port", I)],
    "lb_agent_hosts": [("chassis", S)],
    "lb_health_monitors": [("http_method", S, "GET"), ("expected_codes", S)],
}


def upgrade() -> None:
    bind = op.get_bind()
    tables = inspect(bind).get_table_names()
    new = "applied_revision" not in {c["name"] for c in inspect(bind).get_columns("lb_load_balancers")}
    for table, columns in COLUMNS.items():
        have = {c["name"] for c in inspect(bind).get_columns(table)}
        for name, kind, *default in columns:
            if name not in have:
                op.add_column(table, sa.Column(name, kind(), nullable=not default, server_default=default[0] if default else None))
    if "lb_check_ports" not in tables:
        op.create_table("lb_check_ports", sa.Column("port_id", S(), primary_key=True),
                        sa.Column("load_balancer_id", S(), sa.ForeignKey("lb_load_balancers.id"), nullable=False),
                        sa.Column("subnet_id", S(), nullable=False), sa.Column("address", S(), nullable=False),
                        sa.UniqueConstraint("load_balancer_id", "subnet_id", name="uq_lb_check_ports_load_balancer_id_subnet_id"))
    if not new:
        return
    bind.execute(sa.text("UPDATE lb_load_balancers SET applied_revision = 1, network_revision = 1 WHERE provisioning_status = 'ACTIVE'"))
    # the check that these monitors made all the time, whatever they said: OVN only connects, and so did haproxy outside of HTTP listeners
    of = "FROM lb_pools p JOIN lb_load_balancers l ON l.id = p.load_balancer_id WHERE"
    bind.execute(sa.text(f"UPDATE lb_health_monitors SET type = 'UDP' WHERE type IN ('TCP', 'HTTP') AND pool_id IN (SELECT p.id {of} p.protocol = 'UDP' AND l.lb_type = 'NLB')"))
    bind.execute(sa.text(f"UPDATE lb_health_monitors SET type = 'TCP' WHERE type = 'HTTP' AND pool_id IN (SELECT p.id {of} l.lb_type = 'NLB' OR p.protocol NOT IN ('HTTP', 'HTTPS'))"))
    bind.execute(sa.text(f"UPDATE lb_health_monitors SET type = 'TCP' WHERE type = 'PING' AND pool_id IN (SELECT p.id {of} l.lb_type = 'ALB')"))


def downgrade() -> None:
    pass   # a downgrade never drops data

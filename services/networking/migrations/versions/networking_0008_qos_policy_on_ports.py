"""QoS policy on a port, DSCP marking rules

Revision ID: networking_0008
Revises: networking_0007
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "networking_0008"
down_revision = "networking_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    tables = insp.get_table_names()

    if "networking_ports" in tables:
        cols = {c["name"] for c in insp.get_columns("networking_ports")}
        if "qos_policy_id" not in cols:
            op.add_column("networking_ports", sa.Column("qos_policy_id", sa.String(), nullable=True))
            op.create_index("ix_networking_ports_qos_policy_id", "networking_ports", ["qos_policy_id"])

    if "networking_qos_dscp_rules" not in tables:
        op.create_table(
            "networking_qos_dscp_rules",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("qos_policy_id", sa.String(), sa.ForeignKey("networking_qos_policies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("dscp_mark", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )


def downgrade() -> None:
    # ponytail: drop_table only; the added column stays (SQLite cannot drop columns without batch mode)
    if "networking_qos_dscp_rules" in inspect(op.get_bind()).get_table_names():
        op.drop_table("networking_qos_dscp_rules")

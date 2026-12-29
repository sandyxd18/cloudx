"""Load balancers for Services, and a number of workers that follows the pods.

Revision ID: k8s_engine_0006
Revises: k8s_engine_0005
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa

revision = "k8s_engine_0006"
down_revision = "k8s_engine_0005"
branch_labels = None
depends_on = None

NEW = {
    "k8s_clusters": [("service_lb", sa.Boolean()), ("min_workers", sa.Integer()), ("max_workers", sa.Integer()), ("worker_size", sa.String()), ("scale_hold", sa.DateTime())],
    "k8s_nodes": [("surplus", sa.Boolean())],
}


def upgrade() -> None:
    look = sa.inspect(op.get_bind())
    for table, columns in NEW.items():
        have = {c["name"] for c in look.get_columns(table)}
        for name, kind in columns:
            if name not in have:
                op.add_column(table, sa.Column(name, kind, nullable=True))
    if not look.has_table("k8s_services"):
        op.create_table(
            "k8s_services",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("cluster_id", sa.String(), sa.ForeignKey("k8s_clusters.id"), nullable=False, index=True),
            sa.Column("uid", sa.String(), nullable=False),
            sa.Column("namespace", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("floating_network", sa.String()),
            sa.Column("spec", sa.Text(), nullable=False),
            sa.Column("gone", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("lb_id", sa.String()),
            sa.Column("address", sa.String()),
            sa.Column("applied", sa.String()),
            sa.Column("rules", sa.Text()),
            sa.Column("reason", sa.String()),
            sa.Column("created_at", sa.DateTime()),
        )


def downgrade() -> None:
    pass   # a downgrade never drops data

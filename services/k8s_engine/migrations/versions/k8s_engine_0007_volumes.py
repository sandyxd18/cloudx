"""Volumes that the pods of a cluster ask for.

Revision ID: k8s_engine_0007
Revises: k8s_engine_0006
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa

revision = "k8s_engine_0007"
down_revision = "k8s_engine_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    look = sa.inspect(op.get_bind())
    if "drop_volumes" not in {c["name"] for c in look.get_columns("k8s_clusters")}:
        op.add_column("k8s_clusters", sa.Column("drop_volumes", sa.Boolean(), nullable=True))
    if not look.has_table("k8s_volumes"):
        op.create_table(
            "k8s_volumes",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("cluster_id", sa.String(), sa.ForeignKey("k8s_clusters.id"), nullable=False, index=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("claim", sa.String()),
            sa.Column("size_gb", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime()),
            sa.UniqueConstraint("cluster_id", "name", name="uq_k8s_volumes_cluster_name"),
        )


def downgrade() -> None:
    pass   # a downgrade never drops data

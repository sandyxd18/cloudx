"""The agent of a cluster, its tokens in key-manager, and nodes that are drained.

Revision ID: k8s_engine_0004
Revises: k8s_engine_0003
Create Date: 2026-12-26
"""
from alembic import op
import sqlalchemy as sa

revision = "k8s_engine_0004"
down_revision = "k8s_engine_0003"
branch_labels = None
depends_on = None

NEW = {
    "k8s_clusters": [("key_id", sa.String()), ("join_hash", sa.String()), ("agent_hash", sa.String()), ("ca", sa.Text()), ("agent_seen_at", sa.DateTime())],
    "k8s_nodes": [("name", sa.String()), ("version", sa.String()), ("kube_ready", sa.Boolean()), ("drain_since", sa.DateTime()), ("drained", sa.Boolean())],
}


def upgrade() -> None:
    for table, columns in NEW.items():
        have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        for name, kind in columns:
            if name not in have:
                op.add_column(table, sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    pass   # a downgrade never drops data

"""Three masters, an address for the API that stays, and nodes that are replaced one at a time.

Revision ID: k8s_engine_0005
Revises: k8s_engine_0004
Create Date: 2026-12-26
"""
from alembic import op
import sqlalchemy as sa

revision = "k8s_engine_0005"
down_revision = "k8s_engine_0004"
branch_labels = None
depends_on = None

NEW = {
    "k8s_clusters": [("lb_id", sa.String()), ("pool_id", sa.String()), ("api_address", sa.String()), ("public_address", sa.String()),
                     ("floating_network", sa.String()), ("next_template_id", sa.String()), ("master_serial", sa.Integer()), ("agent_node", sa.String())],
    "k8s_nodes": [("template_id", sa.String()), ("replace", sa.Boolean()), ("emptied", sa.Boolean()), ("local_volumes", sa.Integer())],
}


def upgrade() -> None:
    for table, columns in NEW.items():
        have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        for name, kind in columns:
            if name not in have:
                op.add_column(table, sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    pass   # a downgrade never drops data

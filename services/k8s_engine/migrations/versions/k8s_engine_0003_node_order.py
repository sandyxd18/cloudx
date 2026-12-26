"""When a node was made, when a scale began, and the highest number that a worker of the cluster had.

Revision ID: k8s_engine_0003
Revises: k8s_engine_0002
Create Date: 2026-12-26
"""
import datetime

from alembic import op
import sqlalchemy as sa

revision = "k8s_engine_0003"
down_revision = "k8s_engine_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()

    def add(table: str, column: sa.Column) -> None:
        if column.name not in {c["name"] for c in sa.inspect(bind).get_columns(table)}:
            op.add_column(table, column)

    add("k8s_nodes", sa.Column("created_at", sa.DateTime()))
    add("k8s_clusters", sa.Column("scaling_since", sa.DateTime()))
    add("k8s_clusters", sa.Column("worker_serial", sa.Integer()))
    # Which numbers the workers of a cluster had is not known, only that a cluster has at most 100 of them.
    op.execute("UPDATE k8s_clusters SET worker_serial = 100 WHERE worker_serial IS NULL")
    bind.execute(sa.text("UPDATE k8s_clusters SET scaling_since = :now WHERE status = 'SCALING' AND scaling_since IS NULL")
                 .bindparams(sa.bindparam("now", datetime.datetime.utcnow(), sa.DateTime())))


def downgrade() -> None:
    pass

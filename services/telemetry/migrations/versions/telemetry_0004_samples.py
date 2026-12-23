"""samples: one row per resource and time, and their hours

Revision ID: telemetry_0004
Revises: telemetry_0003
Create Date: 2026-12-23

Idempotent. The rows of telemetry_metrics and telemetry_rollups are moved by telemetry-api, piece by piece while it runs; a
telemetry-api of before goes on working on the new schema.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import JSONB

revision = "telemetry_0004"
down_revision = "telemetry_0003"
branch_labels = None
depends_on = None

BIG = sa.BigInteger().with_variant(sa.Integer, "sqlite")
VALUES = sa.JSON().with_variant(JSONB(), "postgresql")


def _what() -> list:
    return [sa.Column("id", BIG, primary_key=True, autoincrement=True), sa.Column("resource_type", sa.String(16), nullable=False),
            sa.Column("resource_id", sa.String(64), nullable=False), sa.Column("project_id", sa.String(64), nullable=True)]


def upgrade() -> None:
    have = set(inspect(op.get_bind()).get_table_names())
    if "telemetry_samples" not in have:
        op.create_table("telemetry_samples", *_what(), sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
                        sa.Column("host", sa.String(64), nullable=True), sa.Column("metrics", VALUES, nullable=False))
        op.create_index("uq_telemetry_samples_resource", "telemetry_samples", ["resource_id", "timestamp"], unique=True)
        op.create_index("ix_telemetry_samples_project", "telemetry_samples", ["project_id", "timestamp"])
        op.create_index("ix_telemetry_samples_timestamp", "telemetry_samples", ["timestamp"])
    if "telemetry_hourly" not in have:
        op.create_table("telemetry_hourly", *_what(), sa.Column("bucket", sa.DateTime(timezone=True), nullable=False),
                        sa.Column("metrics", VALUES, nullable=False))
        op.create_index("uq_telemetry_hourly_resource", "telemetry_hourly", ["resource_id", "bucket"], unique=True)
        op.create_index("ix_telemetry_hourly_project", "telemetry_hourly", ["project_id", "bucket"])
        op.create_index("ix_telemetry_hourly_bucket", "telemetry_hourly", ["bucket"])
    if "telemetry_progress" not in have:
        op.create_table("telemetry_progress", sa.Column("name", sa.String(32), primary_key=True), sa.Column("at", sa.DateTime(timezone=True), nullable=False))


def downgrade() -> None:
    for table in ("telemetry_progress", "telemetry_hourly", "telemetry_samples"):
        op.drop_table(table)

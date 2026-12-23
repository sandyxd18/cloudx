"""segments of usage, when each kind was collected, and the history of the rates

Revision ID: billing_0002
Revises: billing_0001
Create Date: 2026-12-23

Idempotent. The records of before stay and are still on the invoices; billing-api gives each rating sheet its first rate.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "billing_0002"
down_revision = "billing_0001"
branch_labels = None
depends_on = None

BIG = sa.BigInteger().with_variant(sa.Integer, "sqlite")
OPEN = sa.text("ended_at IS NULL")


def upgrade() -> None:
    have = set(inspect(op.get_bind()).get_table_names())
    if "billing_rates" not in have:
        op.create_table("billing_rates", sa.Column("id", sa.Integer, primary_key=True),
                        sa.Column("sheet_id", sa.Integer, sa.ForeignKey("billing_rating_sheets.id", ondelete="CASCADE"), nullable=False),
                        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False), sa.Column("rate_per_unit", sa.Numeric(15, 4), nullable=False),
                        sa.Column("is_active", sa.Boolean, nullable=False))
        op.create_index("ix_billing_rates_sheet_id", "billing_rates", ["sheet_id"])
    if "billing_segments" not in have:
        op.create_table("billing_segments", sa.Column("id", BIG, primary_key=True), sa.Column("kind", sa.String(16), nullable=False),
                        sa.Column("project_id", sa.String(64), nullable=False), sa.Column("resource_type", sa.String(32), nullable=False),
                        sa.Column("resource_id", sa.String(64), nullable=False), sa.Column("resource_name", sa.String(255), nullable=True),
                        sa.Column("amount", sa.Numeric(20, 4), nullable=False), sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
                        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True))
        op.create_index("uq_billing_segments_open", "billing_segments", ["resource_type", "resource_id"], unique=True, postgresql_where=OPEN, sqlite_where=OPEN)
        op.create_index("ix_billing_segments_project", "billing_segments", ["project_id", "started_at"])
        op.create_index("ix_billing_segments_ended", "billing_segments", ["ended_at"])
    if "billing_collections" not in have:
        op.create_table("billing_collections", sa.Column("kind", sa.String(16), primary_key=True), sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False))


def downgrade() -> None:
    pass

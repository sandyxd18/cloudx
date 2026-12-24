"""budgets, whom they warn, and what they warned of

Revision ID: billing_0004
Revises: billing_0003
Create Date: 2026-12-24

Idempotent; only new tables.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "billing_0004"
down_revision = "billing_0003"
branch_labels = None
depends_on = None

TIME = sa.DateTime(timezone=True)
BIG = sa.BigInteger().with_variant(sa.Integer, "sqlite")


def _of(table: str) -> tuple:
    return sa.String(36), sa.ForeignKey(f"{table}.id", ondelete="CASCADE")


def upgrade() -> None:
    have = inspect(op.get_bind()).get_table_names()
    if "billing_budgets" not in have:
        op.create_table(
            "billing_budgets", sa.Column("id", sa.String(36), primary_key=True), sa.Column("name", sa.String(128), nullable=False),
            sa.Column("project_id", sa.String(64)), sa.Column("domain_id", sa.String(64)), sa.Column("amount", sa.Numeric(20, 4), nullable=False),
            sa.Column("basis", sa.String(16), nullable=False), sa.Column("thresholds", sa.JSON, nullable=False), sa.Column("created_at", TIME, nullable=False))
        op.create_index("ix_billing_budgets_project_id", "billing_budgets", ["project_id"])
        op.create_index("ix_billing_budgets_domain_id", "billing_budgets", ["domain_id"])
    if "billing_budget_notifications" not in have:
        op.create_table(
            "billing_budget_notifications", sa.Column("id", sa.String(36), primary_key=True), sa.Column("budget_id", *_of("billing_budgets"), nullable=False),
            sa.Column("position", sa.Integer, nullable=False), sa.Column("type", sa.String(16), nullable=False), sa.Column("url", sa.String(512)),
            sa.Column("secret", sa.String(128)), sa.Column("topic", sa.String(64)), sa.Column("topic_id", sa.String(64)), sa.Column("topic_project", sa.String(64)))
        op.create_index("ix_billing_budget_notifications_budget_id", "billing_budget_notifications", ["budget_id"])
    if "billing_budget_warnings" not in have:
        op.create_table(
            "billing_budget_warnings", sa.Column("id", BIG, primary_key=True, autoincrement=True), sa.Column("budget_id", *_of("billing_budgets"), nullable=False),
            sa.Column("month", sa.Date, nullable=False), sa.Column("threshold", sa.Integer, nullable=False), sa.Column("cost", sa.Numeric(20, 4), nullable=False),
            sa.Column("at", TIME, nullable=False), sa.UniqueConstraint("budget_id", "month", "threshold", name="uq_billing_budget_warnings"))
    if "billing_budget_deliveries" not in have:
        op.create_table(
            "billing_budget_deliveries", sa.Column("id", BIG, primary_key=True, autoincrement=True),
            sa.Column("notification_id", *_of("billing_budget_notifications"), nullable=False), sa.Column("budget_id", sa.String(36), nullable=False),
            sa.Column("body", sa.JSON, nullable=False), sa.Column("status", sa.String(16), nullable=False), sa.Column("attempts", sa.Integer, nullable=False),
            sa.Column("response_code", sa.Integer), sa.Column("last_error", sa.String(255)), sa.Column("holder", sa.String(36)), sa.Column("next_retry_at", TIME),
            sa.Column("created_at", TIME, nullable=False))
        op.create_index("ix_billing_budget_deliveries_notification_id", "billing_budget_deliveries", ["notification_id"])
        op.create_index("ix_billing_budget_deliveries_budget_id", "billing_budget_deliveries", ["budget_id"])
        op.create_index("ix_billing_budget_deliveries_due", "billing_budget_deliveries", ["status", "next_retry_at"])


def downgrade() -> None:
    pass

"""tiers, prices for one project or volume type, the settings of the cloud, currency and states of invoices

Revision ID: billing_0003
Revises: billing_0002
Create Date: 2026-12-23

Idempotent. Until now each rating sheet had a currency; the invoices there are get the one of the active sheets when
these agree, else IDR.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "billing_0003"
down_revision = "billing_0002"
branch_labels = None
depends_on = None

TIME = sa.DateTime(timezone=True)
NEW = {
    "billing_rating_sheets": [("project_id", sa.String(64)), ("volume_type", sa.String(255))],
    "billing_rates": [("tiers", sa.JSON)],
    "billing_segments": [("volume_type", sa.String(255))],
    "billing_invoices": [("issued_at", TIME), ("paid_at", TIME), ("voided_at", TIME)],
}


def upgrade() -> None:
    bind = op.get_bind()
    have = inspect(bind)
    columns = {t: {c["name"] for c in have.get_columns(t)} for t in NEW}
    for table, new in NEW.items():
        for name, kind in new:
            if name not in columns[table]:
                op.add_column(table, sa.Column(name, kind, nullable=True))
    if "currency" not in columns["billing_invoices"]:
        op.add_column("billing_invoices", sa.Column("currency", sa.String(3), nullable=False, server_default="IDR"))
        used = bind.execute(sa.text("SELECT DISTINCT currency FROM billing_rating_sheets WHERE is_active")).scalars().all()
        if len(used) == 1 and used[0]:
            bind.execute(sa.text("UPDATE billing_invoices SET currency = :c"), {"c": used[0]})
    if "billing_settings" not in have.get_table_names():
        op.create_table("billing_settings", sa.Column("id", sa.Integer, primary_key=True), sa.Column("currency", sa.String(3), nullable=False),
                        sa.Column("tax_rate", sa.Numeric(5, 4), nullable=False))


def downgrade() -> None:
    pass

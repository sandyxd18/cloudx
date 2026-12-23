"""webhooks: sent by event-api itself, subscriptions of the whole cloud

Revision ID: event_0004
Revises: event_0003
Create Date: 2026-12-23

Idempotent. An event-api or event-worker of before goes on working on the new schema.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "event_0004"
down_revision = "event_0003"
branch_labels = None
depends_on = None

SUBSCRIPTIONS, DELIVERIES = "event_webhook_subscriptions", "event_webhook_deliveries"
INDEXES = {
    "ix_event_webhook_deliveries_due": ["subscription_id", "status", "next_retry_at"],
    "ix_event_webhook_deliveries_status": ["status", "next_retry_at"],
    "ix_event_webhook_deliveries_event_id": ["event_id"],
    "ix_event_webhook_deliveries_created_at": ["created_at"],
}


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "all_projects" not in {c["name"] for c in insp.get_columns(SUBSCRIPTIONS)}:
        op.add_column(SUBSCRIPTIONS, sa.Column("all_projects", sa.Boolean(), nullable=False, server_default=sa.false()))
    if "holder" not in {c["name"] for c in insp.get_columns(DELIVERIES)}:
        op.add_column(DELIVERIES, sa.Column("holder", sa.String(36), nullable=True))
    with op.batch_alter_table(SUBSCRIPTIONS) as table:   # more than 512 characters of names
        table.alter_column("event_types", type_=sa.Text(), existing_type=sa.String(512), existing_nullable=False)
    have = {i["name"] for i in insp.get_indexes(DELIVERIES)}
    for name, columns in INDEXES.items():
        if name not in have:
            op.create_index(name, DELIVERIES, columns)


def downgrade() -> None:
    for name in INDEXES:
        op.drop_index(name, DELIVERIES)
    op.drop_column(DELIVERIES, "holder")
    op.drop_column(SUBSCRIPTIONS, "all_projects")

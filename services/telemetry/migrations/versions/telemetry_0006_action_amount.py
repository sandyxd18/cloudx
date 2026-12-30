"""alarms change a scaling group by more than one server

Revision ID: telemetry_0006
Revises: telemetry_0005
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "telemetry_0006"
down_revision = "telemetry_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    had = {c["name"] for c in inspect(op.get_bind()).get_columns("telemetry_alarm_actions")}
    with op.batch_alter_table("telemetry_alarm_actions") as t:
        for c in (sa.Column("amount", sa.Integer(), nullable=False, server_default="1"), sa.Column("unit", sa.String(8), nullable=False, server_default="servers")):
            if c.name not in had:
                t.add_column(c)


def downgrade() -> None:
    pass

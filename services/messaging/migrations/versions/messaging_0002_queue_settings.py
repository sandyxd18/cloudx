"""settings, dead-letter queues, delayed messages and counters of queues

Revision ID: messaging_0002
Revises: messaging_0001
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "messaging_0002"
down_revision = "messaging_0001"
branch_labels = None
depends_on = None


def _add(insp, table: str, *columns: sa.Column) -> None:
    have = {c["name"] for c in insp.get_columns(table)}
    for column in columns:
        if column.name not in have:
            op.add_column(table, column)


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    # every new column has a default or may be null: an API of 1.0 goes on working until it is upgraded too
    _add(insp, "msg_queues",
         sa.Column("description", sa.String(), nullable=False, server_default=""),
         sa.Column("meta", sa.JSON(), nullable=False, server_default="{}"),
         sa.Column("default_ttl", sa.Integer(), nullable=False, server_default="3600"),
         sa.Column("default_delay", sa.Integer(), nullable=False, server_default="0"),
         sa.Column("max_message_bytes", sa.Integer(), nullable=False, server_default="65536"),
         sa.Column("dead_letter_id", sa.String(), nullable=True),
         sa.Column("max_claims", sa.Integer(), nullable=True),
         sa.Column("message_count", sa.Integer(), nullable=False, server_default="0"),
         sa.Column("bytes", sa.BigInteger(), nullable=False, server_default="0"))
    _add(insp, "msg_messages",
         sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
         sa.Column("visible_at", sa.DateTime(), nullable=True),
         sa.Column("origin", sa.JSON(), nullable=True))
    for table, column in (("msg_queues", "dead_letter_id"), ("msg_messages", "expires_at")):
        if f"ix_{table}_{column}" not in {i["name"] for i in insp.get_indexes(table)}:
            op.create_index(f"ix_{table}_{column}", table, [column])
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE msg_messages ALTER COLUMN id TYPE BIGINT")
        op.execute("DO $$ BEGIN EXECUTE 'ALTER SEQUENCE ' || pg_get_serial_sequence('msg_messages', 'id') || ' AS BIGINT'; END $$")
    op.execute("UPDATE msg_messages SET size = length(CAST(body AS TEXT))")
    op.execute("UPDATE msg_queues SET message_count = (SELECT count(*) FROM msg_messages m WHERE m.queue_id = msg_queues.id), "
               "bytes = (SELECT coalesce(sum(m.size), 0) FROM msg_messages m WHERE m.queue_id = msg_queues.id)")


def downgrade() -> None:
    pass   # a downgrade never drops data

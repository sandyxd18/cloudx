"""TOTP second factor: columns on auth_users

Revision ID: auth_0010
Revises: auth_0009
Create Date: 2026-12-01

Every existing user comes out with MFA off. Only the id of the key-manager secret is stored, never the secret.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "auth_0010"
down_revision = "auth_0009"
branch_labels = None
depends_on = None

TABLE = "auth_users"
COLUMNS = (
    ("mfa_enabled", lambda: sa.Column("mfa_enabled", sa.Boolean(), nullable=False, server_default=sa.false())),
    ("mfa_secret_id", lambda: sa.Column("mfa_secret_id", sa.String(), nullable=True)),
    ("mfa_recovery", lambda: sa.Column("mfa_recovery", sa.Text(), nullable=True)),
    ("mfa_last_step", lambda: sa.Column("mfa_last_step", sa.Integer(), nullable=True)),
    ("mfa_failures", lambda: sa.Column("mfa_failures", sa.Integer(), nullable=False, server_default="0")),
    ("mfa_locked_until", lambda: sa.Column("mfa_locked_until", sa.DateTime(), nullable=True)),
)


def upgrade() -> None:
    present = {c["name"] for c in inspect(op.get_bind()).get_columns(TABLE)}
    for name, column in COLUMNS:
        if name not in present:
            op.add_column(TABLE, column())


def downgrade() -> None:
    for name, _ in COLUMNS:
        op.drop_column(TABLE, name)

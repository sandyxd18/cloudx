"""security keys (WebAuthn) as a second factor: credentials and pending challenges

Revision ID: auth_0013
Revises: auth_0012
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "auth_0013"
down_revision = "auth_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    present = set(inspect(op.get_bind()).get_table_names())
    if "auth_webauthn_credentials" not in present:
        op.create_table(
            "auth_webauthn_credentials",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("user_id", sa.String(), sa.ForeignKey("auth_users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("credential_id", sa.String(), nullable=False, unique=True),
            sa.Column("public_key", sa.Text(), nullable=False),
            sa.Column("sign_count", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_auth_webauthn_credentials_user_id", "auth_webauthn_credentials", ["user_id"])
    if "auth_webauthn_challenges" not in present:
        op.create_table(
            "auth_webauthn_challenges",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("user_id", sa.String(), sa.ForeignKey("auth_users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("purpose", sa.String(), nullable=False),
            sa.Column("challenge", sa.String(), nullable=False),
            sa.Column("data", sa.Text(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_auth_webauthn_challenges_user_id", "auth_webauthn_challenges", ["user_id"])


def downgrade() -> None:
    present = set(inspect(op.get_bind()).get_table_names())
    for table in ("auth_webauthn_challenges", "auth_webauthn_credentials"):
        if table in present:
            op.drop_table(table)

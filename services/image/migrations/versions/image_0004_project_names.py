"""image names are unique per project

Revision ID: image_0004
Revises: image_0003
Create Date: 2026-12-11

The unique index on `name` becomes a plain index and (project_id, name) is unique instead. Images without an owner
(imported by a service) are not limited by the constraint. The downgrade fails while two projects use one name.
"""
from alembic import op
from sqlalchemy import inspect

revision = "image_0004"
down_revision = "image_0003"
branch_labels = None
depends_on = None

TABLE = "image_images"
INDEX = "ix_image_images_name"
CONSTRAINT = "uq_image_images_project_name"


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if any(i["name"] == INDEX and i["unique"] for i in insp.get_indexes(TABLE)):
        op.drop_index(INDEX, table_name=TABLE)
        op.create_index(INDEX, TABLE, ["name"])
    if not any(u["name"] == CONSTRAINT for u in insp.get_unique_constraints(TABLE)):
        with op.batch_alter_table(TABLE) as batch:
            batch.create_unique_constraint(CONSTRAINT, ["project_id", "name"])


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_constraint(CONSTRAINT, type_="unique")
    op.drop_index(INDEX, table_name=TABLE)
    op.create_index(INDEX, TABLE, ["name"], unique=True)

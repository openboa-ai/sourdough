"""Add durable artifacts table for content-addressed blobs and delivery spills (19 -> 20 tables).

Revision ID: 0009_artifacts_table
Revises: 0008_durability_columns
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from sourdough.foundation.storage.schema import artifacts_table

revision = "0009_artifacts_table"
down_revision = "0008_durability_columns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "artifacts" not in set(inspector.get_table_names()):
        artifacts_table.create(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "artifacts" in set(inspector.get_table_names()):
        op.drop_table("artifacts")

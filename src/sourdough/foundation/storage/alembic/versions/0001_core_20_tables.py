"""Initial 20-table Core Company OS schema migration.

Revision ID: 0001_core_20_tables
Revises:
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

from sourdough.foundation.storage.schema import CORE_METADATA

revision = "0001_core_20_tables"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    CORE_METADATA.create_all(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    CORE_METADATA.drop_all(bind=bind, checkfirst=True)

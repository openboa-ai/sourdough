"""Add operational_signals table (#22) with active dedupe partial unique index.

Revision ID: 0011_operational_signals
Revises: 0010_approvals_and_validation
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from sourdough.foundation.storage.schema import operational_signals_table

revision = "0011_operational_signals"
down_revision = "0010_approvals_and_validation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "operational_signals" not in set(inspector.get_table_names()):
        operational_signals_table.create(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "operational_signals" in set(inspector.get_table_names()):
        op.drop_table("operational_signals")

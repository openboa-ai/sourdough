"""Durable board_state table migration (18 -> 19 Core tables, REQ-REF-15).

Revision ID: 0005_board_ack
Revises: 0004_work_centric_os
Create Date: 2026-12-05
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from sourdough.foundation.storage.schema import board_state_table

revision = "0005_board_ack"
down_revision = "0004_work_centric_os"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "board_state" not in set(inspector.get_table_names()):
        board_state_table.create(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "board_state" in set(inspector.get_table_names()):
        op.drop_table("board_state")

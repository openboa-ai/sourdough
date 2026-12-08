"""Add no_op boolean column to shifts table for quantitative scorecard observability (REQ-CW3-01).

Revision ID: 0007_shift_no_op
Revises: 0006_connector_actions_and_stream
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_shift_no_op"
down_revision = "0006_connector_actions_and_stream"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("shifts")}
    if "no_op" in cols:
        return
    if bind.dialect.name == "sqlite":
        op.add_column(
            "shifts",
            sa.Column("no_op", sa.Integer, nullable=False, server_default="0"),
        )
    else:
        op.add_column(
            "shifts",
            sa.Column("no_op", sa.Boolean, nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("shifts")}
    if "no_op" not in cols:
        return
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("shifts") as batch_op:
            batch_op.drop_column("no_op")
    else:
        op.drop_column("shifts", "no_op")

"""Add peak_context_tokens column to usage_records (ADR-36, ADR-37).

Revision ID: 0002_usage_peak_context
Revises: 0001_core_20_tables
Create Date: 2026-12-04
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from sourdough.foundation.storage.schema import INT64

revision = "0002_usage_peak_context"
down_revision = "0001_core_20_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("usage_records")}
    checks = {c["name"] for c in inspector.get_check_constraints("usage_records")}
    if "peak_context_tokens" not in cols:
        with op.batch_alter_table("usage_records") as batch_op:
            batch_op.add_column(
                sa.Column("peak_context_tokens", INT64, nullable=False, server_default="0")
            )
            if "ck_usage_peak_nonneg" not in checks:
                batch_op.create_check_constraint("ck_usage_peak_nonneg", "peak_context_tokens >= 0")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("usage_records")}
    checks = {c["name"] for c in inspector.get_check_constraints("usage_records")}
    if "peak_context_tokens" in cols:
        with op.batch_alter_table("usage_records") as batch_op:
            if "ck_usage_peak_nonneg" in checks:
                batch_op.drop_constraint("ck_usage_peak_nonneg", type_="check")
            batch_op.drop_column("peak_context_tokens")

"""Add durable budget_override_json on agents and stream_cursor columns on connectors.

Revision ID: 0008_durability_columns
Revises: 0007_shift_no_op
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_durability_columns"
down_revision = "0007_shift_no_op"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    int64_type = sa.Integer() if bind.dialect.name == "sqlite" else sa.BigInteger()

    agent_cols = {c["name"] for c in inspector.get_columns("agents")}
    if "budget_override_json" not in agent_cols:
        op.add_column("agents", sa.Column("budget_override_json", sa.Text, nullable=True))

    conn_cols = {c["name"] for c in inspector.get_columns("connectors")}
    if "stream_cursor" not in conn_cols:
        op.add_column("connectors", sa.Column("stream_cursor", sa.Text, nullable=True))
    if "stream_cursor_updated_at_ns" not in conn_cols:
        op.add_column(
            "connectors",
            sa.Column("stream_cursor_updated_at_ns", int64_type, nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    conn_cols = {c["name"] for c in inspector.get_columns("connectors")}
    if "stream_cursor_updated_at_ns" in conn_cols:
        op.drop_column("connectors", "stream_cursor_updated_at_ns")
    if "stream_cursor" in conn_cols:
        op.drop_column("connectors", "stream_cursor")

    agent_cols = {c["name"] for c in inspector.get_columns("agents")}
    if "budget_override_json" in agent_cols:
        op.drop_column("agents", "budget_override_json")

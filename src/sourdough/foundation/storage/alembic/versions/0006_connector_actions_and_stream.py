"""Add cached_actions_json and inbound_mode='stream' to connectors table (REQ-CONN-03/04).

Revision ID: 0006_connector_actions_and_stream
Revises: 0005_board_ack
Create Date: 2026-12-07
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_connector_actions_and_stream"
down_revision = "0005_board_ack"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("connectors")}
    with op.batch_alter_table("connectors", recreate="always") as batch_op:
        if "cached_actions_json" not in cols:
            batch_op.add_column(
                sa.Column("cached_actions_json", sa.Text, nullable=False, server_default="[]")
            )
        batch_op.drop_constraint("ck_connectors_inbound", type_="check")
        batch_op.create_check_constraint(
            "ck_connectors_inbound",
            "inbound_mode IN ('none', 'webhook', 'transport', 'stream')",
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("connectors")}
    bind.execute(
        sa.text("UPDATE connectors SET inbound_mode = 'none' WHERE inbound_mode = 'stream'")
    )
    with op.batch_alter_table("connectors", recreate="always") as batch_op:
        batch_op.drop_constraint("ck_connectors_inbound", type_="check")
        batch_op.create_check_constraint(
            "ck_connectors_inbound",
            "inbound_mode IN ('none', 'webhook', 'transport')",
        )
        if "cached_actions_json" in cols:
            batch_op.drop_column("cached_actions_json")

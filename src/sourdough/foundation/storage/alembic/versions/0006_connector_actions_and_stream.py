"""Add cached_actions_json, preset_id, and inbound_mode='stream' to connectors (REQ-CONN-03/04).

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


def _connectors_allows_stream(bind: sa.Connection, inspector: sa.Inspector) -> bool:
    if bind.dialect.name == "sqlite":
        row = bind.execute(
            sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'connectors'")
        ).fetchone()
        ddl = str(row[0] or "") if row else ""
        return "'stream'" in ddl
    checks = inspector.get_check_constraints("connectors")
    return any(
        c.get("name") == "ck_connectors_inbound" and "'stream'" in str(c.get("sqltext") or "")
        for c in checks
    )


def _sqlite_toggle_fk(bind: sa.Connection, *, enable: bool) -> bool:
    """Toggle SQLite PRAGMA foreign_keys outside transaction; return prior enabled flag."""
    if bind.dialect.name != "sqlite":
        return False
    row = bind.exec_driver_sql("PRAGMA foreign_keys").fetchone()
    was_on = bool(row and row[0])
    if enable and not was_on:
        bind.exec_driver_sql("PRAGMA foreign_keys = ON")
    elif not enable and was_on:
        bind.exec_driver_sql("PRAGMA foreign_keys = OFF")
    return was_on


def _assert_sqlite_fk_integrity(bind: sa.Connection) -> None:
    if bind.dialect.name != "sqlite":
        return
    violations = bind.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"SQLite foreign_key_check failed in migration 0006: {violations}")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("connectors")}
    has_stream = _connectors_allows_stream(bind, inspector)

    if "cached_actions_json" in cols and "preset_id" in cols and has_stream:
        return

    if "cached_actions_json" in cols and has_stream and "preset_id" not in cols:
        op.add_column("connectors", sa.Column("preset_id", sa.Text, nullable=True))
        return

    if bind.dialect.name != "sqlite":
        if "cached_actions_json" not in cols:
            op.add_column(
                "connectors",
                sa.Column("cached_actions_json", sa.Text, nullable=False, server_default="[]"),
            )
        if "preset_id" not in cols:
            op.add_column("connectors", sa.Column("preset_id", sa.Text, nullable=True))
        if not has_stream:
            op.drop_constraint("ck_connectors_inbound", "connectors", type_="check")
            op.create_check_constraint(
                "ck_connectors_inbound",
                "connectors",
                "inbound_mode IN ('none', 'webhook', 'transport', 'stream')",
            )
        return

    fk_was_on = _sqlite_toggle_fk(bind, enable=False)
    try:
        with op.batch_alter_table("connectors", recreate="always") as batch_op:
            if "cached_actions_json" not in cols:
                batch_op.add_column(
                    sa.Column("cached_actions_json", sa.Text, nullable=False, server_default="[]")
                )
            if "preset_id" not in cols:
                batch_op.add_column(sa.Column("preset_id", sa.Text, nullable=True))
            batch_op.drop_constraint("ck_connectors_inbound", type_="check")
            batch_op.create_check_constraint(
                "ck_connectors_inbound",
                "inbound_mode IN ('none', 'webhook', 'transport', 'stream')",
            )
        _assert_sqlite_fk_integrity(bind)
    finally:
        if fk_was_on:
            _sqlite_toggle_fk(bind, enable=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("connectors")}
    bind.execute(
        sa.text("UPDATE connectors SET inbound_mode = 'none' WHERE inbound_mode = 'stream'")
    )
    if bind.dialect.name != "sqlite":
        op.drop_constraint("ck_connectors_inbound", "connectors", type_="check")
        op.create_check_constraint(
            "ck_connectors_inbound",
            "connectors",
            "inbound_mode IN ('none', 'webhook', 'transport')",
        )
        if "preset_id" in cols:
            op.drop_column("connectors", "preset_id")
        if "cached_actions_json" in cols:
            op.drop_column("connectors", "cached_actions_json")
        return

    fk_was_on = _sqlite_toggle_fk(bind, enable=False)
    try:
        with op.batch_alter_table("connectors", recreate="always") as batch_op:
            batch_op.drop_constraint("ck_connectors_inbound", type_="check")
            batch_op.create_check_constraint(
                "ck_connectors_inbound",
                "inbound_mode IN ('none', 'webhook', 'transport')",
            )
            if "preset_id" in cols:
                batch_op.drop_column("preset_id")
            if "cached_actions_json" in cols:
                batch_op.drop_column("cached_actions_json")
        _assert_sqlite_fk_integrity(bind)
    finally:
        if fk_was_on:
            _sqlite_toggle_fk(bind, enable=True)

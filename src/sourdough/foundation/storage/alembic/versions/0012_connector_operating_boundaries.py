"""Replace connectors.environment with ledger_authority and target_binding_json.

Revision ID: 0012_connector_operating_boundaries
Revises: 0011_operational_signals
Create Date: 2026-12-09
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "0012_connector_operating_boundaries"
down_revision = "0011_operational_signals"
branch_labels = None
depends_on = None

_LEDGER_AUTHORITY_CHECK = "ledger_authority IN ('none', 'simulated', 'authoritative')"
_ENV_CHECK = "environment IN ('sandbox', 'test', 'live')"
_ENV_TO_AUTHORITY = {"sandbox": "none", "test": "simulated", "live": "authoritative"}
_AUTHORITY_TO_ENV = {"none": "sandbox", "simulated": "test", "authoritative": "live"}


def _sqlite_toggle_fk(bind: sa.Connection, *, enable: bool) -> bool:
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
        raise RuntimeError(f"SQLite foreign_key_check failed in migration 0012: {violations}")


def _backfill_ledger_authority(bind: sa.Connection) -> None:
    rows = bind.execute(
        sa.text("SELECT connector_id, environment, config_json FROM connectors")
    ).fetchall()
    for cid, env_val, cfg_json in rows:
        has_fin = "financial.settled" in str(cfg_json or "")
        if env_val == "live" and has_fin:
            authority = "authoritative"
        elif env_val == "test" and has_fin:
            authority = "simulated"
        else:
            authority = "none"
        bind.execute(
            sa.text(
                "UPDATE connectors SET ledger_authority = :auth, target_binding_json = '{}' "
                "WHERE connector_id = :cid"
            ),
            {"auth": authority, "cid": cid},
        )


def _has_check_constraint(bind: sa.Connection, inspector: sa.Inspector, name: str) -> bool:
    if bind.dialect.name == "sqlite":
        row = bind.execute(
            sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'connectors'")
        ).fetchone()
        return name in str(row[0] or "") if row else False
    return any(c.get("name") == name for c in inspector.get_check_constraints("connectors"))


def _rewrite_connectors_constraints(
    bind: sa.Connection,
    *,
    drop_cols: tuple[str, ...],
    drop_check: str | None,
    add_check: tuple[str, str] | None,
) -> None:
    if bind.dialect.name != "sqlite":
        if drop_check:
            op.drop_constraint(drop_check, "connectors", type_="check")
        for col in drop_cols:
            op.drop_column("connectors", col)
        if add_check:
            op.create_check_constraint(add_check[0], "connectors", add_check[1])
        return
    fk_was_on = _sqlite_toggle_fk(bind, enable=False)
    try:
        with op.batch_alter_table("connectors", recreate="always") as batch_op:
            if drop_check:
                batch_op.drop_constraint(drop_check, type_="check")
            for col in drop_cols:
                batch_op.drop_column(col)
            if add_check:
                batch_op.create_check_constraint(add_check[0], add_check[1])
        _assert_sqlite_fk_integrity(bind)
    finally:
        if fk_was_on:
            _sqlite_toggle_fk(bind, enable=True)


def _translate_condition_value(val: Any, mapping: Mapping[str, str]) -> Any:
    if isinstance(val, str):
        return mapping.get(val, val)
    if not isinstance(val, dict):
        return val
    out: dict[str, Any] = {}
    for op_key, op_val in val.items():
        if op_key in {"eq", "neq"} and isinstance(op_val, str):
            out[op_key] = mapping.get(op_val, op_val)
        elif op_key in {"in", "not_in"} and isinstance(op_val, list):
            seen: list[Any] = []
            for item in op_val:
                mapped = mapping.get(item, item) if isinstance(item, str) else item
                if mapped not in seen:
                    seen.append(mapped)
            out[op_key] = seen
        else:
            out[op_key] = op_val
    return out


def _migrate_policy_statement_conditions(
    bind: sa.Connection, inspector: sa.Inspector, *, downgrade: bool = False
) -> None:
    if "policy_statements" not in set(inspector.get_table_names()):
        return
    src_key, dst_key = ("ledger_authority", "env") if downgrade else ("env", "ledger_authority")
    mapping = _AUTHORITY_TO_ENV if downgrade else _ENV_TO_AUTHORITY
    rows = bind.execute(
        sa.text("SELECT statement_id, condition_json FROM policy_statements")
    ).fetchall()
    for sid, raw_cond in rows:
        if not raw_cond or src_key not in str(raw_cond):
            continue
        try:
            parsed = json.loads(str(raw_cond))
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict) or src_key not in parsed or dst_key in parsed:
            continue
        parsed[dst_key] = _translate_condition_value(parsed.pop(src_key), mapping)
        bind.execute(
            sa.text("UPDATE policy_statements SET condition_json = :cj WHERE statement_id = :sid"),
            {"cj": json.dumps(parsed, sort_keys=True), "sid": sid},
        )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    _migrate_policy_statement_conditions(bind, inspector, downgrade=False)
    if "connectors" not in set(inspector.get_table_names()):
        return
    cols = {c["name"] for c in inspector.get_columns("connectors")}
    has_env = "environment" in cols
    has_ck_auth = _has_check_constraint(bind, inspector, "ck_connectors_ledger_authority")
    has_ck_env = _has_check_constraint(bind, inspector, "ck_connectors_env")

    if (
        "ledger_authority" in cols
        and "target_binding_json" in cols
        and not has_env
        and has_ck_auth
        and not has_ck_env
    ):
        return
    if "ledger_authority" not in cols:
        op.add_column(
            "connectors",
            sa.Column("ledger_authority", sa.Text(), nullable=False, server_default="none"),
        )
    if "target_binding_json" not in cols:
        op.add_column(
            "connectors",
            sa.Column("target_binding_json", sa.Text(), nullable=False, server_default="{}"),
        )
    if has_env:
        _backfill_ledger_authority(bind)
    _rewrite_connectors_constraints(
        bind,
        drop_cols=("environment",) if has_env else (),
        drop_check="ck_connectors_env" if has_ck_env else None,
        add_check=None
        if has_ck_auth
        else ("ck_connectors_ledger_authority", _LEDGER_AUTHORITY_CHECK),
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    _migrate_policy_statement_conditions(bind, inspector, downgrade=True)
    if "connectors" not in set(inspector.get_table_names()):
        return
    cols = {c["name"] for c in inspector.get_columns("connectors")}
    has_ck_auth = _has_check_constraint(bind, inspector, "ck_connectors_ledger_authority")
    has_ck_env = _has_check_constraint(bind, inspector, "ck_connectors_env")

    if "environment" not in cols:
        op.add_column(
            "connectors",
            sa.Column("environment", sa.Text(), nullable=False, server_default="sandbox"),
        )
    if "ledger_authority" in cols:
        bind.execute(
            sa.text(
                "UPDATE connectors SET environment = CASE ledger_authority "
                "WHEN 'authoritative' THEN 'live' "
                "WHEN 'simulated' THEN 'test' "
                "ELSE 'sandbox' END"
            )
        )
    drop_cols = tuple(c for c in ("ledger_authority", "target_binding_json") if c in cols)
    _rewrite_connectors_constraints(
        bind,
        drop_cols=drop_cols,
        drop_check="ck_connectors_ledger_authority" if has_ck_auth else None,
        add_check=None if has_ck_env else ("ck_connectors_env", _ENV_CHECK),
    )

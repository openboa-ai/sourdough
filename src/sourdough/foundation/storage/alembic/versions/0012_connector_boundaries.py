"""Replace connectors.environment with ledger_authority and target_binding_json.

Revision ID: 0012_connector_boundaries
Revises: 0011_operational_signals
Create Date: 2026-12-09
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import NamedTuple

import sqlalchemy as sa
from alembic import op

revision = "0012_connector_boundaries"
down_revision = "0011_operational_signals"
branch_labels = None
depends_on = None

_LEDGER_AUTHORITY_CHECK = "ledger_authority IN ('none', 'simulated', 'authoritative')"
_ENV_CHECK = "environment IN ('sandbox', 'test', 'live')"
_ENV_TO_AUTHORITY = {"sandbox": "none", "test": "simulated", "live": "authoritative"}
_AUTHORITY_TO_ENV = {"none": "sandbox", "simulated": "test", "authoritative": "live"}
_COMPANION_DENY_PREFIX = "mig0012_deny_"
_COMPANION_REQAP_PREFIX = "mig0012_reqap_"
_LEGACY_LIVE_MARKER_SCOPE = "mig0012:legacy_live_connectors"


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


def _compute_connector_backfill(bind: sa.Connection) -> list[tuple[str, str, str, str]]:
    """Return (connector_id, name, old_environment, new_ledger_authority) for all connectors."""
    rows = bind.execute(
        sa.text("SELECT connector_id, name, environment, config_json FROM connectors")
    ).fetchall()
    planned: list[tuple[str, str, str, str]] = []
    for cid, name, env_val, cfg_json in rows:
        has_fin = "financial.settled" in str(cfg_json or "")
        if env_val == "live" and has_fin:
            authority = "authoritative"
        elif env_val == "test" and has_fin:
            authority = "simulated"
        else:
            authority = "none"
        planned.append((str(cid), str(name), str(env_val), authority))
    return planned


def _apply_ledger_authority_backfill(
    bind: sa.Connection, planned: Sequence[tuple[str, str, str, str]]
) -> None:
    for cid, _name, _old_env, authority in planned:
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


class _StatementRowMeta(NamedTuple):
    statement_id: str
    policy_id: str
    effect: str
    action_pattern: str
    resource_pattern: str


class _BoundaryRemapInput(NamedTuple):
    row_meta: _StatementRowMeta
    old_rule: object
    new_rule: object
    parsed: dict[str, object]
    remapped: Sequence[tuple[str, str, str]]


def _rule_matches(rule: object, value: str) -> bool:
    if isinstance(rule, str):
        return value == rule
    if not isinstance(rule, Mapping) or not rule:
        return False
    for op_key, op_val in rule.items():
        if op_key == "eq" and value != op_val:
            return False
        if op_key == "neq" and value == op_val:
            return False
        if op_key == "in" and (not isinstance(op_val, list) or value not in op_val):
            return False
        if op_key == "not_in" and (not isinstance(op_val, list) or value in op_val):
            return False
        if op_key == "prefix" and (not isinstance(op_val, str) or not value.startswith(op_val)):
            return False
        if op_key not in {"eq", "neq", "in", "not_in", "prefix"}:
            return False
    return True


def _translate_condition_value(val: object, mapping: Mapping[str, str]) -> object:
    if isinstance(val, str):
        return mapping.get(val, val)
    if not isinstance(val, dict):
        return val
    if "prefix" in val:
        matched = list(dict.fromkeys(mapping[k] for k in mapping if _rule_matches(val, k)))
        return {"in": matched}
    out: dict[str, object] = {}
    for op_key, op_val in val.items():
        if op_key in {"eq", "neq"} and isinstance(op_val, str):
            out[op_key] = mapping.get(op_val, op_val)
        elif op_key in {"in", "not_in"} and isinstance(op_val, list):
            seen: list[object] = []
            for item in op_val:
                mapped = mapping.get(item, item) if isinstance(item, str) else item
                if mapped not in seen:
                    seen.append(mapped)
            out[op_key] = seen
        else:
            out[op_key] = op_val
    return out


def _exclude_connectors_in_condition(parsed: dict[str, object], excluded: list[str]) -> None:
    """Narrow a grant/approval condition so remapped connectors stay denied."""
    existing = parsed.get("connector_name")
    if existing is None:
        parsed["connector_name"] = {"not_in": excluded}
        return
    if isinstance(existing, str):
        parsed["connector_name"] = {"eq": existing, "not_in": excluded}
        return
    if isinstance(existing, dict):
        updated = dict(existing)
        prev_not_in = updated.get("not_in")
        merged = list(prev_not_in) if isinstance(prev_not_in, list) else []
        for name in excluded:
            if name not in merged:
                merged.append(name)
        updated["not_in"] = sorted(merged)
        parsed["connector_name"] = updated


def _build_companion_deny_condition(
    parsed: Mapping[str, object], unprotected: list[str]
) -> dict[str, object] | None:
    """Build condition_json for a companion deny statement preserving legacy env denials."""
    companion = dict(parsed)
    companion.pop("ledger_authority", None)
    existing = companion.get("connector_name")
    if existing is None:
        companion["connector_name"] = {"in": unprotected}
        return companion
    if isinstance(existing, str):
        return companion if existing in unprotected else None
    if isinstance(existing, Mapping):
        filtered = [name for name in unprotected if _rule_matches(existing, name)]
        if not filtered:
            return None
        companion["connector_name"] = {"in": filtered}
        return companion
    return None


def _insert_companion_restriction(
    bind: sa.Connection,
    row_meta: _StatementRowMeta,
    *,
    prefix: str,
    comp_cond: Mapping[str, object],
    existing_ids: set[str],
) -> None:
    comp_id = f"{prefix}{hashlib.sha256(row_meta.statement_id.encode('utf-8')).hexdigest()[:16]}"
    if comp_id in existing_ids:
        return
    bind.execute(
        sa.text(
            "INSERT INTO policy_statements (statement_id, policy_id, effect, "
            "action_pattern, resource_pattern, condition_json) VALUES "
            "(:sid, :pid, :eff, :act, :res, :cj)"
        ),
        {
            "sid": comp_id,
            "pid": row_meta.policy_id,
            "eff": row_meta.effect,
            "act": row_meta.action_pattern,
            "res": row_meta.resource_pattern,
            "cj": json.dumps(comp_cond, sort_keys=True),
        },
    )
    existing_ids.add(comp_id)


def _preserve_remapped_connector_boundary(
    bind: sa.Connection,
    spec: _BoundaryRemapInput,
    *,
    existing_ids: set[str],
) -> None:
    effect = spec.row_meta.effect
    orig_parsed = dict(spec.parsed)
    if effect in {"allow", "require_approval"}:
        newly_exposed = sorted(
            name
            for name, old_env, new_auth in spec.remapped
            if not _rule_matches(spec.old_rule, old_env) and _rule_matches(spec.new_rule, new_auth)
        )
        if newly_exposed:
            _exclude_connectors_in_condition(spec.parsed, newly_exposed)
    if effect in {"deny", "require_approval"}:
        unprotected = sorted(
            name
            for name, old_env, new_auth in spec.remapped
            if _rule_matches(spec.old_rule, old_env) and not _rule_matches(spec.new_rule, new_auth)
        )
        if unprotected:
            comp_cond = _build_companion_deny_condition(orig_parsed, unprotected)
            if comp_cond is not None:
                prefix = _COMPANION_DENY_PREFIX if effect == "deny" else _COMPANION_REQAP_PREFIX
                _insert_companion_restriction(
                    bind,
                    spec.row_meta,
                    prefix=prefix,
                    comp_cond=comp_cond,
                    existing_ids=existing_ids,
                )


def _parse_migratable_condition(
    raw_cond: object, src_key: str, dst_key: str
) -> dict[str, object] | None:
    if not raw_cond or src_key not in str(raw_cond):
        return None
    try:
        parsed = json.loads(str(raw_cond))
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or src_key not in parsed or dst_key in parsed:
        return None
    return {str(k): v for k, v in parsed.items()}


def _migrate_policy_statement_conditions(
    bind: sa.Connection,
    inspector: sa.Inspector,
    *,
    downgrade: bool = False,
    planned_connectors: Sequence[tuple[str, str, str, str]] = (),
) -> None:
    if "policy_statements" not in set(inspector.get_table_names()):
        return
    if downgrade:
        bind.execute(
            sa.text(
                "DELETE FROM policy_statements WHERE statement_id LIKE :deny_pfx "
                "OR statement_id LIKE :reqap_pfx"
            ),
            {
                "deny_pfx": f"{_COMPANION_DENY_PREFIX}%",
                "reqap_pfx": f"{_COMPANION_REQAP_PREFIX}%",
            },
        )
    src_key, dst_key = ("ledger_authority", "env") if downgrade else ("env", "ledger_authority")
    mapping = _AUTHORITY_TO_ENV if downgrade else _ENV_TO_AUTHORITY
    all_connectors = [
        (name, old_env, new_auth) for _cid, name, old_env, new_auth in planned_connectors
    ]
    rows = bind.execute(
        sa.text(
            "SELECT statement_id, policy_id, effect, action_pattern, resource_pattern, "
            "condition_json FROM policy_statements"
        )
    ).fetchall()
    existing_ids = {str(r[0]) for r in rows}
    for sid, policy_id, effect, action_pat, resource_pat, raw_cond in rows:
        parsed = _parse_migratable_condition(raw_cond, src_key, dst_key)
        if parsed is None:
            continue
        old_rule = parsed.pop(src_key)
        new_rule = _translate_condition_value(old_rule, mapping)
        parsed[dst_key] = new_rule

        if downgrade:
            conn_rule = parsed.get("connector_name")
            if isinstance(conn_rule, dict) and set(conn_rule.keys()) == {"not_in"}:
                parsed.pop("connector_name", None)
        elif all_connectors:
            _preserve_remapped_connector_boundary(
                bind,
                _BoundaryRemapInput(
                    row_meta=_StatementRowMeta(
                        statement_id=str(sid),
                        policy_id=str(policy_id),
                        effect=str(effect),
                        action_pattern=str(action_pat),
                        resource_pattern=str(resource_pat),
                    ),
                    old_rule=old_rule,
                    new_rule=new_rule,
                    parsed=parsed,
                    remapped=all_connectors,
                ),
                existing_ids=existing_ids,
            )

        bind.execute(
            sa.text("UPDATE policy_statements SET condition_json = :cj WHERE statement_id = :sid"),
            {"cj": json.dumps(parsed, sort_keys=True), "sid": sid},
        )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "connectors" not in tables:
        _migrate_policy_statement_conditions(bind, inspector, downgrade=False)
        return
    cols = {c["name"] for c in inspector.get_columns("connectors")}
    has_env = "environment" in cols
    has_ck_auth = _has_check_constraint(bind, inspector, "ck_connectors_ledger_authority")
    has_ck_env = _has_check_constraint(bind, inspector, "ck_connectors_env")

    planned = _compute_connector_backfill(bind) if has_env else []
    if "board_state" in tables and any(old_env == "live" for _c, _n, old_env, _a in planned):
        existing_marker = bind.execute(
            sa.text("SELECT 1 FROM board_state WHERE scope = :scope"),
            {"scope": _LEGACY_LIVE_MARKER_SCOPE},
        ).fetchone()
        if existing_marker is None:
            bind.execute(
                sa.text(
                    "INSERT INTO board_state (scope, ack_at_ns, ack_by, updated_at_ns) "
                    "VALUES (:scope, 1, 'alembic:0012', 1)"
                ),
                {"scope": _LEGACY_LIVE_MARKER_SCOPE},
            )
    _migrate_policy_statement_conditions(
        bind, inspector, downgrade=False, planned_connectors=planned
    )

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
        _apply_ledger_authority_backfill(bind, planned)
    _rewrite_connectors_constraints(
        bind,
        drop_cols=("environment",) if has_env else (),
        drop_check="ck_connectors_env" if has_ck_env else None,
        add_check=None
        if has_ck_auth
        else ("ck_connectors_ledger_authority", _LEDGER_AUTHORITY_CHECK),
    )


def _collect_migration_excluded_connectors(
    bind: sa.Connection, inspector: sa.Inspector
) -> set[str]:
    """Collect connector names guarded by 0012 exclusions so downgrade restores them fail-closed."""
    if "policy_statements" not in set(inspector.get_table_names()):
        return set()
    excluded: set[str] = set()
    rows = bind.execute(
        sa.text("SELECT statement_id, condition_json FROM policy_statements")
    ).fetchall()
    for sid, raw_cond in rows:
        if not raw_cond or "connector_name" not in str(raw_cond):
            continue
        try:
            parsed = json.loads(str(raw_cond))
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        conn_rule = parsed.get("connector_name")
        if not isinstance(conn_rule, dict):
            continue
        if str(sid).startswith((_COMPANION_DENY_PREFIX, _COMPANION_REQAP_PREFIX)) and isinstance(
            conn_rule.get("in"), list
        ):
            excluded.update(str(n) for n in conn_rule["in"] if isinstance(n, str))
        elif "ledger_authority" in parsed and isinstance(conn_rule.get("not_in"), list):
            excluded.update(str(n) for n in conn_rule["not_in"] if isinstance(n, str))
    return excluded


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "board_state" in tables:
        bind.execute(
            sa.text("DELETE FROM board_state WHERE scope = :scope"),
            {"scope": _LEGACY_LIVE_MARKER_SCOPE},
        )
    restore_live_names = _collect_migration_excluded_connectors(bind, inspector)
    _migrate_policy_statement_conditions(bind, inspector, downgrade=True)
    if "connectors" not in tables:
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
        for cname in sorted(restore_live_names):
            bind.execute(
                sa.text(
                    "UPDATE connectors SET environment = 'live' "
                    "WHERE name = :cname AND ledger_authority = 'none'"
                ),
                {"cname": cname},
            )
    drop_cols = tuple(c for c in ("ledger_authority", "target_binding_json") if c in cols)
    _rewrite_connectors_constraints(
        bind,
        drop_cols=drop_cols,
        drop_check="ck_connectors_ledger_authority" if has_ck_auth else None,
        add_check=None if has_ck_env else ("ck_connectors_env", _ENV_CHECK),
    )

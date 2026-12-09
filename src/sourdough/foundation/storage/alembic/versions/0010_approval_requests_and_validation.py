"""Add approval_requests table, work validation/budget columns, router_reason & require_approval.

Revision ID: 0010_approval_requests_and_validation
Revises: 0009_artifacts_table
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from sourdough.foundation.storage.schema import approval_requests_table

revision = "0010_approval_requests_and_validation"
down_revision = "0009_artifacts_table"
branch_labels = None
depends_on = None

_WORK_ITEM_NEW_TEXT_COLS = ("validation_spec_json", "validation_status")
_WORK_ITEM_NEW_INT_COLS = ("budget_usd_minor", "budget_tokens", "budget_max_shifts")
_WORK_ITEM_NEW_CHECK_SPECS: tuple[tuple[str, str], ...] = (
    (
        "ck_work_items_validation_status",
        "validation_status IS NULL OR validation_status IN ('pending', 'passed', 'failed')",
    ),
    ("ck_work_items_budget_usd", "budget_usd_minor IS NULL OR budget_usd_minor >= 0"),
    ("ck_work_items_budget_tokens", "budget_tokens IS NULL OR budget_tokens >= 0"),
    ("ck_work_items_budget_shifts", "budget_max_shifts IS NULL OR budget_max_shifts >= 0"),
)
_WORK_ITEM_NEW_CHECKS = tuple(name for name, _ in _WORK_ITEM_NEW_CHECK_SPECS)


def _policy_statements_allows_require_approval(
    bind: sa.Connection, inspector: sa.Inspector
) -> bool:
    if bind.dialect.name == "sqlite":
        row = bind.execute(
            sa.text(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'policy_statements'"
            )
        ).fetchone()
        ddl = str(row[0] or "") if row else ""
        return "'require_approval'" in ddl
    checks = inspector.get_check_constraints("policy_statements")
    return any(
        c.get("name") == "ck_policy_statements_effect"
        and "'require_approval'" in str(c.get("sqltext") or "")
        for c in checks
    )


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
        raise RuntimeError(f"SQLite foreign_key_check failed in migration 0010: {violations}")


def _set_policy_effect_constraint(bind: sa.Connection, *, allow_require_approval: bool) -> None:
    expr = (
        "effect IN ('allow', 'deny', 'require_approval')"
        if allow_require_approval
        else "effect IN ('allow', 'deny')"
    )
    if bind.dialect.name != "sqlite":
        op.drop_constraint("ck_policy_statements_effect", "policy_statements", type_="check")
        op.create_check_constraint("ck_policy_statements_effect", "policy_statements", expr)
        return
    fk_was_on = _sqlite_toggle_fk(bind, enable=False)
    try:
        with op.batch_alter_table("policy_statements", recreate="always") as batch_op:
            batch_op.drop_constraint("ck_policy_statements_effect", type_="check")
            batch_op.create_check_constraint("ck_policy_statements_effect", expr)
        _assert_sqlite_fk_integrity(bind)
    finally:
        if fk_was_on:
            _sqlite_toggle_fk(bind, enable=True)


def _existing_work_item_checks(bind: sa.Connection, inspector: sa.Inspector) -> set[str]:
    names = {str(c.get("name") or "") for c in inspector.get_check_constraints("work_items")}
    if bind.dialect.name == "sqlite":
        row = bind.execute(
            sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'work_items'")
        ).fetchone()
        ddl = str(row[0] or "") if row else ""
        for ck in _WORK_ITEM_NEW_CHECKS:
            if ck in ddl:
                names.add(ck)
    return names


def _add_work_item_columns_and_checks(
    bind: sa.Connection, inspector: sa.Inspector, int64_type: sa.Integer | sa.BigInteger
) -> None:
    work_cols = {c["name"] for c in inspector.get_columns("work_items")}
    missing_text = [c for c in _WORK_ITEM_NEW_TEXT_COLS if c not in work_cols]
    missing_int = [c for c in _WORK_ITEM_NEW_INT_COLS if c not in work_cols]
    existing_checks = _existing_work_item_checks(bind, inspector)
    missing_checks = [
        (name, expr) for name, expr in _WORK_ITEM_NEW_CHECK_SPECS if name not in existing_checks
    ]
    if not missing_text and not missing_int and not missing_checks:
        return
    if bind.dialect.name != "sqlite":
        for col_name in missing_text:
            op.add_column("work_items", sa.Column(col_name, sa.Text, nullable=True))
        for col_name in missing_int:
            op.add_column("work_items", sa.Column(col_name, int64_type, nullable=True))
        for ck_name, ck_expr in missing_checks:
            op.create_check_constraint(ck_name, "work_items", ck_expr)
        return
    fk_was_on = _sqlite_toggle_fk(bind, enable=False)
    try:
        with op.batch_alter_table("work_items", recreate="always") as batch_op:
            for col_name in missing_text:
                batch_op.add_column(sa.Column(col_name, sa.Text, nullable=True))
            for col_name in missing_int:
                batch_op.add_column(sa.Column(col_name, int64_type, nullable=True))
            for ck_name, ck_expr in missing_checks:
                batch_op.create_check_constraint(ck_name, ck_expr)
        _assert_sqlite_fk_integrity(bind)
    finally:
        if fk_was_on:
            _sqlite_toggle_fk(bind, enable=True)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    int64_type = sa.Integer() if bind.dialect.name == "sqlite" else sa.BigInteger()

    if "approval_requests" not in set(inspector.get_table_names()):
        approval_requests_table.create(bind=bind, checkfirst=True)

    _add_work_item_columns_and_checks(bind, inspector, int64_type)

    usage_cols = {c["name"] for c in inspector.get_columns("usage_records")}
    if "router_reason" not in usage_cols:
        op.add_column("usage_records", sa.Column("router_reason", sa.Text, nullable=True))

    if not _policy_statements_allows_require_approval(bind, inspector):
        _set_policy_effect_constraint(bind, allow_require_approval=True)


def _drop_work_item_columns(bind: sa.Connection, inspector: sa.Inspector) -> None:
    work_cols = {c["name"] for c in inspector.get_columns("work_items")}
    to_drop = [c for c in (*_WORK_ITEM_NEW_INT_COLS, *_WORK_ITEM_NEW_TEXT_COLS) if c in work_cols]
    if not to_drop:
        return
    existing_checks = _existing_work_item_checks(bind, inspector)
    if bind.dialect.name != "sqlite":
        for ck in _WORK_ITEM_NEW_CHECKS:
            if ck in existing_checks:
                op.drop_constraint(ck, "work_items", type_="check")
        for col_name in to_drop:
            op.drop_column("work_items", col_name)
        return
    fk_was_on = _sqlite_toggle_fk(bind, enable=False)
    try:
        with op.batch_alter_table("work_items", recreate="always") as batch_op:
            for ck in _WORK_ITEM_NEW_CHECKS:
                if ck in existing_checks:
                    batch_op.drop_constraint(ck, type_="check")
            for col_name in to_drop:
                batch_op.drop_column(col_name)
        _assert_sqlite_fk_integrity(bind)
    finally:
        if fk_was_on:
            _sqlite_toggle_fk(bind, enable=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "approval_requests" in set(inspector.get_table_names()):
        op.drop_table("approval_requests")

    bind.execute(
        sa.text("UPDATE policy_statements SET effect = 'deny' WHERE effect = 'require_approval'")
    )
    if _policy_statements_allows_require_approval(bind, inspector):
        _set_policy_effect_constraint(bind, allow_require_approval=False)

    usage_cols = {c["name"] for c in inspector.get_columns("usage_records")}
    if "router_reason" in usage_cols:
        fk_was_on = _sqlite_toggle_fk(bind, enable=False)
        try:
            with op.batch_alter_table("usage_records") as batch_op:
                batch_op.drop_column("router_reason")
            _assert_sqlite_fk_integrity(bind)
        finally:
            if fk_was_on:
                _sqlite_toggle_fk(bind, enable=True)

    _drop_work_item_columns(bind, inspector)

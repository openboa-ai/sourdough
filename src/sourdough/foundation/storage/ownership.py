"""AST-based SQL table write-ownership auditor across Core and External Domain zones."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

CORE_TABLE_OWNERS: Mapping[str, frozenset[str]] = {
    "principal": frozenset(
        {"company/access.py", "company/workplace.py", "company/inbox.py"}
    ),
    "role": frozenset({"company/access.py"}),
    "grant": frozenset({"company/access.py"}),
    "pause": frozenset({"company/access.py"}),
    "gateway_call": frozenset({"company/gateway.py"}),
    "inbox": frozenset({"company/inbox.py"}),
    "event": frozenset({"company/events.py"}),
    "timer": frozenset({"company/timers.py"}),
    "subscription": frozenset({"company/events.py"}),
    "channel": frozenset({"company/interactions.py"}),
    "message": frozenset({"company/interactions.py"}),
    "approval": frozenset({"company/interactions.py"}),
    "artifact": frozenset({"company/interactions.py"}),
    "journal": frozenset({"company/ledger.py"}),
    "connector": frozenset({"company/gateway.py"}),
    "domain_plugin": frozenset({"company/gateway.py"}),
}

SIDECAR_TABLE_OWNERS: Mapping[str, frozenset[str]] = {
    "memory_fts": frozenset({"company/memory_index.py"}),
    "memory_fts_file": frozenset({"company/memory_index.py"}),
}

_WRITE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+\"?([a-zA-Z_][a-zA-Z0-9_]*)\"?", re.I
    ),
    re.compile(r"\bUPDATE\s+(?:OR\s+\w+\s+)?\"?([a-zA-Z_][a-zA-Z0-9_]*)\"?", re.I),
    re.compile(r"\bDELETE\s+FROM\s+\"?([a-zA-Z_][a-zA-Z0-9_]*)\"?", re.I),
    re.compile(r"\bREPLACE\s+INTO\s+\"?([a-zA-Z_][a-zA-Z0-9_]*)\"?", re.I),
)
_DDL_PATTERN = re.compile(
    r"\b(?:CREATE\s+(?:VIRTUAL\s+)?TABLE|ALTER\s+TABLE|DROP\s+TABLE)\b",
    re.I,
)


def _extract_string_literals(tree: ast.AST) -> list[str]:
    literals: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            literals.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            parts = [
                v.value
                for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            ]
            if parts:
                literals.append(" ".join(parts))
    return literals


def audit_table_write_ownership(
    src_root: Path,
    *,
    extra_table_owners: Sequence[Mapping[str, frozenset[str]]] = (),
    ddl_allowed_modules: frozenset[str] = frozenset(
        {"foundation/storage/schema.py", "external/domains/trading/schema.py"}
    ),
) -> list[str]:
    """Return any unauthorized SQL write or inline DDL violations under src_root."""
    owners: dict[str, frozenset[str]] = {**CORE_TABLE_OWNERS, **SIDECAR_TABLE_OWNERS}
    violations: list[str] = []
    for mapping in extra_table_owners:
        for table, mods in mapping.items():
            if table in owners:
                violations.append(f"duplicate table ownership claim for '{table}'")
            else:
                owners[table] = frozenset(mods)

    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            violations.append(f"syntax error in {rel}: {exc}")
            continue
        for text in _extract_string_literals(tree):
            if _DDL_PATTERN.search(text) and rel not in ddl_allowed_modules:
                violations.append(
                    f"{rel}: inline DDL prohibited outside schema modules"
                )
            for pattern in _WRITE_PATTERNS:
                for match in pattern.finditer(text):
                    table = match.group(1)
                    if table not in owners:
                        continue
                    if rel not in owners[table]:
                        violations.append(
                            f"{rel}: unauthorized write to table '{table}' "
                            f"(allowed: {sorted(owners[table])})"
                        )
    return violations


__all__ = ["CORE_TABLE_OWNERS", "SIDECAR_TABLE_OWNERS", "audit_table_write_ownership"]

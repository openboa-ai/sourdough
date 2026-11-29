"""Core SQLite table ownership registry and static cross-domain SQL write checker.

Core owns strictly its own SQLite tables and separate-DB modules. Workload
packages (such as optional domain plugins or offline evaluators) register their
own table-ownership maps independently and are audited together with zero
overlap permitted.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

_SQL_MUTATION_RE = re.compile(
    r"\b(?:"
    r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+\"?([a-z][a-z0-9_]*)\"?(?:\s*\(|\s+VALUES\b|\s+SELECT\b|\s+DEFAULT\b)"
    r"|UPDATE(?:\s+OR\s+\w+)?\s+\"?([a-z][a-z0-9_]*)\"?\s+SET\b"
    r"|DELETE\s+FROM\s+\"?([a-z][a-z0-9_]*)\"?"
    r"|CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+(?!IF\b)\"?([a-z][a-z0-9_]*)\"?(?:\s*\(|\s+AS\b)"
    r"|ALTER\s+TABLE\s+\"?([a-z][a-z0-9_]*)\"?\s+(?:ADD|RENAME|DROP)\b"
    r"|DROP\s+TABLE(?:\s+IF\s+EXISTS)?\s+(?!IF\b)\"?([a-z][a-z0-9_]*)\"?"
    r")",
    re.IGNORECASE,
)

_SQL_DDL_RE = re.compile(
    r"\b(?:"
    r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+(?!IF\b)\"?([a-z][a-z0-9_]*)\"?(?:\s*\(|\s+AS\b)"
    r"|ALTER\s+TABLE\s+\"?([a-z][a-z0-9_]*)\"?\s+(?:ADD|RENAME|DROP)\b"
    r"|DROP\s+TABLE(?:\s+IF\s+EXISTS)?\s+(?!IF\b)\"?([a-z][a-z0-9_]*)\"?"
    r")",
    re.IGNORECASE,
)

# Core modules that manage physically separate SQLite databases outside company.sqlite.
CORE_SEPARATE_DB_MODULES: frozenset[str] = frozenset({"desk/episode_index.py"})

# Dedicated schema migration modules permitted to execute transactional table rebuild DDL.
SCHEMA_MIGRATION_MODULES: frozenset[str] = frozenset()

# Maps each Core SQLite table to the set of module paths (relative to src/sourdough/)
# authorized to execute SQL mutations against it.
CORE_TABLE_OWNERS: dict[str, frozenset[str]] = {
    # L1 storage & kernel tables
    "installed_domains": frozenset({"storage/schema.py"}),
    "audit_event": frozenset({"storage/kernel.py"}),
    "command_receipt": frozenset({"storage/kernel.py"}),
    "external_actions": frozenset({"storage/kernel.py"}),
    "company_restore_receipt": frozenset({"storage/checkpoint.py"}),
    "company_store_retired": frozenset({"storage/checkpoint.py"}),
    # L2 Work kernel tables
    "work_items": frozenset(
        {
            "work/items.py",
            "work/peer_auth.py",
            "work/conditions.py",
            "work/runs.py",
        }
    ),
    "work_runs": frozenset({"work/items.py", "work/runs.py"}),
    "work_responsibilities": frozenset({"work/responsibilities.py", "work/runs.py"}),
    "work_conditions": frozenset(
        {
            "work/responsibilities.py",
            "work/items.py",
            "work/conditions.py",
            "work/runs.py",
        }
    ),
    "work_condition_occurrences": frozenset({"work/conditions.py"}),
    "work_peer_requests": frozenset(
        {
            "work/peer_auth.py",
            "work/items.py",
            "work/runs.py",
            "work/peer_requests.py",
        }
    ),
    "work_decision": frozenset({"work/decisions.py"}),
    "work_event_cursor": frozenset({"work/conditions.py"}),
    "work_discovery_state": frozenset({"work/responsibilities.py"}),
    # L2 Finance (general ledger & accounting close) tables
    "journal_entry": frozenset({"finance/ledger.py"}),
    "journal_line": frozenset({"finance/ledger.py"}),
    "accounting_close": frozenset({"finance/close.py"}),
    # L2 Private Desk & episodic memory tables
    "private_desk": frozenset(
        {"company/onboarding.py", "desk/workspace.py", "desk/paths.py"}
    ),
    "agent_episode": frozenset({"desk/memory.py"}),
    # Separate derived episode FTS5 search index (outside company store)
    "episodes_fts": frozenset({"desk/episode_index.py"}),
    "episodes_fts_meta": frozenset({"desk/episode_index.py"}),
    # L3 Company lifecycle & staffing tables
    "company": frozenset({"company/founding.py", "storage/checkpoint.py"}),
    "agent": frozenset({"company/founding.py", "company/staffing.py"}),
    "agent_runtime_binding": frozenset(
        {
            "company/founding.py",
            "company/staffing.py",
            "company/governance/access.py",
        }
    ),
    "standing_grant": frozenset(
        {"company/founding.py", "company/staffing.py", "company/retirement.py"}
    ),
    "founding_receipt": frozenset({"company/founding.py"}),
    "staffing_authority": frozenset({"company/staffing.py"}),
    "staffing_read": frozenset({"company/staffing.py"}),
    "staffing_choice": frozenset({"company/staffing.py"}),
    "hire_receipt": frozenset({"company/staffing.py"}),
    "hire_admission_run": frozenset({"company/staffing.py"}),
    "staffing_follow_up": frozenset({"company/staffing.py"}),
    "staffing_assignment": frozenset({"company/staffing.py"}),
    "hire_onboarding": frozenset({"company/onboarding.py"}),
    "onboarding_read": frozenset({"company/onboarding.py"}),
    "onboarding_acceptance": frozenset({"company/onboarding.py"}),
    "agent_archive": frozenset({"company/retirement.py"}),
    # L3 Board Client governance, messaging, restriction & profile tables
    "board_binding": frozenset(
        {"company/governance/access.py", "company/governance/commands.py"}
    ),
    "ceo_message": frozenset({"company/governance/messaging.py"}),
    "decision_question": frozenset({"company/governance/decisions.py"}),
    "restriction_cause": frozenset({"company/governance/restrictions.py"}),
    "agent_profile": frozenset({"company/governance/access.py"}),
    # L3 Collaboration, shared custody & handoff tables
    "shared_project": frozenset({"collaboration/assets.py"}),
    "shared_publication": frozenset({"collaboration/assets.py"}),
    "project_review_brief": frozenset({"collaboration/assets.py"}),
    "project_message": frozenset({"collaboration/conversations.py"}),
    "project_delivery": frozenset({"collaboration/delivery.py"}),
    "work_handoff": frozenset({"collaboration/handoff.py"}),
    # L3 Method learning & Flow 12 evidence review tables
    "method_delta": frozenset({"learning/lifecycle.py"}),
    "method_qualification": frozenset({"learning/lifecycle.py"}),
    "method_activation": frozenset({"learning/lifecycle.py"}),
    "review_qualification": frozenset({"ops/change_review/qualification.py"}),
    "review_tool_activation": frozenset({"ops/change_review/activation.py"}),
    # L4 Shift tool receipts & scoped connector registry tables
    "tool_call_receipt": frozenset({"runtime/shift/receipts.py"}),
    "connector_binding": frozenset({"connectors/registry.py"}),
    "connector_grant": frozenset({"connectors/registry.py"}),
    "connector_admission": frozenset({"connectors/registry.py"}),
}

# Backwards-compatible aliases pointing strictly to the Core-only registries.
SEPARATE_DB_MODULES: frozenset[str] = CORE_SEPARATE_DB_MODULES
DOMAIN_TABLE_OWNERS: dict[str, frozenset[str]] = CORE_TABLE_OWNERS


def _extract_tables(source: str, pattern: re.Pattern[str]) -> set[str]:
    tree = ast.parse(source)
    tables: set[str] = set()
    for node in ast.walk(tree):
        text: str | None = None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(
                part.value
                for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
        if text is None:
            continue
        for match in pattern.finditer(text):
            name = next(group for group in match.groups() if group is not None)
            tables.add(name.lower())
    return tables


def audit_domain_write_ownership(
    src_root: Path,
    *,
    extra_table_owners: Sequence[Mapping[str, frozenset[str]]] = (),
    extra_separate_db_modules: Sequence[frozenset[str]] = (),
) -> list[str]:
    """Return unauthorized table mutations, duplicate ownership claims, or prohibited inline DDL."""
    violations: list[str] = []
    combined_owners: dict[str, frozenset[str]] = dict(CORE_TABLE_OWNERS)
    for registry in extra_table_owners:
        for table, owners in sorted(registry.items()):
            if table in combined_owners:
                violations.append(
                    f"duplicate table ownership claim for '{table}' "
                    f"(existing: {sorted(combined_owners[table])}, extra: {sorted(owners)})"
                )
            else:
                combined_owners[table] = frozenset(owners)

    separate_db_modules = set(CORE_SEPARATE_DB_MODULES)
    for mod_set in extra_separate_db_modules:
        separate_db_modules.update(mod_set)

    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        if rel == "storage/ownership.py":
            continue
        source = path.read_text(encoding="utf-8")
        mutated = _extract_tables(source, _SQL_MUTATION_RE)
        for table in sorted(mutated):
            owners = combined_owners.get(table)
            if owners is None:
                violations.append(f"{rel}: mutates unregistered table '{table}'")
            elif rel not in owners:
                violations.append(
                    f"{rel}: unauthorized mutation of table '{table}' (owners: {sorted(owners)})"
                )
        if rel not in separate_db_modules and rel not in SCHEMA_MIGRATION_MODULES:
            for ddl_table in sorted(_extract_tables(source, _SQL_DDL_RE)):
                violations.append(
                    f"{rel}: inline company-store DDL prohibited for '{ddl_table}' (declare in schema pack)"
                )
    return violations

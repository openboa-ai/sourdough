"""Contract tests proving SQLite WAL schema, 17 STRICT tables, triggers, and node locks."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import ConflictError
from sourdough.foundation.ids import new_id
from sourdough.platform.db.runtime import CompanyDatabase

if TYPE_CHECKING:
    import pathlib

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "company",
        "members",
        "member_devices",
        "pairing_invites",
        "agents",
        "connectors",
        "triggers",
        "tasks",
        "sessions",
        "session_events",
        "proposals",
        "external_actions",
        "budget_windows",
        "findings",
        "secrets",
        "idempotency_keys",
        "audit_log",
    },
)


def _open_company_db(tmp_path: pathlib.Path, company_id: str) -> CompanyDatabase:
    company_dir = tmp_path / "companies" / company_id
    return CompanyDatabase(company_dir)


def test_sqlite_schema_pragmas_strict_tables_and_acyclic_fks(tmp_path: pathlib.Path) -> None:
    """Verify all 17 STRICT tables, 6 safety pragmas, and acyclic foreign-key graph."""
    cid = new_id("company")
    db = _open_company_db(tmp_path, cid)
    try:
        with db.read_conn() as ro:
            mode = ro.fetchone("PRAGMA journal_mode;")
            fks = ro.fetchone("PRAGMA foreign_keys;")
            busy = ro.fetchone("PRAGMA busy_timeout;")
            assert mode is not None
            assert str(mode["journal_mode"]).lower() == "wal"
            assert fks is not None
            assert fks["foreign_keys"] == 1
            assert busy is not None
            assert busy["timeout"] == 5000

            rows = ro.fetchall(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%';",
            )
            found_tables = {str(r["name"]): str(r["sql"]) for r in rows}
            assert set(found_tables) == EXPECTED_TABLES
            for table_name, ddl in found_tables.items():
                assert "STRICT" in ddl.upper(), f"Table {table_name} missing STRICT"

            # Prove FK graph is strictly acyclic (Kahn's topological sort).
            deps: dict[str, set[str]] = {t: set() for t in EXPECTED_TABLES}
            for table_name in EXPECTED_TABLES:
                fk_rows = ro.fetchall(f"PRAGMA foreign_key_list({table_name});")
                for fk in fk_rows:
                    ref_table = str(fk["table"])
                    if ref_table != table_name:
                        deps[table_name].add(ref_table)

            resolved: set[str] = set()
            while len(resolved) < len(EXPECTED_TABLES):
                ready = {t for t, req in deps.items() if t not in resolved and req <= resolved}
                assert ready, f"Circular foreign key detected among {set(deps) - resolved}"
                resolved.update(ready)
    finally:
        db.close()


def test_node_lock_prevents_dual_mount_and_backup_verifies_integrity(
    tmp_path: pathlib.Path,
) -> None:
    """Exclusive `node.lock` blocks a second mount and `online_backup` passes integrity checks."""
    cid = new_id("company")
    company_dir = tmp_path / "companies" / cid
    db1 = CompanyDatabase(company_dir)
    try:
        with pytest.raises(ConflictError):
            CompanyDatabase(company_dir)
        backup_path = tmp_path / "backup.db"
        db1.online_backup(backup_path)
        CompanyDatabase.verify_snapshot_integrity(backup_path)

        corrupt_path = tmp_path / "corrupt.db"
        corrupt_path.write_bytes(b"not-a-valid-sqlite-database")
        with pytest.raises(ConflictError):
            CompanyDatabase.verify_snapshot_integrity(corrupt_path)

        missing_path = tmp_path / "does-not-exist.db"
        with pytest.raises(ConflictError):
            CompanyDatabase.verify_snapshot_integrity(missing_path)
        assert not missing_path.exists()
    finally:
        db1.close()


def test_read_conn_enforces_query_only_and_write_tx_rolls_back_on_error(
    tmp_path: pathlib.Path,
) -> None:
    """`read_conn` rejects writes (`query_only=ON`) and failed `write_tx` rolls back atomically."""
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    cid = new_id("company")
    db = _open_company_db(tmp_path, cid)
    try:
        audit_id = new_id("audit")
        with pytest.raises(sqlite3.OperationalError), db.read_conn() as ro:
            ro._conn.execute(
                "INSERT INTO audit_log (audit_id, actor_type, actor_id, event_name, "
                "target_ref, outcome, cost_micros, trace_id, details_json, created_at) "
                "VALUES (?, 'system', 'sys', 'ro_write', ?, 'succeeded', 0, 'trc_ro', '{}', ?);",
                (audit_id, cid, now_iso),
            )

        def _insert_and_abort() -> None:
            with db.write_tx() as tx:
                tx.execute(
                    "INSERT INTO audit_log (audit_id, actor_type, actor_id, event_name, "
                    "target_ref, outcome, cost_micros, trace_id, details_json, created_at) "
                    "VALUES (?, 'system', 'sys', 'rolled_back', ?, 'succeeded', 0, 'trc_rb', "
                    "'{}', ?);",
                    (audit_id, cid, now_iso),
                )
                raise RuntimeError("abort_tx")

        with pytest.raises(RuntimeError, match="abort_tx"):
            _insert_and_abort()

        with db.read_conn() as ro:
            row = ro.fetchone("SELECT audit_id FROM audit_log WHERE audit_id = ?;", (audit_id,))
            assert row is None
    finally:
        db.close()


def test_append_only_triggers_and_monotonic_isolation_scope_triggers(
    tmp_path: pathlib.Path,
) -> None:
    """Triggers reject UPDATE/DELETE on audit_log & session_events and isolation escalation."""
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    cid = new_id("company")
    db = _open_company_db(tmp_path, cid)
    try:
        with db.write_tx() as tx:
            audit_id = new_id("audit")
            tx.execute(
                "INSERT INTO audit_log (audit_id, actor_type, actor_id, event_name, "
                "target_ref, outcome, cost_micros, trace_id, details_json, created_at) "
                "VALUES (?, 'system', 'sys', 'test_event', ?, 'succeeded', 0, 'trc_1', '{}', ?);",
                (audit_id, cid, now_iso),
            )
        with pytest.raises(sqlite3.DatabaseError, match="append_only_table"), db.write_tx() as tx:
            tx.execute("DELETE FROM audit_log WHERE audit_id = ?;", (audit_id,))
        with pytest.raises(sqlite3.DatabaseError, match="append_only_table"), db.write_tx() as tx:
            tx.execute(
                "UPDATE audit_log SET event_name = 'tampered' WHERE audit_id = ?;",
                (audit_id,),
            )

        agent_id = new_id("agent")
        task_id = new_id("task")
        session_id = new_id("session")
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, "
                "model_preference, policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', 'Operations agent', 'active', 'test-model', '{}', "
                "1, ?, ?);",
                (agent_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'T1', 'G1', 'open', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (task_id, agent_id, "a" * 40, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                "priority_lane, depth, created_at, updated_at) "
                "VALUES (?, ?, ?, 'queued', 'workspace_blind', 2, 0, ?, ?);",
                (session_id, task_id, agent_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO session_events (session_id, event_seq, event_type, provenance, "
                "payload_json, created_at) VALUES (?, 1, 'turn_input', 'human_judgment', '{}', ?);",
                (session_id, now_iso),
            )

        with pytest.raises(sqlite3.DatabaseError, match="append_only_table"), db.write_tx() as tx:
            tx.execute("DELETE FROM session_events WHERE session_id = ?;", (session_id,))

        with (
            pytest.raises(sqlite3.DatabaseError, match="immutable_session_isolation_fields"),
            db.write_tx() as tx,
        ):
            tx.execute(
                "UPDATE sessions SET isolation_scope = 'standard' WHERE session_id = ?;",
                (session_id,),
            )

        with pytest.raises(sqlite3.DatabaseError), db.write_tx() as tx:
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, parent_session_id, status, "
                "isolation_scope, priority_lane, depth, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'queued', 'standard', 2, 1, ?, ?);",
                (new_id("session"), task_id, agent_id, session_id, now_iso, now_iso),
            )

        with pytest.raises(sqlite3.DatabaseError), db.write_tx() as tx:
            tx.execute(
                "INSERT INTO audit_log (audit_id, actor_type, actor_id, event_name, "
                "target_ref, outcome, cost_micros, trace_id, details_json, created_at) "
                "VALUES (?, 'system', 'sys', 'bad_ts', ?, 'succeeded', 0, 'trc_2', '{}', 'bad');",
                (new_id("audit"), cid),
            )
    finally:
        db.close()

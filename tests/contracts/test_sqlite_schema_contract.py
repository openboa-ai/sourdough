"""Contract tests proving SQLite WAL schema, STRICT tables, triggers, and node locks."""

from __future__ import annotations

import contextlib
import importlib.resources
import sqlite3
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.runtime.continuity_store import list_verified_child_exports, record_session_exports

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
        "trigger_inputs",
        "tasks",
        "task_publications",
        "sessions",
        "session_events",
        "session_exports",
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
    """Verify all STRICT tables, mandatory safety pragmas, and acyclic foreign-key graph."""
    cid = new_id("company")
    db = _open_company_db(tmp_path, cid)
    try:
        ready, version = db.check_readiness()
        assert ready is True
        assert version == 2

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

            tables_res = ro.fetch_bounded(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%';",
                max_rows=50,
            )
            assert tables_res.coverage_complete is True
            assert tables_res.has_more is False
            found_tables = {str(r["name"]): str(r["sql"]) for r in tables_res.items}
            assert set(found_tables) == EXPECTED_TABLES
            for table_name, ddl in found_tables.items():
                assert "STRICT" in ddl.upper(), f"Table {table_name} missing STRICT"

            # Prove FK graph is strictly acyclic (Kahn's topological sort).
            deps: dict[str, set[str]] = {t: set() for t in EXPECTED_TABLES}
            for table_name in EXPECTED_TABLES:
                fk_res = ro.fetch_bounded(f"PRAGMA foreign_key_list({table_name});", max_rows=50)
                assert fk_res.coverage_complete is True
                for fk in fk_res.items:
                    ref_table = str(fk["table"])
                    if ref_table != table_name:
                        deps[table_name].add(ref_table)

            resolved: set[str] = set()
            while len(resolved) < len(EXPECTED_TABLES):
                ready_tables = {
                    t for t, req in deps.items() if t not in resolved and req <= resolved
                }
                assert ready_tables, f"Circular foreign key detected among {set(deps) - resolved}"
                resolved.update(ready_tables)
    finally:
        db.close()


def test_trigger_inputs_upgrade_preserves_work_and_delivery_history(tmp_path: pathlib.Path) -> None:
    """Upgrade existing work without inventing events and retain receipts on trigger deletion."""
    initial = importlib.resources.files("sourdough.platform.db") / "migrations" / "0001_initial.sql"
    stamp = "2026-12-01T12:00:00.123456Z"
    with contextlib.closing(sqlite3.connect(tmp_path / "state.db")) as old, old:
        old.executescript(initial.read_text(encoding="utf-8"))
        old.execute("PRAGMA user_version = 1;")
        old.execute(
            "INSERT INTO agents (agent_id, slug, name, model_preference, created_at, updated_at) "
            "VALUES ('agt_ops', 'ops', 'Ops', 'test-model', ?, ?);",
            (stamp, stamp),
        )
        old.execute(
            "INSERT INTO connectors (connector_id, slug, kind, config_json, created_at, "
            "updated_at) VALUES ('con_orders', 'orders', 'channel', '{}', ?, ?);",
            (stamp, stamp),
        )
        old.execute(
            "INSERT INTO triggers (trigger_id, owner_agent_id, connector_id, kind, spec_json, "
            "coalesced_since, created_at, updated_at) "
            "VALUES ('trg_orders', 'agt_ops', 'con_orders', 'event', '{}', ?, ?, ?);",
            (stamp, stamp, stamp),
        )
        old.execute(
            "INSERT INTO tasks (task_id, trigger_id, owner_agent_id, title, git_branch, "
            "created_at, updated_at) VALUES ('tsk_orders', 'trg_orders', 'agt_ops', 'Review', "
            "'task/tsk_orders', ?, ?);",
            (stamp, stamp),
        )

    insert = (
        "INSERT INTO trigger_inputs (trigger_id, source, received_at, body) "
        "VALUES ('trg_orders', 'orders', ?, ?);"
    )
    with contextlib.closing(CompanyDatabase(tmp_path)) as db:
        assert db.check_readiness() == (True, 2)
        with db.write_tx() as tx:
            assert tx.fetchone("SELECT 1 FROM trigger_inputs LIMIT 1;") is None
            prior = tx.fetchone("SELECT coalesced_since FROM triggers LIMIT 1;")
            assert prior == {"coalesced_since": stamp}
            tx.execute(insert, (stamp, "request"))
            tx.execute(insert, (stamp, "correction"))
        with pytest.raises(sqlite3.IntegrityError), db.write_tx() as tx:
            tx.execute(insert, ("2026-12-01T12:00:00Z", "invalid timestamp"))
        with pytest.raises(sqlite3.IntegrityError), db.write_tx() as tx:
            tx.execute("DELETE FROM triggers WHERE trigger_id = 'trg_orders';")

    with contextlib.closing(CompanyDatabase(tmp_path)) as reopened, reopened.write_tx() as tx:
        pending = tx.fetch_bounded(
            "SELECT body FROM trigger_inputs WHERE trigger_id = 'trg_orders' "
            "AND delivered_task_id IS NULL ORDER BY input_id;",
            max_rows=2,
        )
        assert pending.coverage_complete
        assert pending.items == ({"body": "request"}, {"body": "correction"})
        tx.execute("UPDATE trigger_inputs SET delivered_task_id = 'tsk_orders';")
        tx.execute("DELETE FROM triggers WHERE trigger_id = 'trg_orders';")
        retained = tx.fetchone(
            "SELECT COUNT(*) AS n FROM trigger_inputs WHERE trigger_id IS NULL "
            "AND delivered_task_id = 'tsk_orders';"
        )
        assert retained == {"n": 2}
        cols = {
            str(r["name"])
            for r in tx.fetch_bounded("PRAGMA table_info(session_events);", max_rows=30).items
        }
        assert {"input_kind", "turn_start_event_seq", "workspace_sha"} <= cols
        assert tx.fetchone("SELECT COUNT(*) AS n FROM session_exports;") == {"n": 0}
        assert tx.fetchone("SELECT COUNT(*) AS n FROM task_publications;") == {"n": 0}
        plan_rows = tx.fetch_bounded(
            "EXPLAIN QUERY PLAN UPDATE task_publications SET state = 'settled' "
            "WHERE session_id = ? AND tool_call_id = ? AND state = 'settling';",
            ("ses_x", "tc_x"),
            max_rows=10,
        ).items
        assert any("idx_task_publications_settling" in str(r.get("detail", "")) for r in plan_rows)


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


def test_bounded_reads_query_only_and_write_tx_rollback(tmp_path: pathlib.Path) -> None:
    """Bounded reads report truncation, `read_conn` blocks writes, and `write_tx` rolls back."""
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

        with db.write_tx() as tx:
            for idx in range(3):
                tx.execute(
                    "INSERT INTO audit_log (audit_id, actor_type, actor_id, event_name, "
                    "target_ref, outcome, cost_micros, trace_id, details_json, created_at) "
                    "VALUES (?, 'system', 'sys', ?, ?, 'succeeded', 0, 'trc_b', '{}', ?);",
                    (new_id("audit"), f"ev_{idx}", cid, now_iso),
                )
            tx_partial = tx.fetch_bounded("SELECT audit_id FROM audit_log;", max_rows=2)
            assert len(tx_partial.items) == 2
            assert tx_partial.has_more is True
            assert tx_partial.coverage_complete is False
            with pytest.raises(ValidationError):
                tx.fetch_bounded("SELECT audit_id FROM audit_log;", max_rows=0)

        with db.read_conn() as ro:
            assert (
                ro.fetchone("SELECT audit_id FROM audit_log WHERE audit_id = ?;", (audit_id,))
                is None
            )
            ro_partial = ro.fetch_bounded("SELECT audit_id FROM audit_log;", max_rows=2)
            assert len(ro_partial.items) == 2
            assert ro_partial.has_more is True
            assert ro_partial.coverage_complete is False

            ro_full = ro.fetch_bounded("SELECT audit_id FROM audit_log;", max_rows=3)
            assert len(ro_full.items) == 3
            assert ro_full.has_more is False
            assert ro_full.coverage_complete is True
            with pytest.raises(ValidationError):
                ro.fetch_bounded("SELECT audit_id FROM audit_log;", max_rows=0)
    finally:
        db.close()


def test_append_only_triggers_and_monotonic_isolation_scope_triggers(
    tmp_path: pathlib.Path,
) -> None:
    """Triggers reject UPDATE/DELETE/REPLACE on append-only tables and isolation bypasses."""
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    cid = new_id("company")
    db = _open_company_db(tmp_path, cid)
    try:
        with db.write_tx() as tx:
            rt = tx.fetchone("PRAGMA recursive_triggers;")
            assert rt is not None
            assert rt["recursive_triggers"] == 1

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
        with pytest.raises(sqlite3.DatabaseError, match="append_only_table"), db.write_tx() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO audit_log (audit_id, actor_type, actor_id, event_name, "
                "target_ref, outcome, cost_micros, trace_id, details_json, created_at) "
                "VALUES (?, 'system', 'sys', 'replaced', ?, 'succeeded', 0, 'trc_r', '{}', ?);",
                (audit_id, cid, now_iso),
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
        with pytest.raises(sqlite3.DatabaseError, match="append_only_table"), db.write_tx() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO session_events "
                "(session_id, event_seq, event_type, provenance, payload_json, created_at) "
                "VALUES (?, 1, 'system_notice', 'human_judgment', '{}', ?);",
                (session_id, now_iso),
            )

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

        # Child-before-parent multi-row INSERT must fail closed rather than bypassing triggers!
        parent_late = new_id("session")
        child_early = new_id("session")
        with (
            pytest.raises(sqlite3.DatabaseError, match="missing_parent_session"),
            db.write_tx() as tx,
        ):
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, parent_session_id, status, "
                "isolation_scope, priority_lane, depth, created_at, updated_at) VALUES "
                "(?, ?, ?, ?, 'queued', 'read_only', 2, 1, ?, ?), "
                "(?, ?, ?, NULL, 'completed', 'workspace_blind', 2, 0, ?, ?);",
                (
                    child_early,
                    task_id,
                    agent_id,
                    parent_late,
                    now_iso,
                    now_iso,
                    parent_late,
                    task_id,
                    agent_id,
                    now_iso,
                    now_iso,
                ),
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


def test_list_verified_child_exports_preserves_partial_coverage_and_pages(
    tmp_path: pathlib.Path,
) -> None:
    """`list_verified_child_exports` reports honest `coverage_complete` and keyset-pages >200."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = _open_company_db(tmp_path, cid)
    try:
        agent_id = new_id("agent")
        task_id = new_id("task")
        parent_id = new_id("session")
        child_id = new_id("session")
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, model_preference, "
                "created_at, updated_at) VALUES (?, 'ops', 'Ops', 'test-model', ?, ?);",
                (agent_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, owner_agent_id, title, git_branch, "
                "created_at, updated_at) VALUES (?, ?, 'Export batch', ?, ?, ?);",
                (task_id, agent_id, f"task/{task_id}", now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, parent_session_id, "
                "isolation_scope, status, created_at, updated_at) "
                "VALUES (?, ?, ?, NULL, 'standard', 'running', ?, ?);",
                (parent_id, task_id, agent_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, parent_session_id, "
                "isolation_scope, depth, status, last_event_seq, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'read_only', 1, 'completed', 2, ?, ?);",
                (child_id, task_id, agent_id, parent_id, now_iso, now_iso),
            )
            record_session_exports(
                tx,
                session_id=child_id,
                tool_call_id="tc_bulk",
                event_seq=2,
                turn_start_event_seq=1,
                input_commit_sha="a" * 40,
                exports=[
                    {
                        "path": f"/workspace/out/file_{i:03d}.txt",
                        "blob_id": f"blb_{i:03d}",
                        "sha256": f"{i:064x}",
                        "size_bytes": i,
                    }
                    for i in range(201)
                ],
            )
        with db.read_conn() as ro:
            first = list_verified_child_exports(
                ro,
                parent_session_id=parent_id,
                task_id=task_id,
                agent_id=agent_id,
                child_session_id=child_id,
            )
            assert len(first.items) == 200
            assert first.has_more is True
            assert first.coverage_complete is False
            last_path = str(first.items[-1]["path"])
            second = list_verified_child_exports(
                ro,
                parent_session_id=parent_id,
                task_id=task_id,
                agent_id=agent_id,
                child_session_id=child_id,
                after_path=last_path,
            )
            assert len(second.items) == 1
            assert second.has_more is False
            assert second.coverage_complete is True
            assert second.items[0]["path"] == "out/file_200.txt"
    finally:
        db.close()

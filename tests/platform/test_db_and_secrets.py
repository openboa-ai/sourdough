"""Real-substrate contract tests for L1 `platform/` SQLite WAL and AES-256-GCM secrets."""

from __future__ import annotations

import concurrent.futures
import json
import sqlite3
from typing import TYPE_CHECKING

import pytest

from sourdough.domain.errors import ConflictError, InvariantError, NotFoundError, ValidationError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import SCHEMA_VERSION, CompanyDatabase
from sourdough.platform.host_files import write_exclusive_file
from sourdough.platform.secrets import REDACTED_TOKEN, LocalAesGcmSecretStore, SecretScrubber

if TYPE_CHECKING:
    import pathlib


def test_sqlite_wal_lock_schema_and_audit_immutability(tmp_path: pathlib.Path) -> None:
    company_dir = tmp_path / "company"
    db = CompanyDatabase(company_dir)
    try:
        with pytest.raises(ConflictError):
            CompanyDatabase(company_dir)

        ts = "2026-06-15T12:00:00.000000Z"
        ids = Uuid7IdGenerator()
        cid, aid, tid = ids.new_id("company"), ids.new_id("agent"), ids.new_id("task")
        sid1, sid2, con_id = (
            ids.new_id("session"),
            ids.new_id("session"),
            ids.new_id("connector"),
        )
        act_id, aud_id = ids.new_id("external_action"), ids.new_id("audit")

        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO company (company_id, singleton_slot, name, status, policy_json, "
                "created_at, updated_at) VALUES (?, 1, 'Acme', 'active', '{}', ?, ?)",
                (cid, ts, ts),
            )
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, harness, model, "
                "writable_path_globs_json, daily_budget_micros, status, created_at, updated_at) "
                "VALUES (?, 'lead', 'Lead', 'Owner', 'scripted', 'local', '[]', 1000000, "
                "'active', ?, ?)",
                (aid, ts, ts),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, title, instructions, mode, priority, "
                "status, created_at, updated_at) VALUES (?, ?, 'T1', 'Work', 'standard', 1, "
                "'running', ?, ?)",
                (tid, aid, ts, ts),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_micros, cost_basis, log_path) VALUES (?, ?, ?, "
                "'scripted', 'local', 'standard', 'running', ?, NULL, 'unknown_killed', 'x.jsonl')",
                (sid1, tid, aid, ts),
            )
            tx.execute(
                "INSERT INTO connectors (connector_id, slug, kind, base_url, allowed_hosts_json, "
                "allowed_methods_json, allowed_paths_json, enabled, created_at, updated_at) "
                "VALUES (?, 'venue', 'http', 'http://127.0.0.1:9999', '[\"127.0.0.1\"]', "
                "'[\"POST\"]', '[\"/orders\"]', 1, ?, ?)",
                (con_id, ts, ts),
            )
            tx.execute(
                "INSERT INTO audit_log (audit_id, occurred_at, actor_type, actor_id, event_type, "
                "resource_type, resource_id, detail_json) VALUES (?, ?, 'system', 'os', "
                "'company.created', 'company', ?, '{}')",
                (aud_id, ts, cid),
            )

        with pytest.raises(sqlite3.IntegrityError), db.write_tx() as tx:
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_micros, cost_basis, log_path) VALUES (?, ?, ?, "
                "'scripted', 'local', 'standard', 'running', ?, 0, 'exact_proxy', 'y.jsonl')",
                (sid2, tid, aid, ts),
            )
        with pytest.raises(sqlite3.IntegrityError), db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET parent_task_id = ?, depth = 1 WHERE task_id = ?", (tid, tid)
            )
        with pytest.raises(sqlite3.IntegrityError), db.write_tx() as tx:
            tx.execute(
                "INSERT INTO external_actions (external_action_id, idempotency_key, task_id, "
                "session_id, agent_id, connector_id, action_risk, amount_micros, budget_reserved, "
                "method, path, request_sha256, request_json, status, created_at, updated_at) "
                "VALUES (?, 'k1', ?, ?, ?, ?, 'financial', 100, 1, 'POST', '/orders', 'abc', "
                "'{}', 'executing', ?, ?)",
                (act_id, tid, sid1, aid, con_id, ts, ts),
            )
        with pytest.raises(sqlite3.IntegrityError), db.write_tx() as tx:
            tx.execute("UPDATE audit_log SET event_type = 'tampered' WHERE audit_id = ?", (aud_id,))
        with pytest.raises(sqlite3.IntegrityError), db.write_tx() as tx:
            tx.execute("DELETE FROM audit_log WHERE audit_id = ?", (aud_id,))
        with pytest.raises(sqlite3.IntegrityError), db.write_tx() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO audit_log (audit_id, occurred_at, actor_type, actor_id, "
                "event_type, resource_type, resource_id, detail_json) VALUES (?, ?, 'system', "
                "'os', 'tampered', 'company', ?, '{}')",
                (aud_id, ts, cid),
            )

        def _abort_nested() -> None:
            with db.write_tx() as inner_tx:
                inner_tx.execute("UPDATE company SET name = 'Temp' WHERE company_id = ?", (cid,))
                raise RuntimeError("abort inner")

        with db.write_tx() as outer_tx:
            with pytest.raises(RuntimeError):
                _abort_nested()
            row = outer_tx.fetchone("SELECT name FROM company WHERE company_id = ?", (cid,))
            assert row is not None
            assert row["name"] == "Acme"
            with db.read_tx() as nested_rtx:
                assert nested_rtx.fetchone("SELECT name FROM company") is not None
                with pytest.raises(InvariantError), db.write_tx():
                    pass

        with db.read_tx() as rtx:
            rows, truncated = rtx.fetch_bounded("SELECT audit_id FROM audit_log", limit=1)
            assert len(rows) == 1
            assert not truncated
            assert rtx.fetch_int("SELECT COUNT(*) FROM audit_log") == 1
            assert rtx.fetch_int("SELECT NULL", default=7) == 7
            with pytest.raises(InvariantError):
                rtx.fetch_int("SELECT 'not-an-int'")
            ver_row = rtx.fetchone("PRAGMA user_version;")
            assert ver_row is not None
            assert int(str(next(iter(ver_row.values())))) == SCHEMA_VERSION
            with pytest.raises(ValidationError):
                rtx.fetch_bounded("SELECT audit_id FROM audit_log", limit=10_000)
            with pytest.raises(InvariantError), db.write_tx():
                pass

        # True WAL concurrency: reader thread runs without blocking while writer holds write_tx.
        def _concurrent_read() -> str:
            with db.read_tx() as rtx2:
                r = rtx2.fetchone("SELECT name FROM company WHERE company_id = ?", (cid,))
                assert r is not None
                return str(r["name"])

        with (
            db.write_tx() as wtx,
            concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool,
        ):
            wtx.execute("UPDATE company SET name = 'Uncommitted' WHERE company_id = ?", (cid,))
            assert pool.submit(_concurrent_read).result(timeout=2.0) == "Acme"
    finally:
        db.close()

    # Future or negative PRAGMA user_version fails closed on reopen.
    for bad_ver in (99, -5):
        raw_conn = sqlite3.connect(str(company_dir / "state.db"))
        try:
            raw_conn.execute(f"PRAGMA user_version = {bad_ver};")
            raw_conn.commit()
        finally:
            raw_conn.close()
        with pytest.raises(InvariantError):
            CompanyDatabase(company_dir)


def test_secret_store_aes_gcm_and_scrubber(tmp_path: pathlib.Path) -> None:
    store = LocalAesGcmSecretStore(tmp_path / "company")
    secret_val = "sk-live-super-secret-value-987654321"
    store.put("sec_1:v1", secret_val)
    assert store.get("sec_1:v1") == secret_val
    assert store.get("sec_1:v1") == secret_val  # cache hit
    store.put("sec_1:v1", "rotated-secret-val")
    assert store.get("sec_1:v1") == "rotated-secret-val"  # cache invalidated on put
    store.put("sec_1:v1", secret_val)
    assert store.get("sec_1:v1") == secret_val
    assert ((tmp_path / "company" / "vault.key").stat().st_mode & 0o777) == 0o600
    assert ((tmp_path / "company" / "vault.enc").stat().st_mode & 0o777) == 0o600
    ro_file = tmp_path / "company" / "readonly.cfg"
    write_exclusive_file(ro_file, b'{"ok":true}', mode=0o444, sync=True)
    assert (ro_file.stat().st_mode & 0o777) == 0o444
    with pytest.raises(FileExistsError):
        write_exclusive_file(ro_file, b"dup", mode=0o444, sync=False)

    enc_path = tmp_path / "company" / "vault.enc"
    raw_enc = enc_path.read_text(encoding="utf-8")
    enc_path.write_text(raw_enc.replace("sec_1:v1", "sec_1:v2"), encoding="utf-8")
    with pytest.raises(InvariantError):
        store.get("sec_1:v2")

    enc_path.write_text(raw_enc, encoding="utf-8")
    key_path = tmp_path / "company" / "vault.key"
    saved_key = key_path.read_bytes()
    key_path.unlink()
    with pytest.raises(InvariantError):
        store.get("sec_1:v1")
    with pytest.raises(InvariantError):
        store.put("sec_2:v1", "other")
    key_path.write_bytes(saved_key)
    key_path.chmod(0o600)
    # Prime cache, then truncate vault.key externally -> cache MUST invalidate immediately.
    assert store.get("sec_1:v1") == secret_val
    key_path.write_bytes(b"short-corrupt-key")
    key_path.chmod(0o600)
    with pytest.raises(InvariantError):
        store.get("sec_1:v1")
    key_path.write_bytes(saved_key)
    key_path.chmod(0o600)

    assert store.delete("sec_1:v1") is True
    assert store.delete("sec_1:v1") is False
    with pytest.raises(NotFoundError):
        store.get("sec_1:v1")

    scrubber = SecretScrubber(["my-top-secret-token+123"])
    auth_line = "Authorization: Bearer eyJhbGciOiJIUzI1NiJ912345"
    assert scrubber.contains_secret(auth_line)
    assert not scrubber.contains_secret(scrubber.scrub_text(auth_line))
    assert not scrubber.contains_secret(scrubber.scrub_text("https://x.test/?api_key=abc12345"))
    assert scrubber.contains_secret("leaked my-top-secret-token%2B123 here")
    raw_bin = b"\xff\xfe my-top-secret-token+123 sk-ant-abcdef1234567890"
    assert scrubber.contains_secret_bytes(raw_bin)
    scrubbed_bin = scrubber.scrub_bytes(raw_bin)
    assert not scrubber.contains_secret_bytes(scrubbed_bin)
    assert scrubbed_bin.startswith(b"\xff\xfe ")
    scrubbed = scrubber.scrub_text("tok=my-top-secret-token+123 and key=sk-ant-abcdef1234567890")
    assert "my-top-secret-token+123" not in scrubbed
    assert "sk-ant-abcdef1234567890" not in scrubbed
    assert REDACTED_TOKEN in scrubbed

    # Non-ASCII JSON-escaped variants (`ensure_ascii=False`) are detected and scrubbed.
    uni_secret = '키"secret/값'
    scrubber.register(uni_secret)
    uni_json = json.dumps({"s": uni_secret}, ensure_ascii=False)
    assert scrubber.contains_secret(uni_json)
    assert uni_secret not in scrubber.scrub_text(uni_json)
    assert not scrubber.contains_secret(scrubber.scrub_text(uni_json))

    # Concurrent updates across separate store instances serialize via vault.lock without lost keys.
    s1 = LocalAesGcmSecretStore(tmp_path / "company")
    s2 = LocalAesGcmSecretStore(tmp_path / "company")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(s1.put, "sec_a:v1", "alpha-secret-val")
        f2 = pool.submit(s2.put, "sec_b:v1", "beta-secret-val")
        f1.result()
        f2.result()
    assert s2.get("sec_a:v1") == "alpha-secret-val"
    assert s1.get("sec_b:v1") == "beta-secret-val"

    # Regression: plain English phrases (incl. punctuation/slashes) must NOT false-positive,
    # while real base64/bearer credentials remain caught.
    for benign in (
        "Use basic authentication and basic configuration for bearer authorization headers.",
        "Use bearer authentication.",
        "Send Bearer Authorization.",
        "Use BEARER AUTHENTICATION.",
        "Use bearer authorization_header here",
        "Use basic auth/authorization",
    ):
        assert not scrubber.contains_secret(benign), benign
        assert scrubber.scrub_text(benign) == benign
    assert scrubber.contains_secret("Basic dXNlcjpwYXNzMTIz")
    assert scrubber.contains_secret("Basic YWJjZGVmOmdoaWprbA==")
    assert scrubber.contains_secret("Authorization: Bearer lowercasesecretvalue")
    assert scrubber.contains_secret("Bearer eyJhbGciOiJIUzI1NiJ912345")
    assert scrubber.contains_secret("Bearer abcdef123456")
    assert scrubber.scrub_text("Bearer dXNlcjpwYXNzMTIz==") == "Bearer [REDACTED:secret]"

    # Regression: non-ASCII secret max_variant_bytes measures UTF-8 bytes, not char length.
    from sourdough.platform.secrets import PemStreamScrubber

    byte_scrubber = SecretScrubber(("ascii1234567", "가나다라마바사아자차"))
    assert byte_scrubber.max_variant_bytes() >= len("가나다라마바사아자차".encode())

    # Regression: PemStreamScrubber redacts multi-line PEM private-key bodies across lines.
    pem_hdr = "".join(("-----BEGIN ", "RSA PRIVATE KEY-----"))
    pem_ftr = "".join(("-----END ", "RSA PRIVATE KEY-----"))
    pem_stream = PemStreamScrubber(byte_scrubber)
    assert pem_hdr not in pem_stream.scrub_line(f"leak {pem_hdr}")
    assert "MIIEvQIBADANBgkqhkiG9w0" not in pem_stream.scrub_line("MIIEvQIBADANBgkqhkiG9w0")
    after_end = pem_stream.scrub_line(f"{pem_ftr} safe-tail")
    assert pem_ftr not in after_end
    assert "safe-tail" in after_end
    assert pem_stream.scrub_line("normal line") == "normal line"


def test_sqlite_v1_to_v2_migration_preserves_data_and_enables_commons_windows(
    tmp_path: pathlib.Path,
) -> None:
    company_dir = tmp_path / "v1-company"
    company_dir.mkdir(parents=True)
    db_path = company_dir / "state.db"
    ts = "2026-06-15T12:00:00.000000Z"
    raw = sqlite3.connect(str(db_path))
    try:
        raw.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE agents (
                agent_id TEXT PRIMARY KEY,
                slug TEXT NOT NULL UNIQUE CHECK (length(trim(slug)) > 0),
                name TEXT NOT NULL CHECK (length(trim(name)) > 0),
                role_summary TEXT NOT NULL DEFAULT '',
                harness TEXT NOT NULL CHECK (harness IN ('codex', 'claude', 'gemini', 'scripted')),
                model TEXT NOT NULL CHECK (length(trim(model)) > 0),
                writable_path_globs_json TEXT NOT NULL DEFAULT '[]'
                    CHECK (json_valid(writable_path_globs_json)),
                daily_budget_micros INTEGER NOT NULL CHECK (daily_budget_micros >= 0),
                status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'retired')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            ) STRICT;
            CREATE TABLE connectors (
                connector_id TEXT PRIMARY KEY,
                slug TEXT NOT NULL UNIQUE CHECK (length(trim(slug)) > 0),
                kind TEXT NOT NULL CHECK (kind IN ('http', 'mcp')),
                base_url TEXT NOT NULL CHECK (length(trim(base_url)) > 0),
                allowed_hosts_json TEXT NOT NULL CHECK (json_valid(allowed_hosts_json)),
                allowed_methods_json TEXT NOT NULL CHECK (json_valid(allowed_methods_json)),
                allowed_paths_json TEXT NOT NULL CHECK (json_valid(allowed_paths_json)),
                allowed_tools_json TEXT NOT NULL DEFAULT '[]'
                    CHECK (json_valid(allowed_tools_json)),
                operation_rules_json TEXT NOT NULL DEFAULT '[]'
                    CHECK (json_valid(operation_rules_json)),
                secret_id TEXT,
                auth_injection_json TEXT NOT NULL DEFAULT '{}'
                    CHECK (json_valid(auth_injection_json)),
                enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            ) STRICT;
            CREATE TABLE budget_windows (
                window_kind TEXT NOT NULL CHECK (
                    window_kind IN ('company_daily', 'company_monthly', 'agent_daily')
                ),
                scope_ref TEXT NOT NULL CHECK (length(trim(scope_ref)) > 0),
                window_key TEXT NOT NULL CHECK (
                    (window_kind = 'company_monthly'
                     AND window_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]')
                    OR (window_kind IN ('company_daily', 'agent_daily')
                     AND window_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]')
                ),
                spent_micros INTEGER NOT NULL DEFAULT 0 CHECK (spent_micros >= 0),
                financial_committed_micros INTEGER NOT NULL DEFAULT 0
                    CHECK (financial_committed_micros >= 0),
                updated_at TEXT NOT NULL,
                PRIMARY KEY (window_kind, scope_ref, window_key)
            ) STRICT;
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                parent_task_id TEXT,
                agent_id TEXT NOT NULL REFERENCES agents(agent_id),
                trigger_id TEXT,
                title TEXT NOT NULL,
                instructions TEXT NOT NULL,
                updates_json TEXT NOT NULL DEFAULT '[]',
                latest_update_seq INTEGER NOT NULL DEFAULT 0,
                mode TEXT NOT NULL DEFAULT 'standard',
                priority INTEGER NOT NULL DEFAULT 2,
                depth INTEGER NOT NULL DEFAULT 0,
                target_sha TEXT,
                base_sha TEXT,
                head_sha TEXT,
                rollback_sha TEXT,
                reverted_sha TEXT,
                undone_at TEXT,
                pending_merge_id TEXT,
                merge_receipt_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'queued',
                failure_retries INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            ) STRICT;
            PRAGMA user_version = 1;
            """
        )
        raw.execute(
            "INSERT INTO agents (agent_id, slug, name, harness, model, daily_budget_micros, "
            "status, created_at, updated_at) "
            "VALUES ('agt_legacy', 'legacy-bot', 'Legacy', 'scripted', 'm', 1000, 'active', ?, ?)",
            (ts, ts),
        )
        raw.execute(
            "INSERT INTO tasks (task_id, agent_id, title, instructions, created_at, updated_at) "
            "VALUES ('tsk_v1', 'agt_legacy', 'Legacy v1 Task', 'Do', ?, ?)",
            (ts, ts),
        )
        raw.execute(
            "INSERT INTO connectors (connector_id, slug, kind, base_url, allowed_hosts_json, "
            "allowed_methods_json, allowed_paths_json, enabled, created_at, updated_at) "
            "VALUES ('con_legacy', 'legacy', 'http', 'http://127.0.0.1:9', '[\"127.0.0.1\"]', "
            "'[\"GET\"]', '[\"/\"]', 1, ?, ?)",
            (ts, ts),
        )
        raw.execute(
            "INSERT INTO budget_windows (window_kind, scope_ref, window_key, spent_micros, "
            "financial_committed_micros, updated_at) "
            "VALUES ('company_monthly', 'cmp_1', '2026-06', 123, 456, ?)",
            (ts,),
        )
        raw.commit()
    finally:
        raw.close()

    migrated = CompanyDatabase(company_dir)
    try:
        with migrated.read_tx() as rtx:
            assert rtx.fetch_int("PRAGMA user_version;") == SCHEMA_VERSION
            con = rtx.fetchone(
                "SELECT rate_limit_policy_json FROM connectors WHERE connector_id = 'con_legacy'"
            )
            assert con is not None
            assert con["rate_limit_policy_json"] == "{}"
            ag = rtx.fetchone(
                "SELECT allowed_connectors_json FROM agents WHERE agent_id = 'agt_legacy'"
            )
            assert ag is not None
            assert ag["allowed_connectors_json"] is None
            bw = rtx.fetchone(
                "SELECT spent_micros, financial_committed_micros, call_count FROM budget_windows "
                "WHERE window_kind = 'company_monthly' AND scope_ref = 'cmp_1'"
            )
            assert bw == {"spent_micros": 123, "financial_committed_micros": 456, "call_count": 0}
            t_v1 = rtx.fetchone(
                "SELECT claim_key, owned_paths_json FROM tasks WHERE task_id = 'tsk_v1'"
            )
            assert t_v1 == {"claim_key": None, "owned_paths_json": "[]"}
        with migrated.write_tx() as wtx:
            wtx.execute(
                "INSERT INTO budget_windows (window_kind, scope_ref, window_key, call_count, "
                "updated_at) VALUES ('connector_window', 'con_legacy', 'b42', 3, ?)",
                (ts,),
            )
        with pytest.raises(sqlite3.IntegrityError), migrated.write_tx() as wtx:
            wtx.execute(
                "INSERT INTO budget_windows (window_kind, scope_ref, window_key, call_count, "
                "updated_at) VALUES ('connector_window', 'con_legacy', 'bad-key', 1, ?)",
                (ts,),
            )
        with pytest.raises(sqlite3.IntegrityError), migrated.write_tx() as wtx:
            wtx.execute(
                "UPDATE agents SET allowed_connectors_json = '{}' WHERE agent_id = 'agt_legacy'"
            )
    finally:
        migrated.close()


def test_sqlite_v2_to_v3_migration_adds_claim_key_index_and_owned_paths(
    tmp_path: pathlib.Path,
) -> None:
    company_dir = tmp_path / "v2-company"
    company_dir.mkdir(parents=True)
    db_path = company_dir / "state.db"
    ts = "2026-06-15T12:00:00.000000Z"
    raw = sqlite3.connect(str(db_path))
    try:
        raw.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE agents (
                agent_id TEXT PRIMARY KEY,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                role_summary TEXT NOT NULL DEFAULT '',
                harness TEXT NOT NULL,
                model TEXT NOT NULL,
                writable_path_globs_json TEXT NOT NULL DEFAULT '[]',
                allowed_connectors_json TEXT DEFAULT NULL,
                daily_budget_micros INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            ) STRICT;
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                parent_task_id TEXT,
                agent_id TEXT NOT NULL REFERENCES agents(agent_id),
                trigger_id TEXT,
                title TEXT NOT NULL,
                instructions TEXT NOT NULL,
                updates_json TEXT NOT NULL DEFAULT '[]',
                latest_update_seq INTEGER NOT NULL DEFAULT 0,
                mode TEXT NOT NULL,
                priority INTEGER NOT NULL,
                depth INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                target_sha TEXT,
                base_sha TEXT,
                head_sha TEXT,
                pending_merge_id TEXT,
                rollback_sha TEXT,
                reverted_sha TEXT,
                undone_at TEXT,
                failure_retries INTEGER NOT NULL DEFAULT 0,
                merge_receipt_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            ) STRICT;
            PRAGMA user_version = 2;
            """
        )
        raw.execute(
            "INSERT INTO agents (agent_id, slug, name, harness, model, daily_budget_micros, "
            "status, created_at, updated_at) "
            "VALUES ('agt_v2', 'v2', 'V2', 'scripted', 'm', 1000, 'active', ?, ?)",
            (ts, ts),
        )
        raw.execute(
            "INSERT INTO tasks (task_id, agent_id, title, instructions, mode, priority, depth, "
            "status, created_at, updated_at) "
            "VALUES ('tsk_v2', 'agt_v2', 'Old', 'Do', 'standard', 2, 0, 'queued', ?, ?)",
            (ts, ts),
        )
        raw.commit()
    finally:
        raw.close()

    migrated = CompanyDatabase(company_dir)
    try:
        with migrated.read_tx() as rtx:
            assert rtx.fetch_int("PRAGMA user_version;") == SCHEMA_VERSION
            row = rtx.fetchone(
                "SELECT claim_key, owned_paths_json FROM tasks WHERE task_id = 'tsk_v2'"
            )
            assert row == {"claim_key": None, "owned_paths_json": "[]"}
        with migrated.write_tx() as wtx:
            wtx.execute("UPDATE tasks SET claim_key = 'job-1' WHERE task_id = 'tsk_v2'")
        with pytest.raises(sqlite3.IntegrityError), migrated.write_tx() as wtx:
            wtx.execute(
                "INSERT INTO tasks (task_id, agent_id, title, instructions, claim_key, mode, "
                "priority, depth, status, created_at, updated_at) "
                "VALUES ('tsk_dup', 'agt_v2', 'Dup', 'Do', 'job-1', 'standard', 2, 0, 'running', "
                "?, ?)",
                (ts, ts),
            )
        # Terminal status releases partial UNIQUE index for reuse.
        with migrated.write_tx() as wtx:
            wtx.execute("UPDATE tasks SET status = 'done' WHERE task_id = 'tsk_v2'")
            wtx.execute(
                "INSERT INTO tasks (task_id, agent_id, title, instructions, claim_key, mode, "
                "priority, depth, status, created_at, updated_at) "
                "VALUES ('tsk_reused', 'agt_v2', 'Reused', 'Do', 'job-1', 'standard', 2, 0, "
                "'queued', ?, ?)",
                (ts, ts),
            )
        with pytest.raises(sqlite3.IntegrityError), migrated.write_tx() as wtx:
            wtx.execute("UPDATE tasks SET owned_paths_json = '{}' WHERE task_id = 'tsk_reused'")
    finally:
        migrated.close()


def test_sqlite_v3_to_v4_migration_adds_supersedes_proposal_dedup_and_review_budget(
    tmp_path: pathlib.Path,
) -> None:
    company_dir = tmp_path / "v3-company"
    company_dir.mkdir(parents=True)
    db_path = company_dir / "state.db"
    ts = "2026-06-15T12:00:00.000000Z"
    raw = sqlite3.connect(str(db_path))
    try:
        raw.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE agents (
                agent_id TEXT PRIMARY KEY,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                role_summary TEXT NOT NULL DEFAULT '',
                harness TEXT NOT NULL,
                model TEXT NOT NULL,
                writable_path_globs_json TEXT NOT NULL DEFAULT '[]',
                allowed_connectors_json TEXT DEFAULT NULL,
                daily_budget_micros INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            ) STRICT;
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                parent_task_id TEXT,
                agent_id TEXT NOT NULL REFERENCES agents(agent_id),
                trigger_id TEXT,
                title TEXT NOT NULL,
                instructions TEXT NOT NULL,
                claim_key TEXT DEFAULT NULL,
                owned_paths_json TEXT NOT NULL DEFAULT '[]',
                updates_json TEXT NOT NULL DEFAULT '[]',
                latest_update_seq INTEGER NOT NULL DEFAULT 0,
                mode TEXT NOT NULL DEFAULT 'standard',
                priority INTEGER NOT NULL DEFAULT 2,
                depth INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'queued',
                target_sha TEXT,
                base_sha TEXT,
                head_sha TEXT,
                pending_merge_id TEXT,
                rollback_sha TEXT,
                reverted_sha TEXT,
                undone_at TEXT,
                failure_retries INTEGER NOT NULL DEFAULT 0,
                merge_receipt_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            ) STRICT;
            CREATE TABLE findings (
                finding_id TEXT PRIMARY KEY,
                task_id TEXT,
                session_id TEXT,
                agent_id TEXT,
                dedup_key TEXT,
                severity TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                evidence_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            ) STRICT;
            CREATE TABLE proposals (
                proposal_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id),
                session_id TEXT,
                agent_id TEXT NOT NULL REFERENCES agents(agent_id),
                external_action_id TEXT,
                stop_kind TEXT NOT NULL,
                action_kind TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                base_main_sha TEXT,
                payload_sha256 TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                resolution_note TEXT NOT NULL DEFAULT '',
                fulfillment_status TEXT NOT NULL DEFAULT 'none',
                created_at TEXT NOT NULL,
                resolved_at TEXT
            ) STRICT;
            CREATE TABLE budget_windows (
                window_kind TEXT NOT NULL CHECK (window_kind IN (
                    'company_daily', 'company_monthly', 'agent_daily',
                    'connector_window', 'connector_agent_window'
                )),
                scope_ref TEXT NOT NULL,
                window_key TEXT NOT NULL,
                spent_micros INTEGER NOT NULL DEFAULT 0,
                financial_committed_micros INTEGER NOT NULL DEFAULT 0,
                call_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (window_kind, scope_ref, window_key)
            ) STRICT;
            PRAGMA user_version = 3;
            """
        )
        raw.execute(
            "INSERT INTO agents (agent_id, slug, name, harness, model, daily_budget_micros, "
            "status, created_at, updated_at) "
            "VALUES ('agt_v3', 'v3', 'V3', 'scripted', 'm', 1000, 'active', ?, ?), "
            "('agt_rev', 'rev', 'Rev', 'scripted', 'm2', 1000, 'active', ?, ?)",
            (ts, ts, ts, ts),
        )
        sha_s = "a" * 40
        raw.execute(
            "INSERT INTO tasks (task_id, parent_task_id, agent_id, mode, target_sha, title, "
            "instructions, created_at, updated_at) VALUES "
            "('tsk_v3', NULL, 'agt_v3', 'standard', NULL, 'V3 Task', 'Do', ?, ?), "
            "('tsk_rev', 'tsk_v3', 'agt_rev', 'review', ?, 'V3 Rev', 'Check', ?, ?)",
            (ts, ts, sha_s, ts, ts),
        )
        # Legacy v3 dedup-update: F1 at T1, F2 approved at T2, F1 dedup-updated to
        # changes_requested at T3 > T2; backfill MUST preserve F1 > F2 after v3->v4 upgrade!
        t1 = "2026-06-15T12:00:01.000000Z"
        t2 = "2026-06-15T12:00:02.000000Z"
        t3 = "2026-06-15T12:00:03.000000Z"
        raw.execute(
            "INSERT INTO findings (finding_id, task_id, agent_id, severity, title, summary, "
            "evidence_json, status, created_at, updated_at) VALUES "
            "('fnd_v3', 'tsk_v3', 'agt_v3', 'info', 'Old', 'S', '{}', 'open', ?, ?), "
            "('fnd_leg_1', 'tsk_rev', 'agt_rev', 'critical', 'Dedup rej', 'Bad', ?, 'open', ?, ?), "
            "('fnd_leg_2', 'tsk_rev', 'agt_rev', 'info', 'Stale app', 'Ok', ?, 'open', ?, ?)",
            (
                ts,
                ts,
                json.dumps({"reviewed_sha": sha_s, "outcome": "changes_requested"}),
                t1,
                t3,
                json.dumps(
                    {
                        "reviewed_sha": sha_s,
                        "outcome": "approved",
                        "verdict_seq": 999999,
                        "verdict_recorded_at": "2099-01-01T00:00:00.000000Z",
                    }
                ),
                t2,
                t2,
            ),
        )
        raw.execute(
            "INSERT INTO proposals (proposal_id, task_id, agent_id, stop_kind, action_kind, "
            "title, summary, payload_sha256, payload_json, status, created_at) "
            "VALUES ('prp_v3', 'tsk_v3', 'agt_v3', 'unresolvable_deadlock', 'decision', 'T', 'S', "
            "?, '{}', 'pending', ?)",
            ("a" * 64, ts),
        )
        raw.execute(
            "INSERT INTO budget_windows (window_kind, scope_ref, window_key, spent_micros, "
            "call_count, updated_at) VALUES ('company_daily', 'cmp_1', '2026-06-15', 42, 0, ?)",
            (ts,),
        )
        raw.commit()
    finally:
        raw.close()

    migrated = CompanyDatabase(company_dir)
    try:
        with migrated.read_tx() as rtx:
            assert rtx.fetch_int("PRAGMA user_version;") == SCHEMA_VERSION
            f_row = rtx.fetchone(
                "SELECT supersedes_finding_id FROM findings WHERE finding_id = 'fnd_v3'"
            )
            assert f_row == {"supersedes_finding_id": None}
            p_row = rtx.fetchone("SELECT dedup_key FROM proposals WHERE proposal_id = 'prp_v3'")
            assert p_row == {"dedup_key": None}
            bw = rtx.fetchone(
                "SELECT spent_micros FROM budget_windows "
                "WHERE window_kind = 'company_daily' AND scope_ref = 'cmp_1'"
            )
            assert bw == {"spent_micros": 42}
            leg1 = rtx.fetchone("SELECT evidence_json FROM findings WHERE finding_id = 'fnd_leg_1'")
            leg2 = rtx.fetchone("SELECT evidence_json FROM findings WHERE finding_id = 'fnd_leg_2'")
            assert leg1 is not None
            assert leg2 is not None
            ev1 = json.loads(str(leg1["evidence_json"]))
            ev2 = json.loads(str(leg2["evidence_json"]))
            assert ev1["verdict_seq"] == 2
            assert ev2["verdict_seq"] == 1
            assert ev1["verdict_recorded_at"] == t3
            assert ev2["verdict_recorded_at"] == t2
            # Verify MergeGate's exact peer-approval ranking keeps SHA blocked after upgrade.
            approved_rows, _ = rtx.fetch_bounded(
                "WITH ranked AS ("
                "  SELECT f.agent_id, f.finding_id, f.status, "
                "  json_extract(f.evidence_json, '$.outcome') AS outcome, "
                "  ROW_NUMBER() OVER ("
                "    PARTITION BY f.agent_id ORDER BY "
                "      CASE WHEN json_type(f.evidence_json, '$.verdict_seq') = 'integer' "
                "        THEN CAST(json_extract(f.evidence_json, '$.verdict_seq') AS INTEGER) "
                "        ELSE 0 END DESC, "
                "      COALESCE(json_extract(f.evidence_json, '$.verdict_recorded_at'), "
                "        f.created_at) DESC, "
                "      f.finding_id DESC"
                "  ) AS rn "
                "  FROM findings f JOIN tasks rt ON rt.task_id = f.task_id "
                "  WHERE rt.parent_task_id = 'tsk_v3' AND rt.mode = 'review' "
                "  AND rt.target_sha = ? AND f.agent_id = rt.agent_id AND f.agent_id != 'agt_v3' "
                ") SELECT agent_id, finding_id FROM ranked "
                "WHERE rn = 1 AND outcome = 'approved' AND status != 'dismissed'",
                (sha_s,),
                limit=10,
            )
            assert approved_rows == []
        with migrated.write_tx() as wtx:
            wtx.execute(
                "INSERT INTO budget_windows (window_kind, scope_ref, window_key, spent_micros, "
                "updated_at) VALUES ('review_daily', 'cmp_1', '2026-06-15', 100, ?)",
                (ts,),
            )
            wtx.execute("UPDATE proposals SET dedup_key = 'k1' WHERE proposal_id = 'prp_v3'")
        with pytest.raises(sqlite3.IntegrityError), migrated.write_tx() as wtx:
            wtx.execute(
                "INSERT INTO proposals (proposal_id, task_id, agent_id, dedup_key, stop_kind, "
                "action_kind, title, summary, payload_sha256, payload_json, status, created_at) "
                "VALUES ('prp_dup', 'tsk_v3', 'agt_v3', 'k1', 'unresolvable_deadlock', 'decision', "
                "'T2', 'S2', ?, '{}', 'pending', ?)",
                ("b" * 64, ts),
            )
        # Migrated DB enforces self-supersession CHECK on findings & decision-only CHECK.
        with pytest.raises(sqlite3.IntegrityError), migrated.write_tx() as wtx:
            wtx.execute(
                "UPDATE findings SET supersedes_finding_id = finding_id WHERE finding_id = 'fnd_v3'"
            )
        with pytest.raises(sqlite3.IntegrityError), migrated.write_tx() as wtx:
            wtx.execute(
                "INSERT INTO proposals (proposal_id, task_id, agent_id, dedup_key, stop_kind, "
                "action_kind, title, summary, payload_sha256, payload_json, status, created_at) "
                "VALUES ('prp_gm', 'tsk_v3', 'agt_v3', 'k2', 'authority_expansion', 'gated_merge', "
                "'G', 'S', ?, '{}', 'pending', ?)",
                ("c" * 64, ts),
            )
    finally:
        migrated.close()

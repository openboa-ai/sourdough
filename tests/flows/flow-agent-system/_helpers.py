"""Shared opaque-box E2E harness for Core Company OS Agent System tests (Tiers 1-4)."""

from __future__ import annotations

import ast
import importlib
import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from typing import Any
from uuid import uuid4

from sourdough.desk.workspace import desk_directory, desks_root, ensure_private_desk
from sourdough.agent_runtime import (
    PROVIDER_ANTHROPIC,
    PROVIDER_OPENAI,
    AgentProfileBinding,
    InMemorySecretResolver,
    OuterToolBroker,
    build_default_adapter_registry,
)
from sourdough.company.founding import FoundingReceipt, FoundingTerms, found
from sourdough.collaboration.assets import assign_project
from sourdough.work.claims import WorkRunClaim
from sourdough.work.employment import employment_cutoff
from sourdough.runtime.engine import CompanyRuntime
from sourdough.runtime.registry import DutyRegistry
from sourdough.work import (
    WorkItem,
    WorkKernelRefused,
    WorkRun,
    claim_work_run,
    complete_work_run,
    create_work_item,
    has_active_grant,
    has_authorized_peer_response_item,
    mark_peer_request_resumed,
    open_peer_request,
    read_peer_request_outcome,
    record_peer_request_read,
    register_responsibility,
    resolve_peer_request,
)
from sourdough.storage.checkpoint import LogicalWatermark, compute_logical_watermark
from sourdough.storage.db import (
    open_reader,
    open_writer,
    read_tx,
    scoped_reader,
    write_tx,
    write_uow,
)
from sourdough.storage.kernel import append_audit_event, max_event_seq
from sourdough.storage.schema import installed_domains, verify_v1_schema
from sourdough.storage.lease import hold_company_writer


CORE_FORBIDDEN_TRADING_MODULES: frozenset[str] = frozenset(
    {
        "sourdough.trading",
        "trading",
        "binance_venue",
        "company_run",
        "credentials",
        "execution_tiers",
        "external_venue",
        "first_trade",
        "fund_returns",
        "hired_paper_run",
        "market_runtime",
        "nautilus_paper",
        "nautilus_runtime",
        "paper_runtime",
        "replay_tape",
        "sender_lease",
        "spot_cash",
        "strategy_comparison",
        "trading_engine",
        "venue_coordinator",
        "window",
    }
)


def lazy_module(module_name: str) -> Any:
    """Resolve an M1-M4 module lazily at test execution time without masking ImportError."""
    return importlib.import_module(module_name)


def lazy_attr(module_name: str, attr_name: str) -> Any:
    """Resolve an M1-M4 symbol lazily at test execution time without masking missing contracts."""
    module = importlib.import_module(module_name)
    return getattr(module, attr_name)


def sha256_hex(raw: bytes | str) -> str:
    payload = raw.encode("utf-8") if isinstance(raw, str) else raw
    return sha256(payload).hexdigest()


def open_ro(store: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA trusted_schema = OFF")
    return conn


def query_ro(
    store: Path, sql: str, params: tuple[Any, ...] = ()
) -> list[tuple[Any, ...]]:
    with closing(open_ro(store)) as conn:
        return conn.execute(sql, params).fetchall()


def run_cli(*args: object, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-IB", "-m", "sourdough.cli", *(str(a) for a in args)],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def cli_json(*args: object, timeout: float = 20.0) -> dict[str, Any]:
    proc = run_cli(*args, timeout=timeout)
    if proc.returncode != 0:
        raise AssertionError(
            f"CLI {args!r} failed ({proc.returncode}): {proc.stderr or proc.stdout}"
        )
    return json.loads(proc.stdout)


def read_watermark(store: Path, company_id: str) -> LogicalWatermark:
    with closing(open_reader(store)) as db, read_tx(db):
        return compute_logical_watermark(db, company_id)


def assert_core_only_store(testcase: Any, store: Path) -> None:
    """Verify Core Company OS invariants: v1, zero trading tables, zero FTS5, strict FK."""
    with closing(open_reader(store)) as db, read_tx(db):
        testcase.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        testcase.assertEqual(tuple(installed_domains(db)), ("core",))
        testcase.assertEqual(verify_v1_schema(db), frozenset({"core"}))
        trading_tables = db.execute(
            """SELECT name FROM sqlite_schema
               WHERE type = 'table' AND (name LIKE 'paper_%' OR name LIKE 'trading_%')"""
        ).fetchall()
        testcase.assertEqual(trading_tables, [])
        fts_objects = db.execute(
            """SELECT name, sql FROM sqlite_schema
               WHERE lower(COALESCE(sql, '')) LIKE '%fts5%'
                  OR name LIKE '%_fts%'"""
        ).fetchall()
        testcase.assertEqual(fts_objects, [])
        testcase.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        testcase.assertEqual(db.execute("PRAGMA quick_check").fetchall(), [("ok",)])


def assert_strict_tables_only(testcase: Any, store: Path) -> None:
    """Verify every user table in company.sqlite is declared STRICT."""
    with closing(open_reader(store)) as db, read_tx(db):
        rows = db.execute(
            """SELECT name, sql FROM sqlite_schema
               WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"""
        ).fetchall()
        non_strict = [
            name for name, sql in rows if not (sql and "STRICT" in sql.upper())
        ]
        testcase.assertEqual(
            non_strict, [], f"Non-STRICT tables in company.sqlite: {non_strict}"
        )


def assert_no_canary_leak(
    testcase: Any,
    root: Path,
    canaries: Sequence[str],
    *,
    extra_texts: Sequence[str] = (),
) -> None:
    """Verify secret canary strings never appear in SQLite stores, traces, or projections."""
    encoded_canaries = [c.encode("utf-8") for c in canaries if c]
    for candidate_file in root.rglob("*"):
        if not candidate_file.is_file() or candidate_file.is_symlink():
            continue
        if candidate_file.suffix in {".sqlite", ".jsonl", ".json", ".md"}:
            raw = candidate_file.read_bytes()
            for canary, raw_canary in zip(canaries, encoded_canaries, strict=True):
                testcase.assertNotIn(
                    raw_canary,
                    raw,
                    f"Secret canary '{canary}' leaked into {candidate_file}",
                )
    for text in extra_texts:
        for canary in canaries:
            testcase.assertNotIn(
                canary, text, "Secret canary leaked into serialized text"
            )


def assert_no_trading_imports(testcase: Any, directory: Path) -> None:
    """Verify no Python file in directory imports sourdough.trading or forbidden trading roots."""
    for py_file in sorted(directory.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    testcase.assertFalse(
                        alias.name == "sourdough.trading"
                        or alias.name.startswith("sourdough.trading."),
                        f"Forbidden trading import {alias.name} in {py_file}",
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                testcase.assertFalse(
                    mod == "sourdough.trading" or mod.startswith("sourdough.trading."),
                    f"Forbidden trading import-from {mod} in {py_file}",
                )


def write_codex_shim(path: Path, body: str) -> Path:
    """Create an executable Python shim script for CodexCliAdapter testing."""
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o700)
    return path


class LoopbackMultiProviderServer:
    """Deterministic loopback HTTP server for OpenAI, Anthropic, and Gemini shift turns."""

    def __init__(self) -> None:
        self.openai_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.anthropic_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.gemini_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> LoopbackMultiProviderServer:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                payload = json.loads(raw) if raw else {}
                headers = {k.lower(): v for k, v in self.headers.items()}
                with parent._lock:
                    parent.requests.append((self.path, headers, payload))
                if self.path == "/v1/responses":
                    spec = parent.openai_queue.get(timeout=5.0)
                elif self.path == "/v1/messages":
                    spec = parent.anthropic_queue.get(timeout=5.0)
                elif self.path.endswith(":generateContent"):
                    spec = parent.gemini_queue.get(timeout=5.0)
                else:
                    self._send_json(404, {"error": f"Unknown path {self.path}"})
                    return
                if spec.get("drop_connection"):
                    self.connection.close()
                    return
                status = int(spec.get("status", 200))
                self._send_json(status, spec["body"])

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="sd-fas-mock-llm",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def build_registry(
        self,
        *,
        secret_resolver: InMemorySecretResolver,
        codex_executable: tuple[str, ...] = ("codex", "exec", "--json"),
        codex_use_macos_sandbox: bool = False,
        codex_extra_read_paths: tuple[Path, ...] = (),
        codex_extra_read_files: tuple[Path, ...] = (),
    ) -> Any:
        if self._server is None:
            return build_default_adapter_registry(
                secret_resolver=secret_resolver,
                codex_executable=codex_executable,
                codex_use_macos_sandbox=codex_use_macos_sandbox,
                codex_extra_read_paths=codex_extra_read_paths,
                codex_extra_read_files=codex_extra_read_files,
            )
        return build_default_adapter_registry(
            secret_resolver=secret_resolver,
            openai_base_url=self.base_url,
            anthropic_base_url=self.base_url,
            gemini_base_url=self.base_url,
            allow_loopback_override=True,
            codex_executable=codex_executable,
            codex_use_macos_sandbox=codex_use_macos_sandbox,
            codex_extra_read_paths=codex_extra_read_paths,
            codex_extra_read_files=codex_extra_read_files,
        )


def openai_tool_call_response(
    resp_id: str,
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    *,
    input_tokens: int = 500,
    output_tokens: int = 120,
) -> dict[str, Any]:
    return {
        "status": 200,
        "body": {
            "id": resp_id,
            "output": [
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": json.dumps(arguments),
                }
            ],
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
    }


def openai_text_response(
    resp_id: str,
    text: str,
    *,
    input_tokens: int = 400,
    output_tokens: int = 80,
) -> dict[str, Any]:
    return {
        "status": 200,
        "body": {
            "id": resp_id,
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": text}],
                }
            ],
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
    }


def anthropic_tool_call_response(
    msg_id: str,
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    *,
    input_tokens: int = 600,
    output_tokens: int = 140,
) -> dict[str, Any]:
    return {
        "status": 200,
        "body": {
            "id": msg_id,
            "content": [
                {
                    "type": "tool_use",
                    "id": call_id,
                    "name": name,
                    "input": arguments,
                }
            ],
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
    }


def anthropic_text_response(
    msg_id: str,
    text: str,
    *,
    input_tokens: int = 450,
    output_tokens: int = 90,
) -> dict[str, Any]:
    return {
        "status": 200,
        "body": {
            "id": msg_id,
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
    }


def gemini_tool_call_response(
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    *,
    input_tokens: int = 550,
    output_tokens: int = 110,
) -> dict[str, Any]:
    return {
        "status": 200,
        "body": {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "functionCall": {
                                    "id": call_id,
                                    "name": name,
                                    "args": arguments,
                                }
                            }
                        ],
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": input_tokens,
                "candidatesTokenCount": output_tokens,
            },
        },
    }


def gemini_text_response(
    text: str,
    *,
    input_tokens: int = 380,
    output_tokens: int = 75,
) -> dict[str, Any]:
    return {
        "status": 200,
        "body": {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [{"text": text}],
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": input_tokens,
                "candidatesTokenCount": output_tokens,
            },
        },
    }


@dataclass
class HiredAgent:
    agent_id: str
    grant_id: str
    grant_scope: str
    profile: AgentProfileBinding


class CoreCompanyHarness:
    """Self-contained isolated Core-only Sourdough company workspace for E2E tests."""

    def __init__(self, *, prefix: str = "sd-fas-") -> None:
        self._root_tmp = TemporaryDirectory(prefix=prefix)
        self._sock_tmp = TemporaryDirectory(prefix="sd-", dir="/tmp")
        self.root = Path(self._root_tmp.name)
        self.sock_dir = Path(self._sock_tmp.name)
        self.store = self.root / "company.sqlite"
        self.leases = self.root / "leases"
        self.evaluator_store = self.root / "evals" / "evaluator.sqlite"
        self.leases.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.leases, 0o700)
        self.evaluator_store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.evaluator_store.parent, 0o700)
        self.receipt: FoundingReceipt | None = None
        self.founder_profile: AgentProfileBinding | None = None

    def close(self) -> None:
        self._sock_tmp.cleanup()
        self._root_tmp.cleanup()

    def __enter__(self) -> CoreCompanyHarness:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def company_id(self) -> str:
        assert self.receipt is not None
        return self.receipt.company_id

    @property
    def founder_id(self) -> str:
        assert self.receipt is not None
        return self.receipt.founder_id

    @property
    def founder_grant_id(self) -> str:
        assert self.receipt is not None
        return self.receipt.grant_id

    def found_company(
        self,
        *,
        setup_identity: str = "fas-e2e-setup",
        charter_revision: str = "charter-v1",
        founder_scope: str = "manage-company",
        profile: AgentProfileBinding | None = None,
    ) -> FoundingReceipt:
        resolved_profile = profile or AgentProfileBinding(
            provider=PROVIDER_OPENAI,
            model="gpt-5-mini",
            revision="v1",
            credential_handle_ref="envref:SD_OPENAI_KEY",
        )
        self.founder_profile = resolved_profile
        self.receipt = found(
            self.store,
            FoundingTerms(
                setup_identity=setup_identity,
                charter_revision=charter_revision,
                founder_scope=founder_scope,
                execution_profile=resolved_profile.profile_id(),
            ),
        )
        return self.receipt

    def writer(self) -> Any:
        return hold_company_writer(
            self.store, self.company_id, lease_directory=self.leases
        )

    def ensure_agent_desk(self, agent_id: str, execution_profile: str) -> None:
        with self.writer() as w:
            with closing(open_writer(self.store, lease=w)) as db, write_tx(db):
                ensure_private_desk(db, self.company_id, agent_id, execution_profile)

    def hire_agent(
        self,
        agent_id: str,
        *,
        grant_scope: str = "assessment",
        profile: AgentProfileBinding | None = None,
        allocated_turns: int = 20,
        project_id: str | None = None,
        grant_id: str | None = None,
    ) -> HiredAgent:
        resolved_profile = profile or AgentProfileBinding(
            provider=PROVIDER_ANTHROPIC,
            model="claude-sonnet-4-5",
            revision="v1",
            credential_handle_ref="envref:SD_ANTHROPIC_KEY",
        )
        gid = grant_id or f"grant-{agent_id}-{uuid4().hex[:6]}"
        profile_str = resolved_profile.profile_id()
        now = time_ns()
        with self.writer() as w:
            with closing(open_writer(self.store, lease=w)) as db, write_tx(db):
                row = db.execute(
                    "SELECT id FROM standing_grant WHERE agent_id = ? AND scope = 'manage-company' LIMIT 1",
                    (self.founder_id,),
                ).fetchone()
                manager_grant = str(row[0]) if row else self.founder_grant_id
                db.execute(
                    """INSERT OR IGNORE INTO staffing_authority
                       VALUES (?, ?, ?, 16, ?, 'manage-company')""",
                    (manager_grant, profile_str, grant_scope, allocated_turns),
                )
                db.execute(
                    "INSERT INTO agent (id, company_id, execution_profile) VALUES (?, ?, ?)",
                    (agent_id, self.company_id, profile_str),
                )
                db.execute(
                    "INSERT INTO standing_grant (id, agent_id, scope) VALUES (?, ?, ?)",
                    (gid, agent_id, grant_scope),
                )
                history_id = f"hire-hist-{agent_id}-{uuid4().hex[:6]}"
                hire_run_id = f"hire-run-{agent_id}-{uuid4().hex[:6]}"
                choice_id = f"hire-choice-{agent_id}-{uuid4().hex[:6]}"
                req_id = f"hire-req-{agent_id}-{uuid4().hex[:6]}"
                db.execute(
                    """INSERT INTO work_items (
                           work_item_id, company_id, owner_agent_id, duty_kind, state,
                           source_kind, source_id, payload_json, created_at_ns, updated_at_ns
                       ) VALUES (?, ?, ?, 'work.staffing', 'settled', 'staffing', ?, '{}', ?, ?)""",
                    (
                        history_id,
                        self.company_id,
                        self.founder_id,
                        history_id,
                        now,
                        now,
                    ),
                )
                db.execute(
                    """INSERT INTO work_runs (
                           run_id, company_id, work_item_id, agent_id, duty_kind, status,
                           fencing_token, budget_ceiling_minor, created_at_ns, updated_at_ns
                       ) VALUES (?, ?, ?, ?, 'work.staffing', 'completed', 1, 0, ?, ?)""",
                    (
                        hire_run_id,
                        self.company_id,
                        history_id,
                        self.founder_id,
                        now,
                        now,
                    ),
                )
                evidence = json.dumps({"project_id": project_id} if project_id else {})
                db.execute(
                    "INSERT INTO staffing_assignment VALUES (?, ?, ?, 'fas', ?)",
                    (history_id, manager_grant, evidence, now),
                )
                db.execute(
                    "INSERT INTO staffing_read VALUES (?, ?, 'fas', ?)",
                    (hire_run_id, evidence, now),
                )
                db.execute(
                    "INSERT INTO staffing_choice VALUES (?, ?, ?, ?, ?)",
                    (history_id, hire_run_id, choice_id, evidence, now),
                )
                db.execute(
                    "INSERT INTO hire_receipt VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        req_id,
                        choice_id,
                        manager_grant,
                        agent_id,
                        gid,
                        allocated_turns,
                        "{}",
                        now,
                    ),
                )
                ensure_private_desk(db, self.company_id, agent_id, profile_str)
                has_binding = (
                    db.execute(
                        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='agent_runtime_binding'"
                    ).fetchone()
                    is not None
                )
                if has_binding:
                    db.execute(
                        """INSERT OR REPLACE INTO agent_runtime_binding (
                               agent_id, company_id, provider, model, revision,
                               sandbox_backend, credential_handle_ref, profile_id,
                               created_at_ns, updated_at_ns
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            agent_id,
                            self.company_id,
                            resolved_profile.provider,
                            resolved_profile.model,
                            resolved_profile.revision,
                            resolved_profile.sandbox_backend,
                            resolved_profile.credential_handle_ref,
                            profile_str,
                            now,
                            now,
                        ),
                    )
        return HiredAgent(
            agent_id=agent_id,
            grant_id=gid,
            grant_scope=grant_scope,
            profile=resolved_profile,
        )

    def create_project(
        self,
        project_id: str,
        members: Sequence[str],
        *,
        publishers: Sequence[str],
        expected_revision: str | None = None,
        peer_responders: Sequence[str] | None = None,
    ) -> str:
        with self.writer() as w:
            kwargs: dict[str, Any] = {
                "publishers": tuple(publishers),
                "expected_revision": expected_revision,
            }
            if peer_responders is not None:
                kwargs["peer_responders"] = tuple(peer_responders)
            return assign_project(
                w,
                self.founder_grant_id,
                project_id,
                tuple(members),
                **kwargs,
            )

    def open_work_run_claim(
        self,
        agent_id: str,
        grant_id: str,
        grant_scope: str,
        *,
        duty_kind: str = "work.assessment_review",
        purpose: str = "assessment_review",
        source_id: str | None = None,
        now_ns: int | None = None,
        budget_ceiling_minor: int = 5000,
    ) -> tuple[WorkItem, WorkRun, Any]:
        """Create and claim a canonical WorkItem + WorkRun and return a WorkRunClaim."""
        WorkRunClaim = lazy_attr("sourdough.work.claims", "WorkRunClaim")
        ts = time_ns() if now_ns is None else now_ns
        with self.writer() as w:
            with closing(open_writer(self.store, lease=w)) as db, write_tx(db):
                item, _ = create_work_item(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=agent_id,
                    duty_kind=duty_kind,
                    source_kind="e2e",
                    source_id=source_id or f"src-{uuid4().hex[:8]}",
                    now_ns=ts,
                )
                run = claim_work_run(
                    db,
                    company_id=self.company_id,
                    work_item_id=item.work_item_id,
                    lease_owner="e2e-harness",
                    lease_ttl_ns=60_000_000_000,
                    budget_ceiling_minor=budget_ceiling_minor,
                    now_ns=ts,
                )
        claim = WorkRunClaim(
            company_id=self.company_id,
            founder_id=agent_id,
            duty_id=item.work_item_id,
            run_id=run.run_id,
            fencing_token=run.fencing_token,
            grant_id=grant_id,
            grant_scope=grant_scope,
            purpose=purpose,
        )
        return item, run, claim

    def make_runtime(
        self,
        registry: DutyRegistry,
        *,
        clock: Callable[[], int] | None = None,
    ) -> CompanyRuntime:
        return CompanyRuntime(
            self.store,
            self.company_id,
            registry,
            lease_directory=self.leases,
            clock=clock,
        )

    def max_seq(self) -> int:
        with closing(open_reader(self.store)) as db, read_tx(db):
            return max_event_seq(db, self.company_id)

    def agent_desk_path(self, agent_id: str) -> Path:
        return desk_directory(self.store, agent_id)

    def company_desks_root(self) -> Path:
        return desks_root(self.store)

    def register_discovery_responsibility(
        self,
        agent_id: str,
        *,
        duty_kind: str = "work.discovery_review",
        remit: str = "Monitor assigned project publications and respond cleanly.",
        readable_scope: Sequence[str] = ("shared",),
        now_ns: int = 10_000,
    ) -> str:
        with self.writer() as w:
            with closing(open_writer(self.store, lease=w)) as db, write_tx(db):
                resp = register_responsibility(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=agent_id,
                    duty_kind=duty_kind,
                    remit=remit,
                    readable_scope=list(readable_scope),
                    now_ns=now_ns,
                )
                return resp.responsibility_id

    def emit_audit(
        self,
        *,
        domain: str,
        entity_type: str,
        entity_id: str,
        event_type: str,
        actor_id: str,
        payload: dict[str, Any],
        now_ns: int,
    ) -> None:
        with self.writer() as w:
            with closing(open_writer(self.store, lease=w)) as db, write_tx(db):
                append_audit_event(
                    db,
                    company_id=self.company_id,
                    domain=domain,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    event_type=event_type,
                    actor_id=actor_id,
                    payload=payload,
                    recorded_at_ns=now_ns,
                )


def default_secret_resolver(
    *, canary_prefix: str = "sk-canary-"
) -> tuple[InMemorySecretResolver, tuple[str, ...]]:
    """Build an InMemorySecretResolver with unique canary tokens for leak assertions."""
    openai_secret = f"{canary_prefix}openai-{uuid4().hex[:8]}"
    anthropic_secret = f"{canary_prefix}anthropic-{uuid4().hex[:8]}"
    gemini_secret = f"{canary_prefix}gemini-{uuid4().hex[:8]}"
    cli_secret = f"{canary_prefix}codex-{uuid4().hex[:8]}"
    resolver = InMemorySecretResolver(
        {
            "envref:SD_OPENAI_KEY": openai_secret,
            "envref:SD_ANTHROPIC_KEY": anthropic_secret,
            "envref:SD_GEMINI_KEY": gemini_secret,
            "envref:SD_CODEX_KEY": cli_secret,
        }
    )
    return resolver, (openai_secret, anthropic_secret, gemini_secret, cli_secret)


def make_broker_for_run(
    *,
    company_id: str,
    agent_id: str,
    run_id: str,
    fencing_token: int,
    handlers: dict[str, Any],
    max_tool_calls: int = 8,
) -> OuterToolBroker:
    return OuterToolBroker(
        company_id=company_id,
        agent_id=agent_id,
        run_id=run_id,
        fencing_token=fencing_token,
        handlers=handlers,
        max_tool_calls=max_tool_calls,
    )


def has_command_subparser(subcommand: str) -> bool:
    proc = run_cli(subcommand, "--help")
    return proc.returncode == 0


def count_rows(
    store: Path, table: str, where_sql: str = "", params: tuple[Any, ...] = ()
) -> int:
    sql = f'SELECT COUNT(*) FROM "{table}"'
    if where_sql:
        sql += f" WHERE {where_sql}"
    return int(query_ro(store, sql, params)[0][0])


def file_mode_bits(path: Path) -> int:
    return os.lstat(path).st_mode & 0o777


def run_shift_for_claim(
    harness: CoreCompanyHarness,
    *,
    item: WorkItem,
    run: WorkRun,
    profile: AgentProfileBinding,
    writer: Any | None = None,
    adapter_registry: Any | None = None,
    secret_resolver: InMemorySecretResolver | None = None,
    mandate_summary: str = "Execute assigned duty.",
    instruction: str = "Complete the assigned task.",
    default_budget_ceiling_minor: int = 5000,
    turn_id: str = "turn-1",
    purpose: str | None = None,
    base_tools: Sequence[Any] = (),
    base_handlers: Mapping[str, Any] = (),
    history_notes: Sequence[str] = (),
    open_receipts: Sequence[dict[str, Any]] = (),
    include_core_desk_tools: bool = True,
    include_plugin_tools: bool = True,
    extra_recoverable_exceptions: tuple[type[BaseException], ...] = (),
    max_tool_calls: int = 16,
    timeout_seconds: float = 30.0,
    active_methods_provider: Any = None,
) -> Any:
    """Invoke landed ShiftRunner using canonical DutyContext and ToolContribution wiring."""
    ShiftRunner = lazy_attr("sourdough.runtime.shift_runner", "ShiftRunner")
    DutyContext = lazy_attr("sourdough.runtime.registry", "DutyContext")
    ToolContribution = lazy_attr("sourdough.runtime.domains", "ToolContribution")
    _read_agent_state = lazy_attr("sourdough.runtime.handlers", "_read_agent_state")
    _resolve_profile = lazy_attr("sourdough.runtime.handlers", "_resolve_profile")

    if adapter_registry is None:
        resolver = secret_resolver or default_secret_resolver()[0]
        adapter_registry = build_default_adapter_registry(secret_resolver=resolver)

    runner = ShiftRunner(
        adapter_registry=adapter_registry,
        profile_bindings={item.owner_agent_id: profile},
        default_budget_ceiling_minor=default_budget_ceiling_minor,
        read_agent_state=_read_agent_state,
        resolve_profile=_resolve_profile,
        contribute_tools=lambda _qctx: ToolContribution(),
        active_methods_provider=active_methods_provider,
    )

    def _invoke(active_writer: Any) -> Any:
        ctx = DutyContext(
            writer=active_writer,
            company_id=harness.company_id,
            work_item=item,
            run=run,
        )
        return runner.run(
            ctx,
            mandate_summary=mandate_summary,
            instruction=instruction,
            turn_id=turn_id,
            purpose=purpose,
            base_tools=base_tools,
            base_handlers=base_handlers,
            history_notes=history_notes,
            open_receipts=open_receipts,
            include_core_desk_tools=include_core_desk_tools,
            include_plugin_tools=include_plugin_tools,
            extra_recoverable_exceptions=extra_recoverable_exceptions,
            max_tool_calls=max_tool_calls,
            timeout_seconds=timeout_seconds,
        )

    if writer is not None:
        return _invoke(writer)
    with harness.writer() as w:
        return _invoke(w)


@dataclass(frozen=True)
class PeerQuestion:
    request_key: str
    recipient_id: str
    question: str
    expected_response: str
    expires_at: int
    asset_id: str = ""
    asset_revision: str = ""


@dataclass(frozen=True)
class PeerWait:
    request_id: str
    response_duty: str
    requester_duty: str


def _peer_now_ns(now: int | None) -> int:
    return time_ns() if now is None else int(now) * 1_000_000_000


def _peer_lease_ttl_ns(now_ns: int) -> int:
    wall = time_ns()
    return max(60_000_000_000, wall - now_ns + 60_000_000_000)


def request_peer_response(
    writer: Any,
    claim: WorkRunClaim,
    question: PeerQuestion,
    *,
    now: int | None = None,
) -> PeerWait:
    """Open a canonical work_peer_requests round-trip on the Work Kernel."""
    now_ns = _peer_now_ns(now)
    evidence_refs: list[str] = []
    if question.asset_id or question.asset_revision:
        evidence_refs.append(
            f"shared_publication:{question.asset_id}@{question.asset_revision}"
        )
    with write_uow(writer) as db:
        req, _ = open_peer_request(
            db,
            company_id=writer.company_id,
            requester_work_item_id=claim.duty_id,
            requester_run_id=claim.run_id,
            fencing_token=claim.fencing_token,
            recipient_agent_id=question.recipient_id,
            question=question.question,
            expected_decision=question.expected_response,
            evidence_refs=evidence_refs,
            deadline_ns=int(question.expires_at) * 1_000_000_000,
            request_id=f"peer-req-{claim.duty_id}-{question.request_key}",
            request_key=question.request_key,
            now_ns=now_ns,
        )
    return PeerWait(
        request_id=req.request_id,
        response_duty=req.response_work_item_id,
        requester_duty=req.requester_work_item_id,
    )


def claim_peer_response(
    writer: Any,
    profile: str,
    *,
    now: int | None = None,
) -> WorkRunClaim | None:
    """Claim the next due work.peer_response item for an active agent matching profile."""
    now_ns = _peer_now_ns(now)
    with write_uow(writer) as db:
        rows = db.execute(
            """SELECT wi.work_item_id, wi.owner_agent_id, a.execution_profile,
                      pr.request_id, pr.deadline_ns
               FROM work_items wi
               JOIN agent a ON a.id = wi.owner_agent_id
               JOIN work_peer_requests pr
                 ON pr.company_id = wi.company_id
                AND pr.response_work_item_id = wi.work_item_id
               WHERE wi.company_id = ?
                 AND wi.duty_kind = 'work.peer_response'
                 AND wi.state = 'due'
                 AND a.execution_profile = ?
               ORDER BY wi.created_at_ns, wi.rowid""",
            (writer.company_id, profile),
        ).fetchall()
        for work_item_id, owner_id, exec_profile, req_id, deadline_ns in rows:
            if now_ns >= int(deadline_ns):
                resolve_peer_request(
                    db,
                    company_id=writer.company_id,
                    request_id=str(req_id),
                    actor_id="work_scheduler",
                    resolution_state="expired",
                    response_payload={"reason": "deadline_elapsed"},
                    now_ns=now_ns,
                )
                continue
            if not has_authorized_peer_response_item(
                db, writer.company_id, str(work_item_id)
            ):
                continue
            grant_row = db.execute(
                """SELECT sg.id, sg.scope FROM standing_grant sg
                   WHERE sg.agent_id = ?
                     AND lower(trim(sg.scope)) != 'revoked'
                   ORDER BY sg.rowid LIMIT 1""",
                (str(owner_id),),
            ).fetchone()
            if grant_row is None:
                continue
            run = claim_work_run(
                db,
                company_id=writer.company_id,
                work_item_id=str(work_item_id),
                lease_owner="e2e-peer-worker",
                lease_ttl_ns=_peer_lease_ttl_ns(now_ns),
                now_ns=now_ns,
            )
            return WorkRunClaim(
                company_id=writer.company_id,
                founder_id=str(owner_id),
                duty_id=str(work_item_id),
                run_id=run.run_id,
                fencing_token=run.fencing_token,
                grant_id=str(grant_row[0]),
                grant_scope=str(grant_row[1]),
                purpose="peer_response",
                execution_profile=str(exec_profile),
            )
    return None


def read_peer_question(
    writer: Any,
    claim: WorkRunClaim,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    """Record a canonical peer request read and load any referenced shared publication."""
    now_ns = _peer_now_ns(now)
    with write_uow(writer) as db:
        row = db.execute(
            """SELECT request_id FROM work_peer_requests
               WHERE company_id = ? AND response_work_item_id = ?""",
            (writer.company_id, claim.duty_id),
        ).fetchone()
        if row is None:
            raise WorkKernelRefused("Peer request not found")
        req = record_peer_request_read(
            db,
            company_id=writer.company_id,
            request_id=str(row[0]),
            actor_id=claim.founder_id,
            response_run_id=claim.run_id,
            response_fencing_token=claim.fencing_token,
            now_ns=now_ns,
        )
        evidence: dict[str, Any] | None = None
        refs = json.loads(req.evidence_refs_json)
        for ref in refs if isinstance(refs, list) else ():
            if isinstance(ref, str) and ref.startswith("shared_publication:"):
                asset_id = ref.removeprefix("shared_publication:").split("@", 1)[0]
                pub = db.execute(
                    """SELECT asset_id, author_id, content
                       FROM shared_publication
                       WHERE company_id = ? AND asset_id = ?""",
                    (writer.company_id, asset_id),
                ).fetchone()
                if pub is not None:
                    evidence = {
                        "asset_id": str(pub[0]),
                        "author_id": str(pub[1]),
                        "content": str(pub[2]),
                    }
                    break
        return {
            "request_id": req.request_id,
            "question": req.question,
            "expected_response": req.expected_decision,
            "evidence": evidence,
        }


def answer_peer_question(
    writer: Any,
    claim: WorkRunClaim,
    outcome: str,
    answer: str,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    """Resolve a canonical peer request and complete the response run on first settlement."""
    now_ns = _peer_now_ns(now)
    with write_uow(writer) as db:
        row = db.execute(
            """SELECT request_id FROM work_peer_requests
               WHERE company_id = ? AND response_work_item_id = ?""",
            (writer.company_id, claim.duty_id),
        ).fetchone()
        if row is None:
            raise WorkKernelRefused("Peer request not found")
        req, resolved = resolve_peer_request(
            db,
            company_id=writer.company_id,
            request_id=str(row[0]),
            actor_id=claim.founder_id,
            resolution_state=outcome,
            response_payload={"answer": answer},
            response_run_id=claim.run_id,
            response_fencing_token=claim.fencing_token,
            strict_replay=True,
            now_ns=now_ns,
        )
        if resolved:
            complete_work_run(
                db,
                claim.run_id,
                claim.fencing_token,
                outcome={"state": outcome},
                now_ns=now_ns,
            )
        return {
            "request_id": req.request_id,
            "outcome": req.state,
            "answer": answer,
        }


def claim_resumed_peer_work(
    writer: Any,
    profile: str,
    *,
    now: int | None = None,
) -> WorkRunClaim | None:
    """Expire timed-out peer requests, then claim and bind the next woken requester work item."""
    now_ns = _peer_now_ns(now)
    with write_uow(writer) as db:
        expired_rows = db.execute(
            """SELECT request_id FROM work_peer_requests
               WHERE company_id = ? AND state = 'open' AND deadline_ns <= ?
               ORDER BY deadline_ns, rowid""",
            (writer.company_id, now_ns),
        ).fetchall()
        for (exp_req_id,) in expired_rows:
            resolve_peer_request(
                db,
                company_id=writer.company_id,
                request_id=str(exp_req_id),
                actor_id="work_scheduler",
                resolution_state="expired",
                response_payload={"reason": "deadline_elapsed"},
                now_ns=now_ns,
            )
        rows = db.execute(
            """SELECT pr.request_id, wi.work_item_id, wi.owner_agent_id,
                      wi.duty_kind, a.execution_profile
               FROM work_peer_requests pr
               JOIN work_items wi
                 ON wi.company_id = pr.company_id
                AND wi.work_item_id = pr.requester_work_item_id
               JOIN agent a ON a.id = wi.owner_agent_id
               WHERE pr.company_id = ?
                 AND pr.state != 'open'
                 AND pr.resumed_run_id IS NULL
                 AND wi.state = 'due'
                 AND a.execution_profile = ?
               ORDER BY pr.resolved_at_ns, pr.rowid""",
            (writer.company_id, profile),
        ).fetchall()
        for req_id, work_item_id, owner_id, duty_kind, exec_profile in rows:
            if employment_cutoff(db, str(owner_id)) is not None:
                continue
            if not has_active_grant(db, writer.company_id, str(owner_id)):
                continue
            grant_row = db.execute(
                """SELECT sg.id, sg.scope FROM standing_grant sg
                   WHERE sg.agent_id = ?
                     AND lower(trim(sg.scope)) != 'revoked'
                   ORDER BY sg.rowid LIMIT 1""",
                (str(owner_id),),
            ).fetchone()
            if grant_row is None:
                continue
            run = claim_work_run(
                db,
                company_id=writer.company_id,
                work_item_id=str(work_item_id),
                lease_owner="e2e-peer-resume",
                lease_ttl_ns=_peer_lease_ttl_ns(now_ns),
                now_ns=now_ns,
            )
            mark_peer_request_resumed(
                db,
                company_id=writer.company_id,
                request_id=str(req_id),
                resumed_run_id=run.run_id,
            )
            purpose = (
                "peer_response"
                if str(duty_kind) == "work.peer_response"
                else "assessment_review"
            )
            return WorkRunClaim(
                company_id=writer.company_id,
                founder_id=str(owner_id),
                duty_id=str(work_item_id),
                run_id=run.run_id,
                fencing_token=run.fencing_token,
                grant_id=str(grant_row[0]),
                grant_scope=str(grant_row[1]),
                purpose=purpose,
                execution_profile=str(exec_profile),
            )
    return None


def read_peer_outcome(writer: Any, claim: WorkRunClaim) -> dict[str, Any] | None:
    """Read the resolved peer outcome for a resumed requester work item."""
    with scoped_reader(writer.store) as db:
        return read_peer_request_outcome(
            db,
            company_id=writer.company_id,
            requester_work_item_id=claim.duty_id,
            actor_id=claim.founder_id,
        )

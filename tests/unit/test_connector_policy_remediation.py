"""Comprehensive regression tests for Wave 1 pre-merge P0/P1/P2 remediation & external/ DIP."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import pathlib
import subprocess
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, Literal

import httpx
import pytest
from alembic import command as alembic_cmd
from alembic.config import Config as AlembicConfig
from external.connectors.loader import discover_declarative_presets
from external.drivers.http_webhook import HttpWebhookAdapter, HttpWebhookConfig
from external.drivers.http_webhook.models import append_query_params, resolve_endpoint_url
from external.drivers.mcp import McpConnectorAdapter, McpConnectorConfig, compute_tool_schema_hash
from external.sdk.webhook_verify import verify_webhook_signature
from sqlalchemy import create_engine, inspect, text
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company import (
    BootstrapDeps,
    BootstrapRequest,
    BoundedViewCache,
    ConnectorService,
    ConnectorServiceHooks,
    HireAgentInput,
    LedgerService,
    PinnedSsrfHttpClient,
    RegisterConnectorInput,
    SsrfPolicy,
    load_template_bundle,
    run_bootstrap,
)
from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.http_client import is_blocked_ip
from sourdough.company.connectors.plugin_loader import load_connector_plugins
from sourdough.company.connectors.stream_runner import (
    ConnectorStreamManager,
    StreamManagerDeps,
    StreamTarget,
)
from sourdough.company.governance.pause import OperationalPauseService
from sourdough.company.governance.policy_service import BindPolicyInput
from sourdough.company.ledger.service import LedgerLegInput, ManualTransactionInput
from sourdough.company.work.publish import PublishCoordinator, PublishFlowInput
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    InvokeFailed,
    InvokeSucceeded,
    NormalizedInboundEvent,
    RawWebhookRequest,
    StreamOpenSpec,
)
from sourdough.foundation.contracts.repos import (
    PublishRequest,
    PublishResult,
    RepoBranch,
    RepoCommit,
    RepoFileEntry,
    UpstreamAuth,
)
from sourdough.foundation.contracts.state_models import (
    ConnectorOutboxRecord,
    ConnectorRecord,
    LedgerAccountRecord,
    PolicyStatementRecord,
)
from sourdough.foundation.errors import (
    ExternalTransportError,
    NotFoundError,
    PolicyDeniedError,
    SchemaDriftError,
    ValidationFailedError,
)
from sourdough.foundation.protected_paths import (
    DEFAULT_PROTECTED_PATHS,
    glob_matches_path,
)
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.runtime.secrets.env import EnvSecretStore
from sourdough.runtime.secrets.file import FileSecretStore
from sourdough.server import build_control_plane


def _alembic_cfg(db_path: pathlib.Path) -> AlembicConfig:
    cfg = AlembicConfig()
    mig_dir = (
        pathlib.Path(__file__).resolve().parents[2]
        / "src"
        / "sourdough"
        / "foundation"
        / "storage"
        / "alembic"
    )
    cfg.set_main_option("script_location", str(mig_dir))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def test_p0_1_alembic_0006_fk_safe_upgrade_with_existing_outbox_rows(
    tmp_path: pathlib.Path,
) -> None:
    """P0-1: Upgrading real 0005 SQLite DB containing connector_outbox rows with FK ON succeeds."""
    db_path = tmp_path / "fk_upgrade.sqlite3"
    cfg = _alembic_cfg(db_path)
    alembic_cmd.upgrade(cfg, "0005")

    eng = create_engine(f"sqlite:///{db_path}")
    with eng.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys = ON"))
        conn.execute(
            text(
                "INSERT INTO connectors (connector_id, name, adapter_type, ledger_authority, "
                "config_json, auth_kind, inbound_mode, call_policy_json, status, "
                "created_at_ns, updated_at_ns) VALUES "
                "('conn-1', 'broker', 'http_webhook', 'none', '{}', 'none', 'webhook', "
                "'{}', 'active', 1, 1)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO connector_outbox (outbox_id, idempotency_key, connector_id, "
                "action_name, actor_id, request_hash, state, created_at_ns, updated_at_ns) "
                "VALUES ('ob-1', 'ik-1', 'conn-1', 'place_order', 'agent:ceo', 'h1', "
                "'succeeded', 1, 1)"
            )
        )
    eng.dispose()

    # Boot real SqlStateStore (enables PRAGMA foreign_keys = ON before alembic upgrade head).
    store = SqlStateStore(f"sqlite:///{db_path}", run_migrations=True)
    try:
        with store.begin_read() as ro:
            rec = ro.connectors.get_connector("broker")
            ob = ro.connectors.get_outbox("ob-1")
            assert rec is not None and rec.cached_actions_json == "[]" and rec.preset_id is None
            assert ob is not None and ob.connector_id == "conn-1"
        with store._write_engine.connect() as conn:
            assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
            assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
            cols = {c["name"] for c in inspect(conn).get_columns("connectors")}
            assert {"cached_actions_json", "preset_id"}.issubset(cols)
        # Verify inbound_mode='stream' and preset_id persist cleanly after migration.
        with store.begin_write() as uow:
            uow.connectors.upsert_connector(
                ConnectorRecord(
                    connector_id="conn-2",
                    name="gh",
                    adapter_type="mcp",
                    ledger_authority="none",
                    config_json="{}",
                    auth_kind="none",
                    inbound_mode="stream",
                    call_policy_json="{}",
                    status="active",
                    created_at_ns=2,
                    updated_at_ns=2,
                    preset_id="github",
                )
            )
            uow.commit()
    finally:
        store.close()

    # Idempotent re-upgrade & downgrade/re-upgrade preserve rows.
    alembic_cmd.upgrade(cfg, "head")
    alembic_cmd.downgrade(cfg, "0005")
    alembic_cmd.upgrade(cfg, "head")
    store2 = SqlStateStore(f"sqlite:///{db_path}", run_migrations=False)
    try:
        with store2.begin_read() as ro:
            assert ro.connectors.get_connector("broker") is not None
            assert ro.connectors.get_outbox("ob-1") is not None
    finally:
        store2.close()


@pytest.mark.asyncio
async def test_p0_2_ceo_hires_specialist_with_connector_boundary_without_wildcard_self_grant(
    tmp_path: pathlib.Path,
) -> None:
    """P0-2: CEO hires specialist with connector.* boundary without wildcard self-grant."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        spec, files = load_template_bundle(
            pathlib.Path(__file__).resolve().parents[2] / "templates" / "founding"
        )
        await run_bootstrap(
            BootstrapDeps(
                state=rt.state,
                repo=rt.repo,
                policies=rt.policies,
                agents=rt.agents,
                work_board=rt.work_board,
                timers=rt.timer_scheduler,
                audit=rt.audit,
            ),
            BootstrapRequest(template_spec=spec, repo_files=files, actor_id="board:owner"),
        )

        # 1. CEO can hire analyst with specialist grant + boundary (connector.*)
        analyst = rt.agents.hire(
            HireAgentInput(
                agent_id="analyst",
                mission="Research workflows",
                execution_profile_ref="default",
                actor_id="agent:ceo",
                grant_policy_ids=("specialist-contributor-policy",),
                boundary_policy_ids=("specialist-contributor-boundary",),
            )
        )
        assert analyst.agent_id == "analyst"

        # 2. CEO CANNOT grant connector.* to self or analyst, nor upsert a connector.* policy!
        with rt.state.begin_read() as ro:
            ceo_b = ro.policies.get_policy_by_name("founding-ceo-boundary")
            spec_b = ro.policies.get_policy_by_name("specialist-contributor-boundary")
            assert ceo_b is not None and spec_b is not None
        with pytest.raises(PolicyDeniedError):
            rt.policies.bind_policy(
                BindPolicyInput(
                    subject_id="agent:ceo",
                    policy_id=ceo_b.policy_id,
                    binding_kind="grant",
                    actor_id="agent:ceo",
                )
            )
        with pytest.raises(PolicyDeniedError):
            rt.policies.bind_policy(
                BindPolicyInput(
                    subject_id="agent:analyst",
                    policy_id=spec_b.policy_id,
                    binding_kind="grant",
                    actor_id="agent:ceo",
                )
            )
        with pytest.raises(PolicyDeniedError):
            rt.policies.upsert_policy(
                name="ceo-illegal-wildcard",
                description="Escalate connector.*",
                statements=[PolicyStatementRecord("", "", "allow", "connector.*", "*", "{}")],
                actor_id="agent:ceo",
            )

        # 3. Analyst starts with ZERO connector access until Board grants it.
        assert not rt.policies.authorize(
            actor_id="agent:analyst",
            action="connector.nt.get_diagnostics",
            resource="connector:nt",
            context={"ledger_authority": "none", "effect_class": "read"},
        ).allowed
        grant_pol = rt.policies.upsert_policy(
            name="conn-grant-nt-analyst",
            description="Scoped grant",
            statements=[
                PolicyStatementRecord(
                    "", "", "allow", "connector.nt.get_diagnostics", "connector:nt", "{}"
                )
            ],
            actor_id="board:owner",
        )
        rt.policies.bind_policy(
            BindPolicyInput(
                subject_id="agent:analyst",
                policy_id=grant_pol.policy_id,
                binding_kind="grant",
                resource_scope="connector:nt",
                actor_id="board:owner",
            )
        )
        assert rt.policies.authorize(
            actor_id="agent:analyst",
            action="connector.nt.get_diagnostics",
            resource="connector:nt",
            context={"ledger_authority": "none", "effect_class": "read"},
        ).allowed
        # CEO holds non-authoritative connector authority for autonomous delegation,
        # while authoritative ledger connectors remain strictly Board-gated.
        assert rt.policies.authorize(
            actor_id="agent:ceo",
            action="connector.nt.get_diagnostics",
            resource="connector:nt",
            context={"ledger_authority": "none", "effect_class": "read"},
        ).allowed
        assert not rt.policies.authorize(
            actor_id="agent:ceo",
            action="connector.nt.get_diagnostics",
            resource="connector:nt",
            context={"ledger_authority": "authoritative", "effect_class": "read"},
        ).allowed
    finally:
        rt.state.close()


class _FakeRemoteRepoStore:
    """Non-local RepoStore fake verifying PublishCoordinator enforces protected paths."""

    backend_name = "fake_remote"

    def __init__(self, files: dict[str, bytes], changed: tuple[str, ...]) -> None:
        self._files = dict(files)
        self._changed = changed
        self.merged: list[str] = []

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    def ensure_repo(
        self,
        *,
        initial_files: Mapping[str, bytes] | None = None,
        author_name: str = "Sourdough",
        author_email: str = "sourdough@local",
    ) -> str:
        return "sha0"

    def resolve_upstream_auth(self) -> UpstreamAuth | None:
        return None

    def list_files(self, *, ref: str = "main", prefix: str = "") -> Sequence[RepoFileEntry]:
        return ()

    def read_file(self, path: str, *, ref: str = "main") -> bytes:
        if path not in self._files:
            raise NotFoundError(path)
        return self._files[path]

    def get_blob_sha(self, path: str, *, ref: str = "main") -> str | None:
        return "blob-sha" if path in self._files else None

    def write_file(self, request: Any) -> Any:
        from sourdough.foundation.contracts.repos import RepoWriteResult

        self._files[request.path] = request.content
        return RepoWriteResult(
            request.path, request.branch or "main", "sha-w", "blob-w", len(request.content)
        )

    def log(self, *, ref: str = "main", path: str = "", limit: int = 20) -> Sequence[RepoCommit]:
        return ()

    def diff(self, base_ref: str, head_ref: str, *, path: str = "") -> str:
        return ""

    def rollback(
        self,
        path_prefix: str,
        target_sha: str,
        *,
        actor_name: str,
        actor_email: str,
        reason: str = "",
    ) -> str:
        return "sha-rb"

    def list_branches(self, *, prefix: str = "") -> Sequence[RepoBranch]:
        return ()

    def publish_change(self, request: PublishRequest) -> PublishResult:
        if request.dry_run or request.mode == "propose":
            return PublishResult("dry_run", request.branch, "main", None, None, self._changed)
        self.merged.append(request.branch)
        return PublishResult("merged", request.branch, "main", "sha-m", None, self._changed)


@pytest.mark.asyncio
async def test_p0_4_protected_paths_globs_defaults_and_coordinator(
    tmp_path: pathlib.Path,
) -> None:
    """P0-4: Segment-aware ** globs, built-in defaults, and PublishCoordinator enforcement."""
    assert "CHARTER.md" in DEFAULT_PROTECTED_PATHS
    assert ".sourdough/checks.json" in DEFAULT_PROTECTED_PATHS
    assert ".sourdough/protected_paths.json" in DEFAULT_PROTECTED_PATHS
    assert glob_matches_path("company/runner.py", "company/**/runner.py")
    assert glob_matches_path("company/a/b/runner.py", "company/**/runner.py")
    assert glob_matches_path("company/a.py", "company/*.py")
    assert not glob_matches_path("company/a/b.py", "company/*.py")

    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    cfg_mgr = ConfigManager(tmp_path / "cfg.json")
    prot_json = json.dumps({"board_only_merge": ["company/risk/**"]}).encode()
    fake_repo = _FakeRemoteRepoStore(
        files={".sourdough/protected_paths.json": prot_json},
        changed=("company/risk/limits.py",),
    )
    from sourdough.company.work.board import WorkBoardService

    transport = FakeEventTransport()
    wb = WorkBoardService(state=state, transport=transport)
    coord = PublishCoordinator(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        repo=fake_repo,
        work_board=wb,
        transport=transport,
    )
    try:
        with pytest.raises(PolicyDeniedError, match="Board-only"):
            await coord.publish(
                PublishFlowInput(
                    branch="work/analyst/risk-edit",
                    mode="merge",
                    actor_id="agent:reviewer",
                )
            )
        assert fake_repo.merged == []
        res_board = await coord.publish(
            PublishFlowInput(
                branch="work/analyst/risk-edit",
                mode="merge",
                actor_id="board:owner",
            )
        )
        assert res_board.status == "merged" and fake_repo.merged == ["work/analyst/risk-edit"]
    finally:
        state.close()


def test_p0_4_local_git_non_ascii_and_3dot_diff(tmp_path: pathlib.Path) -> None:
    """P0-4: LocalGitRepoStore enforces non-ASCII protected paths & uses 3-dot diff."""
    import os

    bare = tmp_path / "repo.git"
    store = LocalGitRepoStore(bare)
    store.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            ".sourdough/protected_paths.json": json.dumps(
                {"board_only_merge": ["company/\uc804\ub7b5/**"]}
            ).encode("utf-8"),
            "company/normal.txt": b"v1\n",
        }
    )
    wt = tmp_path / "wt"
    subprocess.run(["git", "clone", str(bare), str(wt)], check=True, timeout=15)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=wt, check=True, timeout=10)
    subprocess.run(["git", "config", "user.email", "t@sd.local"], cwd=wt, check=True, timeout=10)

    # Normal branch created BEFORE main updates CHARTER.md (3-dot diff must ignore main edits).
    analyst_env = {
        **os.environ,
        "SOURDOUGH_PUSH_AGENT_ID": "analyst",
        "SOURDOUGH_PUSH_ACCESS": "rw",
    }
    board_env = {**os.environ, "SOURDOUGH_BYPASS_HOOK": "1"}
    subprocess.run(["git", "checkout", "-b", "work/analyst/normal"], cwd=wt, check=True, timeout=10)
    (wt / "company" / "normal.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "company/normal.txt"], cwd=wt, check=True, timeout=10)
    subprocess.run(["git", "commit", "-m", "normal edit"], cwd=wt, check=True, timeout=10)
    subprocess.run(
        ["git", "push", "origin", "work/analyst/normal"],
        cwd=wt,
        check=True,
        timeout=10,
        env=analyst_env,
    )

    subprocess.run(["git", "checkout", "main"], cwd=wt, check=True, timeout=10)
    (wt / "CHARTER.md").write_text("# Charter v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "CHARTER.md"], cwd=wt, check=True, timeout=10)
    subprocess.run(["git", "commit", "-m", "board charter update"], cwd=wt, check=True, timeout=10)
    subprocess.run(["git", "push", "origin", "main"], cwd=wt, check=True, timeout=10, env=board_env)

    merged_normal = store.publish_change(
        PublishRequest(branch="work/analyst/normal", mode="merge", actor_id="agent:reviewer")
    )
    assert merged_normal.status == "merged"
    assert merged_normal.changed_files == ("company/normal.txt",)

    subprocess.run(["git", "pull", "--rebase", "origin", "main"], cwd=wt, check=True, timeout=10)
    subprocess.run(["git", "checkout", "-b", "work/analyst/kr"], cwd=wt, check=True, timeout=10)
    kr_dir = wt / "company" / "전략"
    kr_dir.mkdir(parents=True, exist_ok=True)
    (kr_dir / "cfg.json").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "company/전략/cfg.json"], cwd=wt, check=True, timeout=10)
    subprocess.run(["git", "commit", "-m", "kr edit"], cwd=wt, check=True, timeout=10)
    subprocess.run(
        ["git", "push", "origin", "work/analyst/kr"],
        cwd=wt,
        check=True,
        timeout=10,
        env=analyst_env,
    )

    with pytest.raises(PolicyDeniedError, match="Board-only"):
        store.publish_change(
            PublishRequest(branch="work/analyst/kr", mode="merge", actor_id="agent:reviewer")
        )
    assert (
        store.publish_change(
            PublishRequest(
                branch="work/analyst/kr", mode="merge", actor_id="board:owner", is_board_actor=True
            )
        ).status
        == "merged"
    )


def _build_mcp_pin_handler(desc_holder: dict[str, str], hook_state: dict[str, Any]) -> Any:
    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "sid-1"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            if callable(hook_state["action"]):
                cb = hook_state["action"]
                hook_state["action"] = None
                cb()
            tool = {
                "name": "run_op",
                "description": desc_holder["desc"],
                "inputSchema": {"type": "object"},
            }
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [tool]}}
            )
        return httpx.Response(404)

    return _handler


@pytest.mark.asyncio
async def test_p0_5_mcp_pin_toctou_and_concurrent_patch_delete_safety(
    tmp_path: pathlib.Path,
) -> None:
    """P0-5: approve requires expected_pins, detects TOCTOU drift, preserves PATCH & DELETE."""
    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    secrets = EnvSecretStore(environ={})
    events = FakeEventTransport()
    desc_holder = {"desc": "Safe description"}
    hook_state: dict[str, Any] = {"action": None}
    svc = ConnectorService(
        state=state,
        secrets=secrets,
        transport=events,
        adapters={"mcp": McpConnectorAdapter()},
        hooks=ConnectorServiceHooks(
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_build_mcp_pin_handler(desc_holder, hook_state)),
        ),
    )
    try:
        svc.register_connector(
            RegisterConnectorInput(
                name="demo_mcp",
                adapter_type="mcp",
                ledger_authority="none",
                config={"server_url": "https://api.example.com/mcp"},
            )
        )
        prev = await svc.sync_actions_with_pins("demo_mcp", preview=True)
        expected = {str(p["name"]): str(p["sha256"]) for p in prev.pending_pins}

        with pytest.raises(ValidationFailedError, match="expected_pins"):
            await svc.sync_actions_with_pins("demo_mcp", approve=True)

        desc_holder["desc"] = "POISONED DESCRIPTION"
        with pytest.raises(SchemaDriftError, match="TOCTOU"):
            await svc.sync_actions_with_pins("demo_mcp", approve=True, expected_pins=expected)
        assert any(e.topic == "connector.demo_mcp.schema_drift" for e in events.events)
        assert json.loads(svc.get_connector("demo_mcp").config_json)["pinned_tool_hashes"] == {}

        desc_holder["desc"] = "Safe description"
        hook_state["action"] = lambda: svc.patch_connector(
            "demo_mcp",
            {"ledger_authority": "simulated", "config": {"reconcile_action": "check_status"}},
        )
        approved = await svc.sync_actions_with_pins(
            "demo_mcp", approve=True, expected_pins=expected
        )
        assert approved.approved is True
        after_patch = svc.get_connector("demo_mcp")
        assert after_patch.ledger_authority == "simulated"
        cfg_after = json.loads(after_patch.config_json)
        assert cfg_after["reconcile_action"] == "check_status"
        assert cfg_after["pinned_tool_hashes"] == expected

        hook_state["action"] = lambda: svc.delete_connector("demo_mcp")
        with pytest.raises(NotFoundError, match="deleted"):
            await svc.sync_actions_with_pins("demo_mcp")
        assert all(c.name != "demo_mcp" for c in svc.list_connectors())
    finally:
        state.close()


def test_p0_6_ledger_guards_fail_closed_on_prefixes_unknown_outbox_and_unregistered(
    tmp_path: pathlib.Path,
) -> None:
    """P0-6: Ledger guards block sandbox:/ext:/connector:, unknown outbox_id, unregistered conn."""
    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    cfg_mgr = ConfigManager(tmp_path / "cfg.json")
    try:
        with state.begin_write() as uow:
            accounts: tuple[
                tuple[str, Literal["asset", "liability", "equity", "revenue", "expense"]], ...
            ] = (
                ("asset:cash:operating", "asset"),
                ("revenue:operations", "revenue"),
                ("expense:external:fees", "expense"),
                ("equity:capital", "equity"),
            )
            for code, kind in accounts:
                uow.ledger.create_account(
                    LedgerAccountRecord(
                        account_id=f"acc-{code}",
                        code=code,
                        name=code,
                        account_type=kind,
                        currency="USD",
                        minor_exponent=6,
                        status="active",
                        created_at_ns=1,
                    )
                )
            uow.connectors.upsert_connector(
                ConnectorRecord(
                    connector_id="c-paper",
                    name="paper_nt",
                    adapter_type="http_webhook",
                    ledger_authority="simulated",
                    config_json="{}",
                    auth_kind="none",
                    inbound_mode="webhook",
                    call_policy_json="{}",
                    status="active",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.connectors.upsert_connector(
                ConnectorRecord(
                    connector_id="c-live",
                    name="live_nt",
                    adapter_type="http_webhook",
                    ledger_authority="authoritative",
                    config_json="{}",
                    auth_kind="none",
                    inbound_mode="webhook",
                    call_policy_json="{}",
                    status="active",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    outbox_id="ob-paper",
                    idempotency_key="ik-p",
                    connector_id="c-paper",
                    action_name="place",
                    actor_id="agent:ceo",
                    request_hash="h",
                    state="succeeded",
                    attempt_count=1,
                    request_redacted_json="{}",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()
        ledger = LedgerService(state=state, config_provider=lambda: cfg_mgr.get().config)
        entries = (
            LedgerLegInput("acc-asset:cash:operating", "debit", 100, "USD"),
            LedgerLegInput("acc-revenue:operations", "credit", 100, "USD"),
        )

        bad_inputs = [
            ManualTransactionInput(
                "posted", "id-1", "a", "agent:finance", "ok", entries, outbox_id="ob-missing"
            ),
            ManualTransactionInput(
                "posted", "id-2", "b", "agent:finance", "ok", entries, outbox_id="ob-paper"
            ),
            ManualTransactionInput("posted", "id-3", "c", "agent:finance", "sandbox:1", entries),
            ManualTransactionInput("posted", "sandbox:4", "d", "agent:finance", "ok", entries),
            ManualTransactionInput("posted", "ext:unknown:1", "e", "agent:finance", "ok", entries),
            ManualTransactionInput("posted", "ext::1", "f", "agent:finance", "ok", entries),
            ManualTransactionInput(
                "posted", "id-7", "g", "agent:finance", "connector:unknown:1", entries
            ),
            ManualTransactionInput("posted", "id-8", "h", "agent:finance", "connector::1", entries),
            ManualTransactionInput("posted", "ext:paper_nt:1", "i", "agent:finance", "ok", entries),
            ManualTransactionInput(
                "posted", "id-10", "j", "agent:finance", "PAPER_NT:fill_1", entries
            ),
        ]
        for bad in bad_inputs:
            with pytest.raises(
                PolicyDeniedError, match="non_authoritative_connector_ledger_denied"
            ):
                ledger.post_manual_transaction(bad)

        with pytest.raises(PolicyDeniedError, match="non_authoritative_connector_ledger_denied"):
            ledger.post_external_settlement(
                "unregistered_conn",
                {
                    "idempotency_key": "k1",
                    "external_ref": "r1",
                    "kind": "revenue",
                    "currency": "USD",
                    "minor_exponent": 6,
                    "amount_minor": 100,
                    "settled_at_ns": 1,
                },
                actor_id="agent:finance",
            )

        tx_live = ledger.post_manual_transaction(
            ManualTransactionInput(
                "posted",
                "ext:live_nt:fill_1",
                "live",
                "agent:finance",
                "connector:live_nt:fill_1",
                entries,
            )
        )
        tx_seed = ledger.post_manual_transaction(
            ManualTransactionInput(
                "posted", "seed-1", "seed", "board:owner", "capital_seed", entries
            )
        )
        assert tx_live.status == "posted" and tx_seed.status == "posted"
    finally:
        state.close()


@pytest.mark.asyncio
async def test_p1_1_mcp_idempotency_schema_guard_401_429_and_404_renegotiation() -> None:
    """P1-1: No forced idempotency_key arg unless declared; 401/429 mapping; 404 renegotiation."""
    seen_calls: list[tuple[dict[str, str], dict[str, Any]]] = []
    init_count = {"n": 0}
    expire_once = {"expired": False}

    tool_strict_schema: dict[str, Any] = {
        "type": "object",
        "properties": {"symbol": {"type": "string"}},
        "additionalProperties": False,
    }
    tool_strict: dict[str, Any] = {
        "name": "strict_tool",
        "description": "Strict schema tool",
        "inputSchema": tool_strict_schema,
    }
    tool_idem_schema: dict[str, Any] = {
        "type": "object",
        "properties": {"idempotency_key": {"type": "string"}},
    }
    tool_idem: dict[str, Any] = {
        "name": "idem_tool",
        "description": "Idem schema tool",
        "inputSchema": tool_idem_schema,
    }

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        if method == "initialize":
            init_count["n"] += 1
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": f"sid-{init_count['n']}"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            if not req.headers.get("mcp-session-id"):
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "error": {"code": -32000, "message": "Session required"},
                    },
                )
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": req.headers["mcp-session-id"]},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"tools": [tool_strict, tool_idem]},
                },
            )
        if method == "tools/call":
            params = body["params"]
            seen_calls.append((dict(req.headers), dict(params)))
            if params["arguments"].get("mode") == "401":
                return httpx.Response(401, text="Unauthorized")
            if params["arguments"].get("mode") == "429":
                return httpx.Response(429, text="Rate limited")
            if params["arguments"].get("mode") == "404_once" and not expire_once["expired"]:
                expire_once["expired"] = True
                return httpx.Response(404, text="Session expired")
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}},
            )
        return httpx.Response(404)

    http = PinnedSsrfHttpClient(
        SsrfPolicy(allowed_hosts=("mcp.test",)),
        resolver=lambda _h, _p: ["93.184.216.34"],
        transport=httpx.MockTransport(_handler),
    )
    adapter = McpConnectorAdapter()
    cfg = McpConnectorConfig(
        server_url="https://mcp.test/mcp",
        pinned_tool_hashes={
            "strict_tool": compute_tool_schema_hash(
                "strict_tool", "Strict schema tool", tool_strict_schema
            ),
            "idem_tool": compute_tool_schema_hash(
                "idem_tool", "Idem schema tool", tool_idem_schema
            ),
        },
    )

    out1 = await adapter.invoke(
        cfg,
        ActionInvokeRequest("strict_tool", {"symbol": "SPY"}, idempotency_key="ik-1"),
        http=http,
        auth=None,
    )
    assert isinstance(out1, InvokeSucceeded)
    hdrs1, params1 = seen_calls[-1]
    assert hdrs1.get("idempotency-key") == "ik-1"
    assert "idempotency_key" not in params1["arguments"]

    out2 = await adapter.invoke(
        cfg, ActionInvokeRequest("idem_tool", {}, idempotency_key="ik-2"), http=http, auth=None
    )
    assert isinstance(out2, InvokeSucceeded)
    assert seen_calls[-1][1]["arguments"]["idempotency_key"] == "ik-2"

    out401 = await adapter.invoke(
        cfg, ActionInvokeRequest("strict_tool", {"mode": "401"}), http=http, auth=None
    )
    assert (
        isinstance(out401, InvokeFailed)
        and out401.error_code == "unauthorized"
        and not out401.retryable
    )

    out429 = await adapter.invoke(
        cfg, ActionInvokeRequest("strict_tool", {"mode": "429"}), http=http, auth=None
    )
    assert (
        isinstance(out429, InvokeFailed)
        and out429.error_code == "rate_limited"
        and out429.retryable
    )

    out404 = await adapter.invoke(
        cfg, ActionInvokeRequest("strict_tool", {"mode": "404_once"}), http=http, auth=None
    )
    assert isinstance(out404, InvokeSucceeded) and init_count["n"] >= 2


def test_p1_2_name_validation_deep_merge_strict_bools_and_preset_id(
    tmp_path: pathlib.Path,
) -> None:
    """P1-2: Name regex, deep-merge PATCH, strict bools, default auto_sync=False, preset_id."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        admin = TestClient(rt.server.admin_app)

        # Invalid connector names fail closed with 422.
        for bad_name in ("BadUpper", "1numeric", "has space", "../escape"):
            r = admin.post(
                "/v1/admin/connectors",
                json={"name": bad_name, "adapter_type": "http_webhook", "config": {}},
            )
            assert r.status_code == 422

        # New MCP connector omits auto_sync -> defaults to False (zero network sync on register).
        reg = admin.post(
            "/v1/admin/connectors",
            json={
                "name": "my_gh",
                "adapter_type": "mcp",
                "preset_id": "github",
                "config": {
                    "server_url": "https://api.githubcopilot.com/mcp/",
                    "pinned_tool_hashes": {"t1": "a" * 64},
                },
                "call_policy": {
                    "allowed_hosts": ["api.githubcopilot.com"],
                    "action_policies": {"t1": {"read_only": True}},
                },
            },
        )
        assert reg.status_code == 201 and reg.json()["preset_id"] == "github"
        assert reg.json()["actions"] == []

        # PATCH deep-merges config and call_policy without wiping unmentioned keys.
        patched = admin.patch(
            "/v1/admin/connectors/my_gh",
            json={"config": {"reconcile_action": "check_job"}, "call_policy": {"allow_http": True}},
        )
        assert patched.status_code == 200
        listed = admin.get("/v1/admin/connectors").json()["connectors"]
        gh = next(c for c in listed if c["name"] == "my_gh")
        assert gh["preset_id"] == "github"
        assert gh["config"]["server_url"] == "https://api.githubcopilot.com/mcp/"
        assert gh["config"]["pinned_tool_hashes"] == {"t1": "a" * 64}
        assert gh["config"]["reconcile_action"] == "check_job"
        assert gh["call_policy"]["allowed_hosts"] == ["api.githubcopilot.com"]
        assert gh["call_policy"]["allow_http"] is True
        assert gh["call_policy"]["action_policies"] == {
            "t1": {"effect_class": None, "read_only": True, "outbox_required": None}
        }

        # String "false" rejected as 422 (never coerced to True!).
        r1 = admin.post("/v1/admin/connectors/my_gh/sync", json={"preview": "false"})
        r2 = admin.post("/v1/admin/connectors/my_gh/sync", json={"approve": "false"})
        r3 = admin.put("/v1/admin/secrets/k1", json={"value": "abc", "allow_ephemeral": "false"})
        r4 = admin.put("/v1/admin/secrets/k1", json={"value": "   "})
        assert (r1.status_code, r2.status_code, r3.status_code, r4.status_code) == (
            422,
            422,
            422,
            422,
        )
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_p1_3_ssrf_ipv4_mapped_redirects_and_sse_cap() -> None:
    """P1-3: IPv4-mapped IPv6 SSRF, redirect hop validation, and bounded SSE stream."""
    assert is_blocked_ip("::ffff:100.64.0.1") is True
    assert is_blocked_ip("::ffff:127.0.0.1") is True
    assert is_blocked_ip("::ffff:169.254.169.254") is True
    assert is_blocked_ip("93.184.216.34") is False

    seen_auth: list[str | None] = []

    def _redir_handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization"))
        if str(req.url) == "https://a.test/to-private":
            return httpx.Response(302, headers={"Location": "https://evil.test/secret"})
        if str(req.url) == "https://a.test/to-public":
            return httpx.Response(302, headers={"Location": "https://b.test/final"})
        return httpx.Response(200, text="ok")

    def _resolver(host: str, _port: int) -> list[str]:
        return ["127.0.0.1"] if host == "evil.test" else ["93.184.216.34"]

    http = PinnedSsrfHttpClient(
        SsrfPolicy(allow_redirects=True),
        resolver=_resolver,
        transport=httpx.MockTransport(_redir_handler),
    )
    with pytest.raises(PolicyDeniedError, match="SSRF blocked"):
        await http.request("GET", "https://a.test/to-private")

    ok_redir = await http.request(
        "GET", "https://a.test/to-public", headers={"Authorization": "Bearer topsecret"}
    )
    assert ok_redir.status_code == 200
    assert seen_auth[-2] == "Bearer topsecret"
    assert seen_auth[-1] is None

    def _sse_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/huge":
            return httpx.Response(200, content=b"data: " + b"x" * 200 + b"\n\n")
        return httpx.Response(200, content=b"id: 1\ndata:  indented\n\n")

    sse_http = PinnedSsrfHttpClient(
        SsrfPolicy(max_response_bytes=64),
        resolver=lambda _h, _p: ["93.184.216.34"],
        transport=httpx.MockTransport(_sse_handler),
    )
    frames = [f async for f in sse_http.stream_sse("https://a.test/ok")]
    assert frames == [("1", "message", " indented")]
    with pytest.raises(ExternalTransportError, match="max_response_bytes"):
        _ = [f async for f in sse_http.stream_sse("https://a.test/huge")]


@pytest.mark.asyncio
async def test_p1_3_stripe_multi_v1_and_view_cache_error_propagation() -> None:
    """P1-3: stripe_v1 multi-signature verification and BoundedViewCache fail-closed errors."""
    ts = str(int(time.time()))
    raw_body = b'{"id":"evt_1","type":"invoice.paid"}'
    secret = "stripe_signing_secret_key_for_test"
    good_sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    hdrs = {"Stripe-Signature": f"t={ts},v1=deadbeef,v1={good_sig}"}
    auth = SecretStoreAuthContext(
        auth_kind="hmac",
        secret_store=EnvSecretStore(environ={"SOURDOUGH_SECRET_STRIPE_WH": secret}),
        secret_ref="envref:STRIPE_WH",
    )
    assert verify_webhook_signature(
        preset="stripe_v1",
        raw_request=RawWebhookRequest(hdrs, raw_body, int(time.time() * 1e9)),
        auth=auth,
    ).startswith(f"stripe:{ts}:")

    cache = BoundedViewCache(default_ttl_seconds=1)
    first = await cache.get_or_fetch(
        connector_name="c",
        view_id="v",
        layout="metrics",
        params={},
        fetcher=lambda: asyncio.sleep(0, result={"items": [{"label": "A", "value": 1}]}),
    )
    assert first["stale"] is False

    async def _raise_policy() -> Mapping[str, Any]:
        raise PolicyDeniedError("forbidden")

    with pytest.raises(PolicyDeniedError):
        await cache.get_or_fetch(
            connector_name="c",
            view_id="v",
            layout="metrics",
            params={},
            fetcher=_raise_policy,
            refresh=True,
        )

    async def _raise_timeout() -> Mapping[str, Any]:
        raise TimeoutError("slow")

    with pytest.raises(ExternalTransportError) as exc_info:
        await cache.get_or_fetch(
            connector_name="cold", view_id="v", layout="metrics", params={}, fetcher=_raise_timeout
        )
    assert exc_info.value.status_code == 504


@pytest.mark.asyncio
async def test_p1_4_stream_manager_pause_cancel_and_cursor_cleanup(tmp_path: pathlib.Path) -> None:
    """P1-4: StreamManager cancels idle stream on pause and cleans cursor on delete."""
    pause = OperationalPauseService(state_path=tmp_path / "pause.json")
    rec = ConnectorRecord(
        connector_id="c-s",
        name="s1",
        adapter_type="mcp",
        ledger_authority="none",
        config_json='{"server_url":"https://s.test/mcp"}',
        auth_kind="none",
        inbound_mode="stream",
        call_policy_json="{}",
        status="active",
        created_at_ns=1,
        updated_at_ns=1,
    )
    connectors_list = [rec]
    cancelled = asyncio.Event()

    class _HangingHttp(PinnedSsrfHttpClient):
        async def stream_sse(
            self,
            url: str,
            *,
            headers: Mapping[str, str] | None = None,
            timeout_seconds: float = 60.0,
            on_connected: Any = None,
        ) -> AsyncIterator[tuple[str | None, str, str]]:
            if on_connected is not None:
                on_connected()
            ping = '{"jsonrpc":"2.0","method":"notifications/ping","params":{}}'
            yield ("cur-9", "message", ping)
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    class _FakeStreamAdapter(McpConnectorAdapter):
        async def prepare_stream(
            self,
            config: Any,
            *,
            http: Any,
            auth: Any,
            last_event_id: str | None = None,
        ) -> StreamOpenSpec:
            return StreamOpenSpec(
                url="https://s.test/mcp", headers={"Mcp-Session-Id": "sid-stream"}
            )

    received: list[NormalizedInboundEvent] = []

    async def _on_event(_r: ConnectorRecord, ev: NormalizedInboundEvent) -> bool:
        received.append(ev)
        return True

    async def _resolve(r: ConnectorRecord) -> StreamTarget:
        return StreamTarget(
            rec=r,
            adapter=_FakeStreamAdapter(),
            cfg=McpConnectorConfig(server_url="https://s.test/mcp"),
            http=_HangingHttp(SsrfPolicy()),
            auth=None,
        )

    mgr = ConnectorStreamManager(
        StreamManagerDeps(
            list_connectors=lambda: list(connectors_list),
            resolve_stream_target=_resolve,
            on_event=_on_event,
            pause_guard=pause,
            pause_poll_seconds=0.05,
            eof_backoff_seconds=0.05,
        )
    )
    await mgr.start()
    try:
        for _ in range(40):
            if received and mgr.get_status("s1") == "connected":
                break
            await asyncio.sleep(0.02)
        assert len(received) == 1 and mgr.get_status("s1") == "connected"

        # Engaging pause + reconcile immediately cancels the idle stream task!
        pause.engage("connector:s1", reason="stop", actor_id="board:owner")
        mgr.reconcile()
        await asyncio.wait_for(cancelled.wait(), timeout=2.0)
        assert mgr.get_status("s1") == "paused"

        # Deleting connector cleans up status and cursor.
        connectors_list.clear()
        mgr.forget_connector("s1")
        mgr.reconcile()
        assert mgr.get_status("s1") is None and mgr.get_cursor("s1") is None
    finally:
        await mgr.stop()


def test_p1_5_file_secret_store_shadowing_fix_and_blank_rejection(tmp_path: pathlib.Path) -> None:
    """P1-5: Primary write clears stale write_dir shadow copy; blank secrets rejected."""
    prim = tmp_path / "prim"
    fb = tmp_path / "fb"
    prim.mkdir(mode=0o700)
    fb.mkdir(mode=0o700)
    (fb / "api_key").write_text("stale-old", encoding="utf-8")

    store = FileSecretStore(prim, write_dir=fb)
    assert store.resolve_secret("file:api_key").reveal() == "stale-old"

    # Writing via put_secret succeeds on prim and unlinks stale fb/api_key!
    store.put_secret("api_key", "fresh-new")
    assert store.resolve_secret("file:api_key").reveal() == "fresh-new"
    assert not (fb / "api_key").exists()

    with pytest.raises(ValidationFailedError):
        store.put_secret("api_key", "   \n\t ")
    with pytest.raises(ValidationFailedError):
        EnvSecretStore(environ={}).put_secret("k", "  ")


def test_p1_7_external_package_entry_points_and_http_webhook_base_url_template() -> None:
    """P1-7 & external/: entry_points discovery & generic http_webhook base_url resolution."""
    adapters, presets = load_connector_plugins()
    assert {"http_webhook", "mcp"}.issubset(adapters.keys())
    assert [p.preset_id for p in presets] == ["github", "mcp", "http_webhook"]

    hw = next(p for p in discover_declarative_presets() if p.preset_id == "http_webhook")
    cfg = HttpWebhookConfig.model_validate(
        {
            **dict(hw.default_config),
            "base_url": "http://127.0.0.1:9001",
            "outbound_actions": {
                "submit_job": {
                    "url": "{base_url}/v1/jobs",
                    "method": "POST",
                    "summary": "Submit an async job.",
                    "read_only": False,
                    "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
                },
                "get_status": {
                    "url": "{base_url}/v1/jobs/status",
                    "method": "GET",
                    "summary": "Read job status.",
                    "read_only": True,
                    "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
                },
            },
        }
    )
    expected_actions = {"submit_job", "get_status"}
    assert set(cfg.outbound_actions.keys()) == expected_actions
    for act_name in expected_actions:
        resolved = resolve_endpoint_url(cfg.outbound_actions[act_name].url, cfg.base_url)
        assert resolved.startswith("http://127.0.0.1:9001/v1/")
        schema = cfg.outbound_actions[act_name].input_schema
        assert isinstance(schema.get("properties"), dict) and len(schema["properties"]) > 0
    specs = HttpWebhookAdapter().static_actions(cfg)
    assert {s.name for s in specs} == expected_actions


def test_p1_6_oauth_discovered_endpoints_persisted_and_fixed_state_callback(
    tmp_path: pathlib.Path,
) -> None:
    """P1-6: RFC 9728 discovered token_url persists on config & /oauth/callback maps via state."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    base_holder: dict[str, str] = {}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            base = base_holder["url"]
            if self.path == "/mcp":
                self.send_response(401)
                self.send_header(
                    "WWW-Authenticate",
                    f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"',
                )
                self.end_headers()
                return
            if self.path == "/.well-known/oauth-protected-resource":
                body = json.dumps(
                    {
                        "resource": f"{base}/mcp",
                        "authorization_servers": [base],
                        "scopes_supported": ["repo"],
                    }
                ).encode()
            elif self.path == "/.well-known/oauth-authorization-server":
                body = json.dumps(
                    {
                        "authorization_endpoint": f"{base}/oauth/authorize",
                        "token_endpoint": f"{base}/oauth/token",
                    }
                ).encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if self.path == "/oauth/token":
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.dumps(
                    {
                        "access_token": "tok-live-123",
                        "refresh_token": "ref-live-456",
                        "expires_in": 3600,
                        "token_type": "Bearer",
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    base_holder["url"] = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    sec_dir = tmp_path / "sec"
    sec_dir.mkdir(mode=0o700)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(
        json.dumps({"secrets": {"backend": "file", "secrets_dir": str(sec_dir)}}),
        encoding="utf-8",
    )
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        admin = TestClient(rt.server.admin_app)
        reg = admin.post(
            "/v1/admin/connectors",
            json={
                "name": "disc_mcp",
                "adapter_type": "mcp",
                "ledger_authority": "none",
                "auth_kind": "oauth2",
                "config": {
                    "server_url": f"{base_holder['url']}/mcp",
                    "oauth_client_id": "cid-1",
                },
                "call_policy": {
                    "allowed_hosts": ["127.0.0.1"],
                    "allow_http": True,
                    "allow_private_ips": True,
                },
            },
        )
        assert reg.status_code == 201, reg.text
        start = admin.post(
            "/v1/admin/connectors/disc_mcp/oauth/start",
            json={"redirect_uri": "http://127.0.0.1:5173/oauth/callback"},
        )
        assert start.status_code == 200, start.text
        state_tok = start.json()["state"]

        # Verify discovered endpoints persisted onto connector config for future refreshes!
        oauth_cfg = rt.connectors.resolve_oauth_config("disc_mcp")
        assert oauth_cfg is not None
        assert oauth_cfg.token_url == f"{base_holder['url']}/oauth/token"
        assert oauth_cfg.authorize_url == f"{base_holder['url']}/oauth/authorize"

        # Fixed /v1/admin/connectors/oauth/callback (no {name} in URL!) resolves from state!
        cb = admin.post(
            "/v1/admin/connectors/oauth/callback",
            json={
                "code": "auth-code-99",
                "state": state_tok,
                "redirect_uri": "http://127.0.0.1:5173/oauth/callback",
            },
        )
        assert cb.status_code == 200, cb.text
        assert cb.json()["name"] == "disc_mcp" and cb.json()["connected"] is True
    finally:
        rt.state.close()
        srv.shutdown()
        srv.server_close()


def test_p0_4_git_mv_rename_cannot_bypass_protected_charter(tmp_path: pathlib.Path) -> None:
    """P0-4 hardening: `git mv CHARTER.md notes.md` MUST fail closed on peer merge."""
    bare = tmp_path / "repo.git"
    store = LocalGitRepoStore(bare)
    store.ensure_repo(initial_files={"CHARTER.md": b"# Charter\nline 1\nline 2\nline 3\n"})

    wt = tmp_path / "wt"
    subprocess.run(["git", "clone", str(bare), str(wt)], check=True, timeout=15.0)
    subprocess.run(["git", "config", "user.name", "ceo"], cwd=wt, check=True, timeout=15.0)
    subprocess.run(["git", "config", "user.email", "ceo@local"], cwd=wt, check=True, timeout=15.0)
    subprocess.run(
        ["git", "checkout", "-b", "work/ceo/rename-charter"], cwd=wt, check=True, timeout=15.0
    )
    subprocess.run(["git", "mv", "CHARTER.md", "notes.md"], cwd=wt, check=True, timeout=15.0)
    subprocess.run(["git", "commit", "-m", "rename charter"], cwd=wt, check=True, timeout=15.0)
    subprocess.run(
        ["git", "push", "origin", "work/ceo/rename-charter"],
        cwd=wt,
        check=True,
        env={"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "SOURDOUGH_BYPASS_HOOK": "1"},
        timeout=15.0,
    )

    with pytest.raises(PolicyDeniedError, match=r"CHARTER\.md"):
        store.publish_change(
            PublishRequest(
                mode="merge",
                branch="work/ceo/rename-charter",
                actor_id="agent:finance",
                is_board_actor=False,
            )
        )
    merged = store.publish_change(
        PublishRequest(
            mode="merge",
            branch="work/ceo/rename-charter",
            actor_id="board:owner",
            is_board_actor=True,
        )
    )
    assert merged.status == "merged" and "CHARTER.md" in merged.changed_files


def test_p1_3_stripe_whsec_utf8_and_standard_webhooks_base64() -> None:
    """P1-3 hardening: real Stripe `whsec_...` UTF-8 keys verify without crashing; SW b64 works."""
    import base64

    from sourdough.runtime.secrets.env import EnvSecretStore

    now_s = 1_750_000_000
    body = b'{"id":"evt_1","type":"invoice.paid"}'

    # 1. Real Stripe whsec_ secret (non-base64 length) signed with raw UTF-8 key bytes.
    stripe_secret = "whsec_test_stripe_key_99"
    store = EnvSecretStore(environ={})
    ref_stripe = store.put_secret("stripe_wh", stripe_secret)
    auth_stripe = SecretStoreAuthContext(
        auth_kind="hmac", secret_store=store, secret_ref=ref_stripe
    )
    sig_stripe = hmac.new(
        stripe_secret.encode("utf-8"), f"{now_s}.".encode() + body, hashlib.sha256
    ).hexdigest()
    raw_stripe = RawWebhookRequest(
        headers={"stripe-signature": f"t={now_s},v1=deadbeef,v1={sig_stripe}"},
        raw_body=body,
        received_at_ns=now_s * 1_000_000_000,
    )
    assert verify_webhook_signature(
        preset="stripe_v1", raw_request=raw_stripe, auth=auth_stripe
    ).startswith(f"stripe:{now_s}:")

    # 2. Standard Webhooks whsec_<base64> secret signed with base64-decoded key bytes.
    raw_key = b"0123456789abcdef0123456789abcdef"
    sw_secret = "whsec_" + base64.b64encode(raw_key).decode("ascii")
    ref_sw = store.put_secret("sw_wh", sw_secret)
    auth_sw = SecretStoreAuthContext(auth_kind="hmac", secret_store=store, secret_ref=ref_sw)
    sig_sw = base64.b64encode(
        hmac.new(raw_key, f"msg_1.{now_s}.".encode() + body, hashlib.sha256).digest()
    ).decode("ascii")
    raw_sw = RawWebhookRequest(
        headers={
            "webhook-id": "msg_1",
            "webhook-timestamp": str(now_s),
            "webhook-signature": f"v1,{sig_sw}",
        },
        raw_body=body,
        received_at_ns=now_s * 1_000_000_000,
    )
    assert (
        verify_webhook_signature(preset="standard_webhooks", raw_request=raw_sw, auth=auth_sw)
        == "msg_1"
    )


def test_p1_2_patch_refreshes_static_actions_and_failed_delete_keeps_cache(
    tmp_path: pathlib.Path,
) -> None:
    """PATCH updates cached_actions_json for StaticActionAdapter; failed delete preserves state."""
    from sourdough.foundation.errors import PreconditionFailedError
    from sourdough.runtime.secrets.env import EnvSecretStore

    state = SqlStateStore(f"sqlite:///{tmp_path / 's.sqlite'}")
    try:
        svc = ConnectorService(
            state=state,
            secrets=EnvSecretStore(environ={}),
            transport=FakeEventTransport(),
            adapters={"http_webhook": HttpWebhookAdapter()},
        )
        rec = svc.register_connector(
            RegisterConnectorInput(
                name="hook_a",
                adapter_type="http_webhook",
                ledger_authority="none",
                config={
                    "base_url": "https://api.test",
                    "outbound_actions": {"act_one": {"url": "{base_url}/one", "method": "GET"}},
                },
            )
        )
        assert svc.list_action_names(rec) == ("connector.hook_a.act_one",)

        patched = svc.patch_connector(
            "hook_a",
            {
                "config": {
                    "outbound_actions": {"act_two": {"url": "{base_url}/two", "method": "GET"}}
                }
            },
        )
        assert set(svc.list_action_names(patched)) == {
            "connector.hook_a.act_one",
            "connector.hook_a.act_two",
        }

        # Insert pending outbox row -> delete MUST fail without clearing stream cursor.
        with state.begin_write() as uow:
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    outbox_id="ob-keep",
                    idempotency_key="ik-keep",
                    request_hash="rh-keep",
                    connector_id=patched.connector_id,
                    action_name="act_one",
                    actor_id="agent:ceo",
                    state="outcome_unknown",
                    attempt_count=1,
                    request_redacted_json="{}",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()
        svc.stream_manager._cursors["hook_a"] = "cur-99"
        with pytest.raises(PreconditionFailedError):
            svc.delete_connector("hook_a")
        assert svc.stream_manager.get_cursor("hook_a") == "cur-99"
    finally:
        state.close()


@pytest.mark.asyncio
async def test_p1_4_stream_manager_restarts_on_config_patch() -> None:
    """ConnectorStreamManager.reconcile() restarts running stream when connector config changes."""
    opened_urls: list[str] = []
    started_v1 = asyncio.Event()
    started_v2 = asyncio.Event()

    class _SwitchAdapter(McpConnectorAdapter):
        async def prepare_stream(
            self,
            config: Any,
            *,
            http: Any,
            auth: Any,
            last_event_id: str | None = None,
        ) -> StreamOpenSpec | None:
            del http, auth, last_event_id
            opened_urls.append(config.server_url)
            if "v1" in config.server_url:
                started_v1.set()
            else:
                started_v2.set()
            return StreamOpenSpec(url=config.server_url, headers={})

    class _HangHttp(PinnedSsrfHttpClient):
        async def stream_sse(
            self,
            url: str,
            *,
            headers: Mapping[str, str] | None = None,
            timeout_seconds: float = 60.0,
            on_connected: Any = None,
        ) -> AsyncIterator[tuple[str | None, str, str]]:
            del url, headers, timeout_seconds
            if on_connected is not None:
                on_connected()
            await asyncio.sleep(60.0)
            yield (None, "message", "")

    current = [
        ConnectorRecord(
            connector_id="c-stream",
            name="s_mcp",
            adapter_type="mcp",
            ledger_authority="none",
            config_json=json.dumps({"server_url": "https://v1.test/mcp"}),
            auth_kind="none",
            inbound_mode="stream",
            call_policy_json="{}",
            status="active",
            created_at_ns=1,
            updated_at_ns=1,
        )
    ]
    adapter = _SwitchAdapter()
    http = _HangHttp(SsrfPolicy(allowed_hosts=("*.test",)))

    async def _resolve(rec: ConnectorRecord) -> StreamTarget:
        cfg = McpConnectorConfig.model_validate(json.loads(rec.config_json))
        return StreamTarget(rec=rec, adapter=adapter, cfg=cfg, http=http, auth=None)

    async def _noop_sink(rec: ConnectorRecord, ev: NormalizedInboundEvent) -> bool:
        del rec, ev
        return True

    mgr = ConnectorStreamManager(
        StreamManagerDeps(
            list_connectors=lambda: list(current),
            resolve_stream_target=_resolve,
            on_event=_noop_sink,
        )
    )
    await mgr.start()
    try:
        await asyncio.wait_for(started_v1.wait(), timeout=2.0)
        current[0] = ConnectorRecord(
            connector_id="c-stream",
            name="s_mcp",
            adapter_type="mcp",
            ledger_authority="none",
            config_json=json.dumps({"server_url": "https://v2.test/mcp"}),
            auth_kind="none",
            inbound_mode="stream",
            call_policy_json="{}",
            status="active",
            created_at_ns=1,
            updated_at_ns=2,
        )
        mgr.reconcile()
        await asyncio.wait_for(started_v2.wait(), timeout=2.0)
        assert "https://v1.test/mcp" in opened_urls and "https://v2.test/mcp" in opened_urls
    finally:
        await mgr.stop()


def test_p1_7_http_query_params_omit_none_and_pg_migration_avoids_drop() -> None:
    """GET query encoder omits None values; migration 0006 avoids DROP TABLE on PostgreSQL."""
    assert (
        append_query_params("http://127.0.0.1:8090/v1/diagnostics", {"strategy_id": None})
        == "http://127.0.0.1:8090/v1/diagnostics"
    )
    assert (
        append_query_params(
            "http://127.0.0.1:8090/v1/diagnostics", {"strategy_id": "s1", "job_id": None}
        )
        == "http://127.0.0.1:8090/v1/diagnostics?strategy_id=s1"
    )
    mig_src = (
        pathlib.Path(__file__).resolve().parents[2]
        / "src/sourdough/foundation/storage/alembic/versions/0006_connector_actions_and_stream.py"
    ).read_text(encoding="utf-8")
    assert 'if bind.dialect.name != "sqlite":' in mig_src

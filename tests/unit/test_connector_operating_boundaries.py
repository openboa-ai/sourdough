"""Dedicated contract & boundary tests for connector operating boundaries (Alembic 0012)."""

from __future__ import annotations

import json
import pathlib
import time
from typing import Literal

import httpx
import pytest
import sqlalchemy as sa
from alembic import command as alembic_cmd
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, inspect, text
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company.connectors.catalog import resolve_effective_effect_class
from sourdough.company.connectors.http_client import ActionPolicyOverride, ConnectorCallPolicyConfig
from sourdough.company.connectors.ingress import (
    WebhookIngressDeps,
    publish_normalized_inbound_event,
)
from sourdough.company.connectors.plugin_loader import discover_connector_plugins
from sourdough.company.governance import ApprovalRequestInput, BindPolicyInput
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.connector import ConnectorActionSpec, NormalizedInboundEvent
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.state_models import ConnectorRecord, PolicyStatementRecord
from sourdough.foundation.contracts.types import UuidIdGenerator
from sourdough.foundation.errors import PolicyDeniedError, ValidationFailedError
from sourdough.foundation.managed_controls import validate_hard_control_non_weakening
from sourdough.server import build_control_plane


def _alembic_cfg(db_path: pathlib.Path) -> AlembicConfig:
    mig_dir = (
        pathlib.Path(__file__).resolve().parents[2]
        / "src"
        / "sourdough"
        / "foundation"
        / "storage"
        / "alembic"
    )
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(mig_dir))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def test_github_preset_registers_without_fake_sandbox_or_l5(tmp_path: pathlib.Path) -> None:
    """Oracle 1: github preset binds real endpoints with ledger_authority='none'."""
    loaded = discover_connector_plugins()
    gh = next(p for p in loaded.presets if p.preset_id == "github")
    assert gh.default_ledger_authority == "none"
    assert gh.default_target_binding["account_label"] == "github-org"
    assert gh.default_target_binding["allowed_auth_hosts"] == ["github.com"]

    rt = build_control_plane(
        tmp_path / "data", sandbox_override=FakeSandboxRuntime(tmp_path / "sbx")
    )
    try:
        admin = TestClient(rt.server.admin_app)
        resp = admin.post(
            "/v1/admin/connectors",
            json={
                "name": "github_prod",
                "preset_id": "github",
                "adapter_type": gh.adapter_type,
                "ledger_authority": gh.default_ledger_authority,
                "target_binding": {
                    "account_label": "openboa-ai",
                    "installation_id": "inst_42",
                    "resource_scopes": ["openboa-ai/sourdough"],
                    "allowed_auth_hosts": ["github.com"],
                },
                "auth_kind": "bearer",
                "inbound_mode": "webhook",
                "call_policy": dict(gh.default_call_policy),
                "config": dict(gh.default_config),
            },
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["ledger_authority"] == "none"
        assert body["target_binding"]["account_label"] == "openboa-ai"
        assert body["target_binding"]["resource_scopes"] == ["openboa-ai/sourdough"]
        assert "environment" not in body

        # Malformed target_binding fails closed with 422.
        bad = admin.post(
            "/v1/admin/connectors",
            json={
                "name": "github_bad",
                "adapter_type": "http_webhook",
                "target_binding": {"account_label": "ok", "unexpected_field": 1},
                "config": {},
            },
        )
        assert bad.status_code == 422
    finally:
        rt.state.close()


def test_effect_class_resolution_rejects_contradictory_overrides() -> None:
    """Oracle 2 (pure): explicit effect_class, fail-closed mutations, contradictory 422 reject."""
    with pytest.raises(ValueError, match="outbox_required"):
        ActionPolicyOverride(effect_class="read", outbox_required=True)
    with pytest.raises(ValueError, match="read_only=false"):
        ActionPolicyOverride(effect_class="read", read_only=False)

    ro_spec = ConnectorActionSpec("list_items", "List", {}, read_only_hint=True)
    mut_spec = ConnectorActionSpec("merge_pr", "Merge", {}, read_only_hint=False)

    assert (
        resolve_effective_effect_class(
            ro_spec, requires_explicit_read_only=False, call_policy=ConnectorCallPolicyConfig()
        )
        == "read"
    )
    # Untrusted MCP readOnlyHint fails closed to external_commit without OS override.
    assert (
        resolve_effective_effect_class(
            ro_spec, requires_explicit_read_only=True, call_policy=ConnectorCallPolicyConfig()
        )
        == "external_commit"
    )
    # Unclassified mutating action fails closed to external_commit.
    assert (
        resolve_effective_effect_class(
            mut_spec, requires_explicit_read_only=False, call_policy=ConnectorCallPolicyConfig()
        )
        == "external_commit"
    )
    # Explicit OS override takes precedence.
    pol = ConnectorCallPolicyConfig(
        action_policies={"merge_pr": ActionPolicyOverride(effect_class="internal_write")}
    )
    assert (
        resolve_effective_effect_class(mut_spec, requires_explicit_read_only=True, call_policy=pol)
        == "internal_write"
    )


@pytest.mark.asyncio
async def test_per_action_effect_class_enforcement_and_zero_grant_denial(
    tmp_path: pathlib.Path,
) -> None:
    """Oracle 2 (e2e): read/internal_write run, external_commit approves, financial denies."""
    calls: list[str] = []

    def _mock_http(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(200, json={"ok": True, "path": req.url.path})

    rt = build_control_plane(
        tmp_path / "data", sandbox_override=FakeSandboxRuntime(tmp_path / "sbx")
    )
    rt.connectors._http_transport = httpx.MockTransport(_mock_http)
    rt.connectors._resolver = lambda _h, _p: ("93.184.216.34",)
    try:
        admin = TestClient(rt.server.admin_app)
        admin.post(
            "/v1/admin/bootstrap",
            json={
                "team": {
                    "agents": [
                        {"agent_id": "eng", "name": "Eng"},
                        {"agent_id": "nogrant", "name": "NoGrant"},
                    ]
                }
            },
        )
        reg = admin.post(
            "/v1/admin/connectors",
            json={
                "name": "ops",
                "adapter_type": "http_webhook",
                "ledger_authority": "none",
                "target_binding": {"account_label": "ops-prod"},
                "call_policy": {
                    "allowed_hosts": ["api.ops.test"],
                    "action_policies": {
                        "post_comment": {"effect_class": "internal_write"},
                        "wire_funds": {"effect_class": "financial_commit"},
                    },
                },
                "config": {
                    "base_url": "https://api.ops.test",
                    "outbound_actions": {
                        "get_state": {
                            "url": "{base_url}/state",
                            "method": "GET",
                            "read_only": True,
                        },
                        "post_comment": {
                            "url": "{base_url}/comment",
                            "method": "POST",
                            "read_only": False,
                        },
                        "merge_main": {
                            "url": "{base_url}/merge",
                            "method": "POST",
                            "read_only": False,
                        },
                        "wire_funds": {
                            "url": "{base_url}/wire",
                            "method": "POST",
                            "read_only": False,
                        },
                    },
                },
            },
        )
        assert reg.status_code == 201, reg.text
        pol = rt.policies.upsert_policy(
            name="eng-ops-all",
            description="Grant eng connector.ops.* + connector.list",
            statements=[
                PolicyStatementRecord("s1", "", "allow", "connector.ops.*", "connector:ops"),
                PolicyStatementRecord("s2", "", "allow", "connector.list", "*"),
            ],
            actor_id="board:owner",
        )
        rt.policies.bind_policy(
            BindPolicyInput(
                subject_id="agent:eng",
                policy_id=pol.policy_id,
                binding_kind="grant",
                actor_id="board:owner",
                resource_scope="*",
            )
        )

        # Discovery hides financial_commit (deny), keeps external_commit (require_approval).
        listed = await rt.gateway.call_action(
            ActionCallRequest("agent:eng", "connector.list", {"detail": True})
        )
        ops_actions = {a["action"] for a in listed.data["connectors"][0]["actions"]}
        assert ops_actions == {
            "connector.ops.get_state",
            "connector.ops.post_comment",
            "connector.ops.merge_main",
        }

        # read & internal_write execute directly.
        r_read = await rt.gateway.call_action(
            ActionCallRequest("agent:eng", "connector.ops.get_state", {})
        )
        assert r_read.data["result"]["path"] == "/state"
        r_int = await rt.gateway.call_action(
            ActionCallRequest(
                "agent:eng", "connector.ops.post_comment", {"text": "hi"}, idempotency_key="ik-1"
            )
        )
        assert r_int.data["result"]["path"] == "/comment"

        # Unclassified mutation fails closed to external_commit -> single-use approval required.
        r_ext = await rt.gateway.call_action(
            ActionCallRequest(
                "agent:eng", "connector.ops.merge_main", {"pr": 1}, idempotency_key="ik-2"
            )
        )
        assert r_ext.data["status"] == "pending_approval"
        approval_id = r_ext.data["approval_id"]
        assert "/merge" not in calls

        dec = admin.post(
            f"/v1/admin/approvals/{approval_id}/decide",
            json={"decision": "approve", "note": "Approved merge"},
        )
        assert dec.status_code == 200 and dec.json()["approval"]["status"] == "approved"

        r_exec = await rt.gateway.call_action(
            ActionCallRequest(
                "agent:eng",
                "connector.ops.merge_main",
                {"pr": 1},
                idempotency_key="ik-2",
                approval_id=approval_id,
            )
        )
        assert r_exec.data["result"]["path"] == "/merge"

        # financial_commit is denied with company_guardrail_effect_denied.
        with pytest.raises(PolicyDeniedError, match="company_guardrail_effect_denied"):
            await rt.gateway.call_action(
                ActionCallRequest(
                    "agent:eng", "connector.ops.wire_funds", {"amt": 100}, idempotency_key="ik-3"
                )
            )

        # Zero-grant actor gets default_deny and NEVER creates an approval_requests row.
        assert rt.approvals is not None
        before_count = len(rt.approvals.list_approvals(actor_id="board:owner"))
        with pytest.raises(PolicyDeniedError, match="default_deny"):
            await rt.gateway.call_action(
                ActionCallRequest(
                    "agent:nogrant", "connector.ops.merge_main", {"pr": 2}, idempotency_key="ik-4"
                )
            )
        assert len(rt.approvals.list_approvals(actor_id="board:owner")) == before_count
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_explicit_ledger_authority_inbound_rewrites(tmp_path: pathlib.Path) -> None:
    """Oracle 3: none -> non_ledger, simulated -> simulated_settlement, authoritative preserved."""
    rt = build_control_plane(
        tmp_path / "data", sandbox_override=FakeSandboxRuntime(tmp_path / "sbx")
    )
    try:
        transport = FakeEventTransport()
        deps = WebhookIngressDeps(
            secrets=rt.secrets,
            transport=transport,
            ids=UuidIdGenerator(),
            pause_guard=rt.pause,
        )
        cases = (
            ("c_none", "none", "non_ledger_settlement"),
            ("c_sim", "simulated", "simulated_settlement"),
            ("c_auth", "authoritative", "financial.settled"),
        )
        for name, authority, expected_suffix in cases:
            rec = ConnectorRecord(
                connector_id=f"id-{name}",
                name=name,
                adapter_type="http_webhook",
                ledger_authority=authority,  # type: ignore[arg-type]
                target_binding_json=json.dumps({"account_label": f"acct-{name}"}),
                config_json="{}",
                auth_kind="none",
                inbound_mode="webhook",
                call_policy_json="{}",
                status="active",
                created_at_ns=1,
                updated_at_ns=1,
            )
            await publish_normalized_inbound_event(
                rec,
                NormalizedInboundEvent(
                    event_type="financial.settled",
                    dedupe_key=f"dk-{name}",
                    payload={"external_ref": f"ref-{name}", "amount_minor": 100},
                    occurred_at_ns=time.time_ns(),
                ),
                deps=deps,
                fallback_ns=time.time_ns(),
            )
            ev = transport.events[-1]
            assert ev.topic == f"connector.{name}.{expected_suffix}"
            assert ev.payload["ledger_authority"] == authority
            assert ev.payload["target_account"] == f"acct-{name}"
            assert "environment" not in ev.payload
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_dual_l5_gate_config_patch_cas_ordering_and_stage_patch(
    tmp_path: pathlib.Path,
) -> None:
    """Oracle 4: config L5 gate blocks autonomous commits, checks CAS first & blocks stage_patch."""
    rt = build_control_plane(
        tmp_path / "data", sandbox_override=FakeSandboxRuntime(tmp_path / "sbx")
    )
    try:
        admin = TestClient(rt.server.admin_app)
        admin.post(
            "/v1/admin/bootstrap",
            json={"team": {"agents": [{"agent_id": "ceo", "name": "CEO"}]}},
        )
        cfg = admin.get("/v1/admin/config").json()
        base_hash = cfg["base_hash"]

        # 1. Lifting external_commit -> allow below L5 fails 409 without override.
        blocked = admin.patch(
            "/v1/admin/config",
            json={
                "base_hash": base_hash,
                "patch": {"company": {"external_effect_policy": {"external_commit": "allow"}}},
            },
        )
        assert blocked.status_code == 409 and "Readiness" in blocked.json()["detail"]

        # 2. Stale base_hash WITH override MUST fail 409 version_conflict BEFORE writing audits!
        stale = admin.patch(
            "/v1/admin/config",
            json={
                "base_hash": "0" * 64,
                "patch": {"company": {"external_effect_policy": {"external_commit": "allow"}}},
                "override_readiness_gate": True,
                "override_reason": "Should not audit stale base_hash",
            },
        )
        assert stale.status_code == 409 and stale.json()["code"] == "version_conflict"
        with rt.state.begin_read() as ro:
            assert (
                ro.audit.list_by_action("config.effect_policy_readiness_override", limit=10) == []
            )

        # 3. Valid CAS + Board override succeeds & atomically logs audit + operational signal.
        ok = admin.patch(
            "/v1/admin/config",
            json={
                "base_hash": base_hash,
                "patch": {"company": {"external_effect_policy": {"external_commit": "allow"}}},
                "override_readiness_gate": True,
                "override_reason": "Board approved autonomous external commit for pilot",
            },
        )
        assert ok.status_code == 200
        assert (
            ok.json()["config"]["company"]["external_effect_policy"]["external_commit"] == "allow"
        )
        with rt.state.begin_read() as ro:
            audits = ro.audit.list_by_action("config.effect_policy_readiness_override", limit=10)
            assert len(audits) == 1
            sig = ro.signals.get_active_by_dedupe_key("readiness:effect_policy_override:company")
            assert sig is not None and sig.severity == "warning"

        # 4. Tightening back to require_approval requires NO override below L5.
        tight = admin.patch(
            "/v1/admin/config",
            json={
                "base_hash": ok.json()["base_hash"],
                "patch": {
                    "company": {"external_effect_policy": {"external_commit": "require_approval"}}
                },
            },
        )
        assert tight.status_code == 200

        # 5. config.stage_patch cannot bypass the L5 gate when decided below L5.
        stage_pol = rt.policies.upsert_policy(
            name="ceo-stage",
            description="Allow staging config patches",
            statements=[PolicyStatementRecord("sc1", "", "allow", "config.stage_patch", "*")],
            actor_id="board:owner",
        )
        rt.policies.bind_policy(
            BindPolicyInput(
                subject_id="agent:ceo",
                policy_id=stage_pol.policy_id,
                binding_kind="grant",
                actor_id="board:owner",
                resource_scope="*",
            )
        )
        staged = await rt.gateway.call_action(
            ActionCallRequest(
                "agent:ceo",
                "config.stage_patch",
                {
                    "base_hash": tight.json()["base_hash"],
                    "patch": {"company": {"external_effect_policy": {"financial_commit": "allow"}}},
                    "reason": "Request autonomous payouts",
                },
            )
        )
        dec = admin.post(
            f"/v1/admin/approvals/{staged.data['approval_id']}/decide",
            json={"decision": "approve", "note": "Attempt bypass below L5"},
        )
        assert dec.status_code == 200 and dec.json()["approval"]["status"] == "failed"
        assert "Readiness" in (dec.json()["execution_error"] or "")
        assert (
            rt.config_manager.current_config().company.external_effect_policy.financial_commit
            == "deny"
        )
    finally:
        rt.state.close()


def test_alembic_0012_upgrade_backfill_downgrade_and_hard_controls(tmp_path: pathlib.Path) -> None:
    """Oracle 5: Alembic 0012 backfills legacy rows with FK checks + monotonic hard controls."""
    db_path = tmp_path / "mig0012.sqlite3"
    cfg = _alembic_cfg(db_path)
    alembic_cmd.upgrade(cfg, "head")
    alembic_cmd.downgrade(cfg, "0011_operational_signals")

    eng = create_engine(f"sqlite:///{db_path}")
    try:
        cols_0011 = {c["name"] for c in inspect(eng).get_columns("connectors")}
        assert "environment" in cols_0011 and "ledger_authority" not in cols_0011
        with eng.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys = ON"))
            legacy_rows = (
                ("c-fin-live", "stripe", "live", '{"event_topics":["financial.settled"]}'),
                ("c-gh-live", "github", "live", '{"event_topics":["push"]}'),
                ("c-fin-test", "paper_pay", "test", '{"event_topics":["financial.settled"]}'),
                ("c-sbx", "demo", "sandbox", "{}"),
            )
            for cid, name, env_val, cfg_json in legacy_rows:
                conn.execute(
                    text(
                        "INSERT INTO connectors (connector_id, name, adapter_type, environment, "
                        "config_json, auth_kind, inbound_mode, call_policy_json, status, "
                        "created_at_ns, updated_at_ns) VALUES "
                        "(:cid, :name, 'http_webhook', :env, :cfg, 'none', 'webhook', '{}', "
                        "'active', 1, 1)"
                    ),
                    {"cid": cid, "name": name, "env": env_val, "cfg": cfg_json},
                )
            conn.execute(
                text(
                    "INSERT INTO connector_outbox (outbox_id, idempotency_key, request_hash, "
                    "connector_id, action_name, actor_id, state, attempt_count, "
                    "request_redacted_json, created_at_ns, updated_at_ns) VALUES "
                    "('ob-1', 'ik-1', 'h1', 'c-fin-live', 'charge', 'agent:ceo', 'succeeded', "
                    "1, '{}', 1, 1)"
                )
            )

        alembic_cmd.upgrade(cfg, "0012_connector_boundaries")
        # Idempotent second upgrade run.
        alembic_cmd.upgrade(cfg, "0012_connector_boundaries")

        cols_0012 = {c["name"] for c in inspect(eng).get_columns("connectors")}
        assert {"ledger_authority", "target_binding_json"} <= cols_0012
        assert "environment" not in cols_0012

        with eng.connect() as conn:
            conn.execute(text("PRAGMA foreign_keys = ON"))
            assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
            by_name: dict[str, str] = {
                str(k): str(v)
                for k, v in conn.execute(
                    text("SELECT name, ledger_authority FROM connectors")
                ).fetchall()
            }
            assert by_name == {
                "stripe": "authoritative",
                "github": "none",
                "paper_pay": "simulated",
                "demo": "none",
            }
            assert conn.execute(text("SELECT COUNT(*) FROM connector_outbox")).scalar() == 1
            with pytest.raises(sa.exc.IntegrityError):
                conn.execute(
                    text(
                        "INSERT INTO connectors (connector_id, name, adapter_type, "
                        "ledger_authority, target_binding_json, config_json, auth_kind, "
                        "inbound_mode, call_policy_json, status, created_at_ns, updated_at_ns) "
                        "VALUES ('c-bad', 'bad', 'http_webhook', 'bogus', '{}', '{}', 'none', "
                        "'none', '{}', 'active', 1, 1)"
                    )
                )
    finally:
        eng.dispose()

    # Managed hard controls reject weakening external_effect_policy and allow tightening.
    baseline = {
        "external_effect_policy": {
            "external_commit": "require_approval",
            "financial_commit": "deny",
        }
    }
    assert validate_hard_control_non_weakening(
        baseline,
        {"external_effect_policy": {"external_commit": "allow", "financial_commit": "deny"}},
    )
    assert validate_hard_control_non_weakening(
        baseline,
        {
            "external_effect_policy": {
                "external_commit": "require_approval",
                "financial_commit": "require_approval",
            }
        },
    )
    assert validate_hard_control_non_weakening(baseline, {})
    assert not validate_hard_control_non_weakening(
        baseline,
        {"external_effect_policy": {"external_commit": "deny", "financial_commit": "deny"}},
    )
    assert validate_hard_control_non_weakening(
        {"company.external_effect_policy.external_commit": "require_approval"},
        {"company.external_effect_policy.external_commit": "allow"},
    )
    # Adding a weaker newly-introduced restrictive class to a partial mapping MUST fail closed.
    assert validate_hard_control_non_weakening(
        {"external_effect_policy": {"read": "allow"}},
        {"external_effect_policy": {"read": "allow", "financial_commit": "allow"}},
    )
    assert validate_hard_control_non_weakening(
        {"external_effect_policy": {"read": "allow"}},
        {"external_effect_policy": {"read": "allow", "external_commit": "allow"}},
    )


def test_legacy_config_migration_policy_env_migration_and_mcp_readiness_egress(
    tmp_path: pathlib.Path,
) -> None:
    """Upgrade safety: legacy config.json, policy_statements env->ledger_authority, MCP egress."""
    # 1. Existing config.json carrying legacy company.allow_live_connectors boots cleanly.
    data_dir = tmp_path / "legacy_data"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(
        json.dumps({"company": {"name": "Legacy Co", "allow_live_connectors": False}}),
        encoding="utf-8",
    )
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        admin = TestClient(rt.server.admin_app)
        cfg_resp = admin.get("/v1/admin/config")
        assert cfg_resp.status_code == 200
        company_cfg = cfg_resp.json()["config"]["company"]
        assert "allow_live_connectors" not in company_cfg
        assert company_cfg["external_effect_policy"] == {
            "read": "deny",
            "internal_write": "deny",
            "external_commit": "deny",
            "financial_commit": "deny",
        }

        # New API PATCH passing removed allow_live_connectors still fails closed with 422.
        bad_patch = admin.patch(
            "/v1/admin/config",
            json={
                "base_hash": cfg_resp.json()["base_hash"],
                "patch": {"company": {"allow_live_connectors": True}},
            },
        )
        assert bad_patch.status_code == 422

        # 2. HTTP GET read_only action exposes action_effect_classes={'...': 'read'} on admin API.
        reg_http = admin.post(
            "/v1/admin/connectors",
            json={
                "name": "status_http",
                "adapter_type": "http_webhook",
                "ledger_authority": "none",
                "call_policy": {"allowed_hosts": ["api.status.test"]},
                "config": {
                    "base_url": "https://api.status.test",
                    "outbound_actions": {
                        "get_status": {
                            "url": "{base_url}/status",
                            "method": "GET",
                            "read_only": True,
                        }
                    },
                },
            },
        )
        assert reg_http.status_code == 201
        listed = admin.get("/v1/admin/connectors").json()["connectors"]
        st_conn = next(c for c in listed if c["name"] == "status_http")
        assert st_conn["action_effect_classes"] == {"connector.status_http.get_status": "read"}

        # 3. MCP connector with read_only_hint=True (no OS override) + allow_http fails egress!
        with rt.state.begin_write() as uow:
            uow.connectors.upsert_connector(
                ConnectorRecord(
                    connector_id="c-mcp-ro-hint",
                    name="mcp_insecure",
                    adapter_type="mcp",
                    ledger_authority="none",
                    target_binding_json="{}",
                    config_json=json.dumps({"server_url": "http://127.0.0.1:9999/mcp"}),
                    auth_kind="none",
                    inbound_mode="none",
                    call_policy_json=json.dumps(
                        {
                            "allowed_hosts": ["127.0.0.1"],
                            "allow_http": True,
                            "allow_private_ips": True,
                            "rate_limit_rpm": 60,
                        }
                    ),
                    cached_actions_json=json.dumps(
                        [
                            {
                                "name": "read_docs",
                                "summary": "Read docs",
                                "input_schema": {"type": "object"},
                                "read_only_hint": True,
                                "destructive_hint": False,
                                "idempotent_hint": True,
                            }
                        ]
                    ),
                    status="active",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()
        assert rt.readiness is not None
        checks = {c.check_id: c for c in rt.readiness.evaluate(include_custom=False).checks}
        assert checks["connector_egress_safe"].status == "failed"
        assert checks["connector_rate_and_circuit_limits"].status == "failed"
    finally:
        rt.state.close()


def test_alembic_0012_migrates_legacy_policy_env_conditions(tmp_path: pathlib.Path) -> None:
    """Alembic 0012 migrates legacy policy_statements env conditions -> ledger_authority."""
    db_path = tmp_path / "pol0012.sqlite3"
    cfg = _alembic_cfg(db_path)
    alembic_cmd.upgrade(cfg, "head")
    alembic_cmd.downgrade(cfg, "0011_operational_signals")
    eng = create_engine(f"sqlite:///{db_path}")
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO policies (policy_id, name, description, version, "
                    "created_by, created_at_ns, updated_at_ns) VALUES "
                    "('p1', 'ceo', 'd', 1, 'board:owner', 1, 1)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO policy_statements (statement_id, policy_id, effect, "
                    "action_pattern, resource_pattern, condition_json) VALUES "
                    "('s1', 'p1', 'allow', 'connector.*', '*', :c1), "
                    "('s2', 'p1', 'allow', 'connector.view', '*', :c2)"
                ),
                {
                    "c1": json.dumps({"env": {"in": ["sandbox", "test"]}}),
                    "c2": json.dumps({"env": "sandbox"}),
                },
            )
        alembic_cmd.upgrade(cfg, "0012_connector_boundaries")
        with eng.connect() as conn:
            rows: dict[str, str] = {
                str(k): str(v)
                for k, v in conn.execute(
                    text("SELECT statement_id, condition_json FROM policy_statements")
                ).fetchall()
            }
            assert json.loads(rows["s1"]) == {"ledger_authority": {"in": ["none", "simulated"]}}
            assert json.loads(rows["s2"]) == {"ledger_authority": "none"}
        alembic_cmd.downgrade(cfg, "0011_operational_signals")
        with eng.connect() as conn:
            rows_back: dict[str, str] = {
                str(k): str(v)
                for k, v in conn.execute(
                    text("SELECT statement_id, condition_json FROM policy_statements")
                ).fetchall()
            }
            assert json.loads(rows_back["s1"]) == {"env": {"in": ["sandbox", "test"]}}
            assert json.loads(rows_back["s2"]) == {"env": "sandbox"}
    finally:
        eng.dispose()


@pytest.mark.asyncio
async def test_staged_config_patch_accepts_upgraded_legacy_config_and_rejects_new_legacy_field(
    tmp_path: pathlib.Path,
) -> None:
    """preview_config_patch normalizes persisted legacy config.json yet rejects new legacy patch."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    raw = RuntimeConfig().model_dump(mode="json")
    raw["company"]["allow_live_connectors"] = False
    (data_dir / "config.json").write_text(json.dumps(raw), encoding="utf-8")

    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        assert rt.approvals is not None
        base_hash, preview = rt.approvals.preview_config_patch(
            patch={"company": {"name": "Upgraded Co"}}
        )
        assert base_hash
        assert preview["changes"]

        with pytest.raises(ValidationFailedError):
            rt.approvals.preview_config_patch(patch={"company": {"allow_live_connectors": True}})
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_approval_decision_resolves_http_read_only_action_effect_class(
    tmp_path: pathlib.Path,
) -> None:
    """Non-Board approver with unconditional read grant approves read-only HTTP action."""
    rt = build_control_plane(
        tmp_path / "data", sandbox_override=FakeSandboxRuntime(tmp_path / "sbx")
    )
    try:
        admin = TestClient(rt.server.admin_app)
        admin.post(
            "/v1/admin/bootstrap",
            json={
                "team": {
                    "agents": [
                        {"agent_id": "ceo", "name": "CEO"},
                        {"agent_id": "intern", "name": "Intern"},
                    ]
                }
            },
        )
        reg = admin.post(
            "/v1/admin/connectors",
            json={
                "name": "status_api",
                "adapter_type": "http_webhook",
                "ledger_authority": "none",
                "auth_kind": "none",
                "config": {
                    "base_url": "https://api.example.com",
                    "outbound_actions": {
                        "get_health": {
                            "method": "GET",
                            "url": "{base_url}/health",
                            "read_only": True,
                        }
                    },
                },
            },
        )
        assert reg.status_code == 201, reg.text

        # Grant intern require_approval on status_api, and ceo allow on status_api.
        pol_ceo = rt.policies.upsert_policy(
            actor_id="board:owner",
            name="ceo-status-allow",
            description="Allow CEO on status_api subject to company external_effect_policy",
            statements=[
                PolicyStatementRecord(
                    "s-ceo",
                    "",
                    "allow",
                    "connector.status_api.*",
                    "connector:status_api",
                )
            ],
        )
        rt.policies.bind_policy(
            BindPolicyInput(
                actor_id="board:owner",
                subject_id="agent:ceo",
                policy_id=pol_ceo.policy_id,
                binding_kind="grant",
                resource_scope="connector:status_api",
            )
        )
        pol_intern = rt.policies.upsert_policy(
            actor_id="board:owner",
            name="intern-status-req-approval",
            description="Require approval for intern status reads",
            statements=[
                PolicyStatementRecord(
                    "s-intern",
                    "",
                    "require_approval",
                    "connector.status_api.*",
                    "connector:status_api",
                )
            ],
        )
        rt.policies.bind_policy(
            BindPolicyInput(
                actor_id="board:owner",
                subject_id="agent:intern",
                policy_id=pol_intern.policy_id,
                binding_kind="grant",
                resource_scope="connector:status_api",
            )
        )
        assert rt.approvals is not None
        req_rec, _ = await rt.approvals.request_approval(
            ApprovalRequestInput(
                requester_id="agent:intern",
                action="connector.status_api.get_health",
                resource="connector:status_api",
                args={},
                required_approver="agent:ceo",
            )
        )
        # Under default company external_effect_policy (read=allow,
        # external_commit=require_approval), CEO holds unconditional allow for read only.
        decided = await rt.approvals.decide_approval(
            req_rec.approval_id,
            decision="approve",
            actor_id="agent:ceo",
            note="Read-only HTTP probe approved.",
        )
        assert decided.record.status == "approved"
    finally:
        rt.state.close()


def test_parse_connector_preset_manifest_normalizes_legacy_default_environment() -> None:
    """Legacy v1/v2 drop-in presets with default_environment remain loadable after upgrade."""
    from sourdough.foundation.contracts.connector_manifest import parse_connector_preset_manifest

    sort_order, manifest = parse_connector_preset_manifest(
        {
            "manifest_schema_version": 2,
            "sort_order": 10,
            "preset_id": "legacy_github",
            "adapter_type": "composite",
            "display_name": "Legacy GitHub",
            "category": "engineering",
            "description": "Pre-upgrade preset manifest.",
            "default_environment": "sandbox",
            "default_auth_kind": "bearer",
            "default_inbound_mode": "webhook",
        }
    )
    assert sort_order == 10
    assert manifest.preset_id == "legacy_github"
    assert manifest.default_ledger_authority == "none"

    with pytest.raises(ValueError, match="Unsupported legacy default_environment"):
        parse_connector_preset_manifest(
            {
                "manifest_schema_version": 2,
                "preset_id": "bad_legacy",
                "adapter_type": "composite",
                "display_name": "Bad",
                "category": "engineering",
                "description": "Invalid legacy env.",
                "default_environment": "bogus",
            }
        )


def test_autonomous_effect_policy_gate_evaluates_proposed_config(
    tmp_path: pathlib.Path,
) -> None:
    """Simultaneous policy elevation + sandbox/budget weakening evaluates proposed config."""
    from sourdough.foundation.errors import PreconditionFailedError

    rt = build_control_plane(
        tmp_path / "data", sandbox_override=FakeSandboxRuntime(tmp_path / "sbx")
    )
    try:
        assert rt.readiness is not None
        base_cfg = rt.config_manager.current_config()
        weakened = RuntimeConfig.model_validate(
            {
                **base_cfg.model_dump(mode="json"),
                "sandbox": {
                    **base_cfg.sandbox.model_dump(mode="json"),
                    "policy": {
                        **base_cfg.sandbox.policy.model_dump(mode="json"),
                        "allow_network": True,
                    },
                },
                "company": {
                    **base_cfg.company.model_dump(mode="json"),
                    "external_effect_policy": {
                        **base_cfg.company.external_effect_policy.model_dump(mode="json"),
                        "external_commit": "allow",
                    },
                },
            }
        )
        # Verify evaluate(proposed_config=weakened) catches the L2 sandbox isolation failure
        # even though current persisted config has allow_network=False.
        cur_checks = {c.check_id: c.status for c in rt.readiness.evaluate().checks}
        prop_checks = {
            c.check_id: c.status for c in rt.readiness.evaluate(proposed_config=weakened).checks
        }
        assert cur_checks["sandbox_isolation_hardened"] == "passed"
        assert prop_checks["sandbox_isolation_hardened"] == "failed"

        with pytest.raises(PreconditionFailedError, match="sandbox_isolation_hardened"):
            rt.readiness.enforce_autonomous_effect_policy_gate(
                previous_policy=base_cfg.company.external_effect_policy.model_dump(),
                proposed_policy=weakened.company.external_effect_policy.model_dump(),
                proposed_config=weakened,
                actor_id="board:owner",
            )
    finally:
        rt.state.close()


def test_alembic_revision_ids_fit_postgresql_varchar32() -> None:
    """Every Alembic migration revision ID must fit PostgreSQL alembic_version VARCHAR(32)."""
    import ast

    versions_dir = (
        pathlib.Path(__file__).resolve().parents[2]
        / "src"
        / "sourdough"
        / "foundation"
        / "storage"
        / "alembic"
        / "versions"
    )
    migration_files = sorted(p for p in versions_dir.glob("*.py") if p.name != "__init__.py")
    assert migration_files
    # Legacy pre-RFC-06 revision frozen on main; all 0012+ revisions MUST fit VARCHAR(32).
    legacy_frozen = frozenset({"0006_connector_actions_and_stream"})
    for path in migration_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rev_val: str | None = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "revision":
                        assert isinstance(node.value, ast.Constant)
                        assert isinstance(node.value.value, str)
                        rev_val = node.value.value
        assert rev_val is not None, f"{path.name} missing revision assignment"
        if rev_val not in legacy_frozen:
            assert len(rev_val) <= 32, f"{path.name}: revision '{rev_val}' exceeds 32 chars"


def _seed_legacy_0011_connectors_and_policies(eng: sa.Engine) -> None:
    with eng.begin() as conn:
        for cid, name, env_val, cfg_json in [
            ("c-gh", "github", "live", "{}"),
            ("c-st", "staging_gh", "test", "{}"),
            ("c-pay", "stripe", "live", '{"event_types":["financial.settled"]}'),
            ("c-demo", "demo", "sandbox", "{}"),
        ]:
            conn.execute(
                text(
                    "INSERT INTO connectors (connector_id, name, adapter_type, environment, "
                    "config_json, auth_kind, inbound_mode, call_policy_json, status, "
                    "created_at_ns, updated_at_ns) VALUES "
                    "(:cid, :name, 'http_webhook', :env, :cfg, 'none', 'webhook', '{}', "
                    "'active', 1, 1)"
                ),
                {"cid": cid, "name": name, "env": env_val, "cfg": cfg_json},
            )
        for pid, pname in [
            ("p-ceo", "ceo"),
            ("p-deny", "no-live"),
            ("p-deny-pfx", "no-live-prefix"),
            ("p-gh", "gh-explicit"),
        ]:
            conn.execute(
                text(
                    "INSERT INTO policies (policy_id, name, description, version, "
                    "created_by, created_at_ns, updated_at_ns) VALUES "
                    "(:pid, :pname, 'd', 1, 'board:owner', 1, 1)"
                ),
                {"pid": pid, "pname": pname},
            )
        conn.execute(
            text(
                "INSERT INTO policy_statements (statement_id, policy_id, effect, "
                "action_pattern, resource_pattern, condition_json) VALUES "
                "('s-nonlive', 'p-ceo', 'allow', 'connector.*', '*', :c_nonlive), "
                "('s-sbx', 'p-ceo', 'allow', 'connector.view', '*', :c_sbx), "
                "('s-denylive', 'p-deny', 'deny', 'connector.*', '*', :c_live), "
                "('s-denypfx', 'p-deny-pfx', 'deny', 'connector.*', '*', :c_live_pfx), "
                "('s-gh-allow', 'p-gh', 'allow', 'connector.*', '*', '{}')"
            ),
            {
                "c_nonlive": json.dumps({"env": {"in": ["sandbox", "test"]}}),
                "c_sbx": json.dumps({"env": "sandbox"}),
                "c_live": json.dumps({"env": "live"}),
                "c_live_pfx": json.dumps({"env": {"prefix": "live"}}),
            },
        )


def test_alembic_0012_preserves_legacy_denial_for_non_financial_live_connectors(
    tmp_path: pathlib.Path,
) -> None:
    """0012 migration preserves old denials on non-financial live/test connectors safely."""
    from sourdough.company.governance.policy import (
        AccessRequest,
        ResolvedBinding,
        evaluate_access,
    )
    from sourdough.foundation.contracts.state_models import (
        PolicyBindingRecord,
        PolicyStatementRecord,
    )

    db_path = tmp_path / "sec0012.sqlite3"
    cfg = _alembic_cfg(db_path)
    alembic_cmd.upgrade(cfg, "head")
    alembic_cmd.downgrade(cfg, "0011_operational_signals")
    eng = create_engine(f"sqlite:///{db_path}")
    try:
        _seed_legacy_0011_connectors_and_policies(eng)

        alembic_cmd.upgrade(cfg, "0012_connector_boundaries")
        # Idempotent re-run must not duplicate companion deny statements.
        alembic_cmd.upgrade(cfg, "0012_connector_boundaries")

        with eng.connect() as conn:
            stmt_rows = conn.execute(
                text(
                    "SELECT statement_id, policy_id, effect, action_pattern, resource_pattern, "
                    "condition_json FROM policy_statements"
                )
            ).fetchall()
            auth_by_name = {
                str(n): str(a)
                for n, a in conn.execute(
                    text("SELECT name, ledger_authority FROM connectors")
                ).fetchall()
            }

        stmts_by_policy: dict[str, list[PolicyStatementRecord]] = {}
        for sid, pid, eff, act, res, cj in stmt_rows:
            eff_str = str(eff)
            assert eff_str in {"allow", "deny", "require_approval"}
            eff_lit: Literal["allow", "deny", "require_approval"] = (
                "allow"
                if eff_str == "allow"
                else ("deny" if eff_str == "deny" else "require_approval")
            )
            stmts_by_policy.setdefault(str(pid), []).append(
                PolicyStatementRecord(
                    statement_id=str(sid),
                    policy_id=str(pid),
                    effect=eff_lit,
                    action_pattern=str(act),
                    resource_pattern=str(res),
                    condition_json=str(cj),
                )
            )

        def _binding(pid: str) -> ResolvedBinding:
            return ResolvedBinding(
                binding=PolicyBindingRecord(
                    binding_id=f"b-{pid}",
                    subject_id="agent:worker",
                    policy_id=pid,
                    binding_kind="grant",
                    resource_scope="*",
                    expires_at_ns=None,
                    revoked_at_ns=None,
                    granted_by="board:owner",
                    reason="test",
                    created_at_ns=1,
                ),
                statements=tuple(stmts_by_policy[pid]),
            )

        default_eff = {
            "read": "allow",
            "internal_write": "allow",
            "external_commit": "require_approval",
            "financial_commit": "deny",
        }
        ceo_only = [_binding("p-ceo")]

        def _eval(bindings: list[ResolvedBinding], action: str, cname: str) -> bool:
            return evaluate_access(
                AccessRequest(
                    subject_id="agent:worker",
                    action=action,
                    resource=f"connector:{cname}",
                    context={
                        "effect_class": "read",
                        "ledger_authority": auth_by_name[cname],
                        "connector_name": cname,
                    },
                ),
                bindings,
                external_effect_policy=default_eff,
                now_ns=10,
            ).allowed

        # Employee with legacy env in [sandbox, test] MUST stay denied on non-financial live github
        # and financial live stripe, yet allowed on sandbox demo and test staging_gh.
        assert _eval(ceo_only, "connector.github.get_repo", "github") is False
        assert _eval(ceo_only, "connector.view", "github") is False
        assert _eval(ceo_only, "connector.stripe.get_balance", "stripe") is False
        assert _eval(ceo_only, "connector.demo.ping", "demo") is True
        assert _eval(ceo_only, "connector.staging_gh.get_repo", "staging_gh") is True

        # Separate explicit live grant on github MUST NOT be poisoned by p-ceo's narrowing.
        assert _eval([_binding("p-ceo"), _binding("p-gh")], "connector.github.get_repo", "github")

        # Legacy deny env == live MUST still deny non-financial live github & financial stripe.
        deny_and_allow = [_binding("p-gh"), _binding("p-deny")]
        assert _eval(deny_and_allow, "connector.github.get_repo", "github") is False
        assert _eval(deny_and_allow, "connector.stripe.get_balance", "stripe") is False
        assert _eval(deny_and_allow, "connector.demo.ping", "demo") is True
        assert len(stmts_by_policy["p-deny"]) == 2

        # Legacy prefix-based deny env: {"prefix": "live"} MUST preserve denial on BOTH
        # financial live stripe (ledger_authority=authoritative) and non-financial live github.
        deny_pfx_and_allow = [_binding("p-gh"), _binding("p-deny-pfx")]
        assert _eval(deny_pfx_and_allow, "connector.stripe.get_balance", "stripe") is False
        assert _eval(deny_pfx_and_allow, "connector.github.get_repo", "github") is False
        assert _eval(deny_pfx_and_allow, "connector.demo.ping", "demo") is True

        # Downgrade restores excluded non-financial connectors fail-closed to 'live', removes
        # synthetic companion denies, and restores env predicates cleanly.
        alembic_cmd.downgrade(cfg, "0011_operational_signals")
        with eng.connect() as conn:
            after_down = {
                str(k): str(v)
                for k, v in conn.execute(
                    text("SELECT statement_id, condition_json FROM policy_statements")
                ).fetchall()
            }
            env_after_down = {
                str(n): str(e)
                for n, e in conn.execute(
                    text("SELECT name, environment FROM connectors")
                ).fetchall()
            }
            assert env_after_down == {
                "github": "live",
                "staging_gh": "live",
                "stripe": "live",
                "demo": "sandbox",
            }
            assert not any(sid.startswith("mig0012_deny_") for sid in after_down)
            assert {k: json.loads(after_down[k]) for k in ("s-nonlive", "s-sbx", "s-denylive")} == {
                "s-nonlive": {"env": {"in": ["sandbox", "test"]}},
                "s-sbx": {"env": "sandbox"},
                "s-denylive": {"env": "live"},
            }
    finally:
        eng.dispose()


def test_legacy_allow_live_connectors_false_denies_reads_until_board_opt_in(
    tmp_path: pathlib.Path,
) -> None:
    """Upgrading config.json with allow_live_connectors=false stays fail-closed on reads."""
    from sourdough.foundation.contracts.state_models import PolicyStatementRecord
    from sourdough.foundation.errors import PolicyDeniedError

    data_dir = tmp_path / "legacy_false"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(
        json.dumps({"company": {"name": "Closed Co", "allow_live_connectors": False}}),
        encoding="utf-8",
    )
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        admin = TestClient(rt.server.admin_app)
        assert rt.policies is not None
        pol = rt.policies.upsert_policy(
            actor_id="board:owner",
            name="worker-all-conn",
            description="Unconditional connector grant",
            statements=[
                PolicyStatementRecord(
                    statement_id="s-all-conn",
                    policy_id="",
                    effect="allow",
                    action_pattern="connector.*",
                    resource_pattern="*",
                    condition_json="{}",
                )
            ],
        )
        rt.policies.bind_policy(
            BindPolicyInput(
                actor_id="board:owner",
                subject_id="agent:analyst",
                policy_id=pol.policy_id,
                binding_kind="grant",
                resource_scope="*",
            )
        )
        with pytest.raises(PolicyDeniedError, match="company_guardrail_effect_denied"):
            rt.policies.require_allowed(
                actor_id="agent:analyst",
                action="connector.github.get_repo",
                resource="connector:github",
                context={
                    "effect_class": "read",
                    "ledger_authority": "none",
                    "connector_name": "github",
                },
            )
        # Board explicit opt-in via admin PATCH restores reads.
        snap = admin.get("/v1/admin/config").json()
        patch_resp = admin.patch(
            "/v1/admin/config",
            json={
                "base_hash": snap["base_hash"],
                "patch": {"company": {"external_effect_policy": {"read": "allow"}}},
            },
        )
        assert patch_resp.status_code == 200
        rt.policies.require_allowed(
            actor_id="agent:analyst",
            action="connector.github.get_repo",
            resource="connector:github",
            context={
                "effect_class": "read",
                "ledger_authority": "none",
                "connector_name": "github",
            },
        )
    finally:
        rt.state.close()

    # Legacy allow_live_connectors=true keeps safe RFC 06 defaults (financial_commit=deny).
    true_dir = tmp_path / "legacy_true"
    true_dir.mkdir()
    (true_dir / "config.json").write_text(
        json.dumps({"company": {"name": "Open Co", "allow_live_connectors": True}}),
        encoding="utf-8",
    )
    rt_true = build_control_plane(true_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx2"))
    try:
        eff = rt_true.config_manager.current_config().company.external_effect_policy
        assert eff.read == "allow"
        assert eff.internal_write == "allow"
        assert eff.external_commit == "require_approval"
        assert eff.financial_commit == "deny"
    finally:
        rt_true.state.close()


def _prepare_legacy_0011_data_dir_with_live_connector(
    data_dir: pathlib.Path, *, config_payload: dict[str, object] | None
) -> None:
    """Create a pre-0012 SQLite DB with a non-financial live connector and an employee grant."""
    data_dir.mkdir(parents=True, exist_ok=True)
    if config_payload is not None:
        (data_dir / "config.json").write_text(json.dumps(config_payload), encoding="utf-8")
    db_path = data_dir / "company.sqlite"
    cfg = _alembic_cfg(db_path)
    alembic_cmd.upgrade(cfg, "head")
    alembic_cmd.downgrade(cfg, "0011_operational_signals")
    eng = create_engine(f"sqlite:///{db_path}")
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO connectors (connector_id, name, adapter_type, environment, "
                    "config_json, auth_kind, inbound_mode, call_policy_json, status, "
                    "created_at_ns, updated_at_ns) VALUES "
                    "('c-gh', 'github', 'http_webhook', 'live', '{}', 'none', 'webhook', '{}', "
                    "'active', 1, 1)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO policies (policy_id, name, description, version, "
                    "created_by, created_at_ns, updated_at_ns) VALUES "
                    "('p-all', 'all-conn', 'd', 1, 'board:owner', 1, 1)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO policy_statements (statement_id, policy_id, effect, "
                    "action_pattern, resource_pattern, condition_json) VALUES "
                    "('s-all', 'p-all', 'allow', 'connector.*', '*', '{}')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO policy_bindings (binding_id, subject_id, policy_id, "
                    "binding_kind, resource_scope, granted_by, reason, created_at_ns) VALUES "
                    "('b-all', 'agent:worker', 'p-all', 'grant', '*', 'board:owner', 'legacy', 1)"
                )
            )
    finally:
        eng.dispose()


def test_alembic_0012_preserves_require_approval_for_remapped_live_connectors(
    tmp_path: pathlib.Path,
) -> None:
    """0012 preserves require_approval on non-financial live connectors alongside broad allow."""
    from sourdough.company.governance.policy import (
        AccessRequest,
        ResolvedBinding,
        evaluate_access,
    )
    from sourdough.foundation.contracts.state_models import (
        PolicyBindingRecord,
        PolicyStatementRecord,
    )

    db_path = tmp_path / "reqap0012.sqlite3"
    cfg = _alembic_cfg(db_path)
    alembic_cmd.upgrade(cfg, "head")
    alembic_cmd.downgrade(cfg, "0011_operational_signals")
    eng = create_engine(f"sqlite:///{db_path}")
    try:
        with eng.begin() as conn:
            for cid, name, env_val, cfg_json in [
                ("c-gh", "github", "live", "{}"),
                ("c-pay", "stripe", "live", '{"event_types":["financial.settled"]}'),
                ("c-demo", "demo", "sandbox", "{}"),
            ]:
                conn.execute(
                    text(
                        "INSERT INTO connectors (connector_id, name, adapter_type, environment, "
                        "config_json, auth_kind, inbound_mode, call_policy_json, status, "
                        "created_at_ns, updated_at_ns) VALUES "
                        "(:cid, :name, 'http_webhook', :env, :cfg, 'none', 'webhook', '{}', "
                        "'active', 1, 1)"
                    ),
                    {"cid": cid, "name": name, "env": env_val, "cfg": cfg_json},
                )
            conn.execute(
                text(
                    "INSERT INTO policies (policy_id, name, description, version, "
                    "created_by, created_at_ns, updated_at_ns) VALUES "
                    "('p-combo', 'combo', 'd', 1, 'board:owner', 1, 1)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO policy_statements (statement_id, policy_id, effect, "
                    "action_pattern, resource_pattern, condition_json) VALUES "
                    "('s-allow', 'p-combo', 'allow', 'connector.*', '*', '{}'), "
                    "('s-reqap', 'p-combo', 'require_approval', 'connector.*', '*', :c_live)"
                ),
                {"c_live": json.dumps({"env": "live"})},
            )

        alembic_cmd.upgrade(cfg, "0012_connector_boundaries")
        alembic_cmd.upgrade(cfg, "0012_connector_boundaries")

        with eng.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT statement_id, policy_id, effect, action_pattern, resource_pattern, "
                    "condition_json FROM policy_statements"
                )
            ).fetchall()
            auth_by_name = {
                str(n): str(a)
                for n, a in conn.execute(
                    text("SELECT name, ledger_authority FROM connectors")
                ).fetchall()
            }

        stmts = tuple(
            PolicyStatementRecord(
                statement_id=str(sid),
                policy_id=str(pid),
                effect=(
                    "allow"
                    if str(eff) == "allow"
                    else ("deny" if str(eff) == "deny" else "require_approval")
                ),
                action_pattern=str(act),
                resource_pattern=str(res),
                condition_json=str(cj),
            )
            for sid, pid, eff, act, res, cj in rows
        )
        assert sum(1 for s in stmts if s.statement_id.startswith("mig0012_reqap_")) == 1
        binding = ResolvedBinding(
            binding=PolicyBindingRecord(
                binding_id="b-1",
                subject_id="agent:worker",
                policy_id="p-combo",
                binding_kind="grant",
                resource_scope="*",
                expires_at_ns=None,
                revoked_at_ns=None,
                granted_by="board:owner",
                reason="",
                created_at_ns=1,
            ),
            statements=stmts,
        )
        eff_pol = {
            "read": "allow",
            "internal_write": "allow",
            "external_commit": "require_approval",
            "financial_commit": "deny",
        }
        for cname, eff_cls, exp_allow, exp_req in [
            ("github", "read", False, True),
            ("github", "internal_write", False, True),
            ("stripe", "read", False, True),
            ("demo", "read", True, False),
        ]:
            dec = evaluate_access(
                AccessRequest(
                    "agent:worker",
                    f"connector.{cname}.op",
                    f"connector:{cname}",
                    {
                        "effect_class": eff_cls,
                        "ledger_authority": auth_by_name[cname],
                        "connector_name": cname,
                    },
                ),
                [binding],
                external_effect_policy=eff_pol,
                now_ns=10,
            )
            assert (dec.allowed, dec.requires_approval) == (exp_allow, exp_req)

        alembic_cmd.downgrade(cfg, "0011_operational_signals")
        with eng.connect() as conn:
            env_map = {
                str(n): str(e)
                for n, e in conn.execute(
                    text("SELECT name, environment FROM connectors")
                ).fetchall()
            }
            sids = {
                str(r[0])
                for r in conn.execute(text("SELECT statement_id FROM policy_statements")).fetchall()
            }
            assert env_map == {"github": "live", "stripe": "live", "demo": "sandbox"}
            assert not any(s.startswith("mig0012_reqap_") for s in sids)
    finally:
        eng.dispose()


def test_upgrade_with_omitted_legacy_config_and_live_connector_materializes_deny(
    tmp_path: pathlib.Path,
) -> None:
    """Absent or partial config.json on legacy live-connector upgrade stays fail-closed."""
    from sourdough.foundation.errors import PolicyDeniedError

    # 1. Absent config.json + pre-0012 DB with non-financial live connector -> fail-closed.
    absent_dir = tmp_path / "absent_cfg"
    _prepare_legacy_0011_data_dir_with_live_connector(absent_dir, config_payload=None)
    rt = build_control_plane(absent_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx_a"))
    try:
        eff = rt.config_manager.current_config().company.external_effect_policy
        assert eff.model_dump() == {
            "read": "deny",
            "internal_write": "deny",
            "external_commit": "deny",
            "financial_commit": "deny",
        }
        assert rt.policies is not None
        with pytest.raises(PolicyDeniedError, match="company_guardrail_effect_denied"):
            rt.policies.require_allowed(
                actor_id="agent:worker",
                action="connector.github.get_repo",
                resource="connector:github",
                context={
                    "effect_class": "read",
                    "ledger_authority": "none",
                    "connector_name": "github",
                },
            )
        # Board explicit opt-in persists across restarts.
        admin = TestClient(rt.server.admin_app)
        snap = admin.get("/v1/admin/config").json()
        resp = admin.patch(
            "/v1/admin/config",
            json={
                "base_hash": snap["base_hash"],
                "patch": {"company": {"external_effect_policy": {"read": "allow"}}},
            },
        )
        assert resp.status_code == 200
    finally:
        rt.state.close()

    # Reboot after Board opt-in must retain read="allow".
    rt_reboot = build_control_plane(
        absent_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx_a2")
    )
    try:
        assert rt_reboot.config_manager.current_config().company.external_effect_policy.read == (
            "allow"
        )
    finally:
        rt_reboot.state.close()

    # 2. Partial config.json omitting allow_live_connectors -> preserves name + materializes deny.
    partial_dir = tmp_path / "partial_cfg"
    _prepare_legacy_0011_data_dir_with_live_connector(
        partial_dir, config_payload={"company": {"name": "Partial Legacy Co"}}
    )
    rt_part = build_control_plane(
        partial_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx_p")
    )
    try:
        cfg = rt_part.config_manager.current_config()
        assert cfg.company.name == "Partial Legacy Co"
        assert cfg.company.external_effect_policy.read == "deny"
        assert cfg.company.external_effect_policy.internal_write == "deny"
    finally:
        rt_part.state.close()

    # 3. Explicit allow_live_connectors=true + legacy live connector -> keeps RFC 06 defaults.
    optin_dir = tmp_path / "optin_cfg"
    _prepare_legacy_0011_data_dir_with_live_connector(
        optin_dir, config_payload={"company": {"allow_live_connectors": True}}
    )
    rt_optin = build_control_plane(
        optin_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx_o")
    )
    try:
        eff_opt = rt_optin.config_manager.current_config().company.external_effect_policy
        assert eff_opt.read == "allow"
        assert eff_opt.internal_write == "allow"
        assert eff_opt.external_commit == "require_approval"
        assert eff_opt.financial_commit == "deny"
    finally:
        rt_optin.state.close()

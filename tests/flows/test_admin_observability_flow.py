"""Connected WP-P3.1 flow: /repo audit & rollback, Shift transcript & Steer, catalog & reconcile."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict
from starlette.testclient import TestClient
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent.sessions import JsonlSessionStore
from sourdough.company.admin.operations import MAX_REPO_TEXT_BYTES
from sourdough.company.connectors import ConnectorService, ConnectorServiceHooks
from sourdough.company.governance.audit import AuditEventInput
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorCapabilities,
    ConnectorViewSpec,
    HealthStatus,
    HttpClient,
    InvokeOutcome,
    InvokeSucceeded,
    InvokeUnknown,
    NormalizedInboundEvent,
    OAuthConfig,
    RawWebhookRequest,
    ReconcileConfirmedFailed,
    ReconcileConfirmedSucceeded,
    ReconcileNotFound,
    ReconcileOutcome,
    ReconcileStillPending,
    ReconcileUnsupported,
)
from sourdough.foundation.contracts.execution import SessionRecord
from sourdough.foundation.contracts.proxy import ActionCallRequest, ShiftPrincipal
from sourdough.foundation.contracts.state_models import ShiftRecord, UsageRecord
from sourdough.runtime.events import SqlEventTransport
from sourdough.server import ControlPlaneRuntime, build_control_plane

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FOUNDING_TEMPLATE = REPO_ROOT / "templates" / "founding"


class _DummyCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: str = "https://api.example.test"


class _ReconcilableAdapter:
    adapter_type = "custom_static"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_idempotency_key=True,
        supports_reconcile=True,
        supports_views=True,
    )

    def __init__(self) -> None:
        self.outcomes: dict[str, ReconcileOutcome] = {}
        self.invoke_mode: str = "unknown"

    def config_schema(self) -> type[BaseModel]:
        return _DummyCfg

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None:
        return None

    def static_actions(self, config: BaseModel) -> Sequence[ConnectorActionSpec]:
        del config
        return (
            ConnectorActionSpec(
                name="submit_job",
                summary="Submit an external job.",
                input_schema={"type": "object"},
                read_only_hint=False,
                destructive_hint=True,
            ),
            ConnectorActionSpec(
                name="get_status",
                summary="Read job status.",
                input_schema={"type": "object"},
                read_only_hint=True,
                destructive_hint=False,
            ),
        )

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        del config, http, auth
        return HealthStatus(ok=True, detail="ready")

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        del http, auth
        return self.static_actions(config)

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        del config, http, auth
        if request.action_name == "get_status":
            return InvokeSucceeded(data={"status": "healthy"})
        if self.invoke_mode == "unknown":
            return InvokeUnknown(message="Simulated network timeout")
        return InvokeSucceeded(data={"job": "ok"}, external_ref_id="ext-1")

    async def reconcile(
        self, config: BaseModel, idempotency_key: str, *, http: HttpClient, auth: AuthContext | None
    ) -> ReconcileOutcome:
        del config, http, auth
        return self.outcomes.get(
            idempotency_key, ReconcileUnsupported(reason="No outcome stubbed.")
        )

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent]:
        del config, raw_request, webhook_auth
        return ()

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        return (ConnectorViewSpec(view_id="summary", title="Job Summary", layout="metrics"),)

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        del config, view_id, params, http, auth
        return {"items": [{"label": "Jobs", "value": 4}]}


def _bootstrap_company(client: TestClient) -> None:
    import base64

    team = json.loads((FOUNDING_TEMPLATE / "team.yaml").read_text(encoding="utf-8"))
    charter_b64 = base64.b64encode(b"# Founding Charter\n").decode("ascii")
    resp = client.post(
        "/v1/admin/bootstrap",
        json={"team": team, "repo_files_b64": {"CHARTER.md": charter_b64}, "start": False},
    )
    assert resp.status_code == 200, resp.text


def _verify_repo_audit_and_rollback(client: TestClient, rt: ControlPlaneRuntime) -> None:
    files_resp = client.get("/v1/admin/repos/files")
    assert files_resp.status_code == 200
    paths = [f["path"] for f in files_resp.json()["files"]]
    assert "CHARTER.md" in paths
    assert "agents/ceo/AGENTS.md" in paths

    charter = client.get("/v1/admin/repos/file", params={"path": "CHARTER.md"})
    assert charter.status_code == 200
    assert charter.json()["truncated"] is False

    assert client.get("/v1/admin/repos/file", params={"path": "missing.md"}).status_code == 404

    log_before = client.get("/v1/admin/repos/log", params={"limit": 10}).json()["commits"]
    assert len(log_before) >= 1
    initial_sha = log_before[0]["sha"]

    # Seed binary, oversized text, and agent note files to verify caps and rollback.
    rt.repo.ensure_repo(
        initial_files={
            "company/blob.bin": b"\x00\x01\x02binary",
            "company/large.txt": ("A" * (MAX_REPO_TEXT_BYTES + 200)).encode("utf-8"),
            "agents/ceo/NOTE.md": b"second version\n",
        }
    )
    assert (
        client.get("/v1/admin/repos/file", params={"path": "company/blob.bin"}).status_code == 422
    )
    large = client.get("/v1/admin/repos/file", params={"path": "company/large.txt"})
    assert large.status_code == 200
    assert large.json()["truncated"] is True
    assert len(large.json()["content"].encode("utf-8")) == MAX_REPO_TEXT_BYTES

    log_after = client.get("/v1/admin/repos/log", params={"limit": 10}).json()["commits"]
    head_sha = log_after[0]["sha"]
    diff_resp = client.get("/v1/admin/repos/diff", params={"base": initial_sha, "head": head_sha})
    assert diff_resp.status_code == 200
    assert "agents/ceo/NOTE.md" in diff_resp.json()["diff"]

    rb = client.post(
        "/v1/admin/repos/agents/ceo/rollback",
        json={"target_sha": initial_sha, "reason": "revert bad note"},
    )
    assert rb.status_code == 200, rb.text
    assert rb.json()["path_prefix"] == "agents/ceo"
    assert rb.json()["target_sha"] == initial_sha

    with rt.state.begin_read() as ro:
        audits = ro.audit.list_entries(actor_id="board:owner", limit=20)
    assert any(a.action == "repo.rollback" and a.resource == "repo:agents/ceo" for a in audits)


def _verify_shifts_transcript_and_steer(
    client: TestClient, rt: ControlPlaneRuntime, data_dir: pathlib.Path
) -> None:
    shift_id = "sh_demo_01"
    with rt.state.begin_write() as uow:
        uow.scheduler.insert_shift(
            ShiftRecord(
                shift_id=shift_id,
                agent_id="ceo",
                fencing_token=1,
                execution_profile_snapshot_json="{}",
                status="running",
                started_at_ns=1_000,
                sandbox_id="sbx-1",
            )
        )
        uow.ledger.record_usage(
            UsageRecord(
                usage_id="usg_1",
                recorded_at_ns=1_200,
                agent_id="ceo",
                shift_id=shift_id,
                provider="openai_codex",
                model="gpt-6-luna",
                billing_mode="api_usage",
                request_count=2,
                input_tokens=500,
                output_tokens=150,
                cost_minor=1200,
                currency="USD",
                minor_exponent=6,
            )
        )
        uow.commit()

    rt.audit.record(
        AuditEventInput(
            actor_id="agent:ceo",
            shift_id=shift_id,
            action="work.comment",
            resource="work:wrk-1",
            outcome="allowed",
            reason_code="policy_allow",
        )
    )
    sessions = JsonlSessionStore(data_dir)
    sessions.append(
        "ceo",
        SessionRecord(
            shift_id=shift_id,
            agent_id="ceo",
            occurred_at_ns=1_100,
            kind="shift_start",
            data={"provider": "openai_codex", "api_key": "sk-" + "0" * 24},
        ),
    )

    shifts_resp = client.get("/v1/admin/shifts", params={"agent_id": "ceo"})
    assert shifts_resp.status_code == 200
    assert shifts_resp.json()["shifts"][0]["shift_id"] == shift_id

    tr = client.get(f"/v1/admin/shifts/{shift_id}/transcript")
    assert tr.status_code == 200
    body = tr.json()
    assert body["shift"]["shift_id"] == shift_id
    assert len(body["session_entries"]) == 1
    assert "sk-" + "0" * 24 not in json.dumps(body["session_entries"])
    assert len(body["audit_entries"]) == 1
    assert body["usage"][0]["input_tokens"] == 500

    # Mint active ShiftToken and verify follow_up keeps it, while interrupt_redirect revokes it.
    tok = rt.tokens.mint(
        ShiftPrincipal(
            instance_id="test",
            agent_id="ceo",
            shift_id=shift_id,
            fencing_token=1,
            expires_at_ns=9_999_999_999_999_999_999,
        )
    )
    fu = client.post(
        "/v1/admin/agents/ceo/steer",
        json={"mode": "follow_up", "message": "Please summarize Q3 priorities."},
    )
    assert fu.status_code == 200
    assert fu.json()["interrupted_shift_id"] is None
    assert rt.tokens.verify(tok).shift_id == shift_id

    ir = client.post(
        "/v1/admin/agents/ceo/steer",
        json={"mode": "interrupt_redirect", "message": "Stop and investigate incident."},
    )
    assert ir.status_code == 200
    assert ir.json()["interrupted_shift_id"] == shift_id
    assert rt.tokens.active_count == 0  # ShiftToken immediately revoked!


def test_phase3_repo_shifts_steer_and_history_flow(tmp_path: pathlib.Path) -> None:
    data_dir = tmp_path / "inst"
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            _bootstrap_company(client)
            _verify_repo_audit_and_rollback(client, rt)
            _verify_shifts_transcript_and_steer(client, rt, data_dir)

            # Verify work.comment + work.get returns entries deterministically without cursor drift.
            created = client.post(
                "/v1/admin/actions/call",
                json={"action": "work.create", "args": {"title": "Board Check-in"}},
            ).json()["data"]
            wid = created["work_id"]
            post_res = client.post(
                "/v1/admin/actions/call",
                json={"action": "work.comment", "args": {"work_id": wid, "body": "Board hi"}},
            )
            assert post_res.status_code == 200
            entries1 = client.post(
                "/v1/admin/actions/call",
                json={"action": "work.get", "args": {"work_id": wid}},
            ).json()["data"]["entries"]
            entries2 = client.post(
                "/v1/admin/actions/call",
                json={"action": "work.get", "args": {"work_id": wid}},
            ).json()["data"]["entries"]
            assert len(entries1) == len(entries2) == 1
            assert entries1[-1]["body"] == "Board hi"
            assert isinstance(entries1[-1]["created_at_ns"], int)
    finally:
        rt.state.close()
        if isinstance(rt.events, SqlEventTransport):
            rt.events.close()


def _verify_all_reconcile_outcomes(
    client: TestClient, rt: ControlPlaneRuntime, adapter: _ReconcilableAdapter
) -> None:
    cases: list[tuple[str, ReconcileOutcome, int, str]] = [
        (
            "idem-ok",
            ReconcileConfirmedSucceeded(data={"settled": True}, external_ref_id="ext-99"),
            200,
            "succeeded",
        ),
        (
            "idem-fail",
            ReconcileConfirmedFailed(error_code="rejected", message="declined"),
            200,
            "failed",
        ),
        ("idem-missing", ReconcileNotFound(), 200, "failed"),
        ("idem-pending", ReconcileStillPending(), 200, "outcome_unknown"),
        ("idem-unsup", ReconcileUnsupported(reason="not supported"), 409, "outcome_unknown"),
    ]
    for idem_key, outcome, expected_http, expected_state in cases:
        call = client.post(
            "/v1/admin/actions/call",
            json={
                "action": "connector.jobs.submit_job",
                "args": {"job": idem_key},
                "idempotency_key": idem_key,
            },
        )
        assert call.status_code == 504
        adapter.outcomes[idem_key] = outcome
        rec_resp = client.post(
            "/v1/admin/connectors/jobs/reconcile",
            json={"idempotency_key": idem_key},
        )
        assert rec_resp.status_code == expected_http, rec_resp.text
        if expected_http == 200:
            assert rec_resp.json()["state"] == expected_state
            assert rec_resp.json()["outcome"] == outcome.kind
        with rt.state.begin_read() as ro:
            ob = ro.connectors.get_outbox_by_key(idem_key)
        assert ob is not None
        assert ob.state == expected_state

    idem_repeat = client.post(
        "/v1/admin/connectors/jobs/reconcile",
        json={"idempotency_key": "idem-ok"},
    )
    assert idem_repeat.status_code == 200
    assert idem_repeat.json()["outcome"] == "already_terminal"
    assert idem_repeat.json()["external_ref_id"] == "ext-99"


def test_phase3_connector_catalog_restart_hydration_and_all_reconcile_outcomes(
    tmp_path: pathlib.Path,
) -> None:
    import asyncio

    data_dir = tmp_path / "inst-conn"
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx-conn"))
    adapter = _ReconcilableAdapter()
    rt.connectors._adapters[adapter.adapter_type] = adapter
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            cat = client.get("/v1/admin/connectors/catalog")
            assert cat.status_code == 200
            adapter_types = [a["adapter_type"] for a in cat.json()["adapters"]]
            assert {"http_webhook", "mcp", "custom_static"} <= set(adapter_types)
            custom_meta = next(
                a for a in cat.json()["adapters"] if a["adapter_type"] == "custom_static"
            )
            assert custom_meta["views"][0]["view_id"] == "summary"
            assert "properties" in custom_meta["config_schema"]

            reg = client.post(
                "/v1/admin/connectors",
                json={
                    "name": "jobs",
                    "adapter_type": "custom_static",
                    "environment": "sandbox",
                    "config": {"endpoint": "https://api.example.test"},
                    "auto_sync": False,
                },
            )
            assert reg.status_code == 201
            listed = client.get("/v1/admin/connectors").json()["connectors"]
            jobs_row = next(c for c in listed if c["name"] == "jobs")
            assert jobs_row["views"] == [
                {"view_id": "summary", "title": "Job Summary", "layout": "metrics"}
            ]

            # Fresh ConnectorService hydrates static_actions() without manual /sync.
            restarted = ConnectorService(
                state=rt.state,
                secrets=rt.secrets,
                transport=rt.events,
                adapters={adapter.adapter_type: adapter},
                hooks=ConnectorServiceHooks(audit=rt.audit),
            )
            desc_names = [d.name for d in restarted.list_connector_descriptors()]
            assert "connector.jobs.submit_job" in desc_names
            assert "connector.jobs.get_status" in desc_names
            read_out = asyncio.run(
                restarted.invoke_connector_action(
                    ActionCallRequest(actor_id="board:owner", action="connector.jobs.get_status")
                )
            )
            assert isinstance(read_out["result"], dict)
            assert read_out["result"]["status"] == "healthy"
            _verify_all_reconcile_outcomes(client, rt, adapter)

            # Slice 1 P0: enum parity with schema.py CHECK constraints (no SQLite IntegrityError).
            bad_auth = client.post(
                "/v1/admin/connectors",
                json={
                    "name": "bad-hmac",
                    "adapter_type": "custom_static",
                    "environment": "sandbox",
                    "auth_kind": "hmac",
                    "config": {"endpoint": "https://api.example.test"},
                    "auto_sync": False,
                },
            )
            assert bad_auth.status_code == 422

            bad_inbound = client.post(
                "/v1/admin/connectors",
                json={
                    "name": "bad-poll",
                    "adapter_type": "custom_static",
                    "environment": "sandbox",
                    "inbound_mode": "poll",
                    "config": {"endpoint": "https://api.example.test"},
                    "auto_sync": False,
                },
            )
            assert bad_inbound.status_code == 422

            valid_transport = client.post(
                "/v1/admin/connectors",
                json={
                    "name": "jobs-transport",
                    "adapter_type": "custom_static",
                    "environment": "sandbox",
                    "auth_kind": "bearer",
                    "inbound_mode": "transport",
                    "call_policy": {"allowed_hosts": ["api.example.test"]},
                    "config": {"endpoint": "https://api.example.test"},
                    "auto_sync": False,
                },
            )
            assert valid_transport.status_code == 201
    finally:
        rt.state.close()
        if isinstance(rt.events, SqlEventTransport):
            rt.events.close()


def test_slice1_pause_permits_board_reads_and_blocks_mutations_and_agents(
    tmp_path: pathlib.Path,
) -> None:
    import asyncio
    import base64

    import pytest

    from sourdough.foundation.errors import PausedError

    data_dir = tmp_path / "inst-pause"
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx-pause"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            team = json.loads(
                (
                    pathlib.Path(__file__).resolve().parents[2]
                    / "templates"
                    / "founding"
                    / "team.yaml"
                ).read_text(encoding="utf-8")
            )
            boot = client.post(
                "/v1/admin/bootstrap",
                json={
                    "team": team,
                    "repo_files_b64": {
                        "CHARTER.md": base64.b64encode(b"# Charter\n").decode("ascii")
                    },
                    "start": False,
                },
            )
            assert boot.status_code == 200, boot.text

            pause = client.post(
                "/v1/admin/pause", json={"scope": "company:all", "reason": "Board review pause"}
            )
            assert pause.status_code == 200

            # Non-mutating Board reads stay operational under company:all Pause.
            for action, args in [
                ("agent.list", {"limit": 50}),
                ("work.list", {"concise": False, "limit": 50}),
                ("ledger.accounts", {"mode": "list"}),
                ("ledger.report", {"kind": "trial_balance"}),
                ("audit.list", {"limit": 20}),
            ]:
                resp = client.post("/v1/admin/actions/call", json={"action": action, "args": args})
                assert resp.status_code == 200, f"{action} failed under pause: {resp.text}"

            # Mutating Board actions remain blocked with 503 PausedError.
            mut_work = client.post(
                "/v1/admin/actions/call",
                json={"action": "work.create", "args": {"title": "Blocked while paused"}},
            )
            assert mut_work.status_code == 503
            mut_acct = client.post(
                "/v1/admin/actions/call",
                json={
                    "action": "ledger.accounts",
                    "args": {
                        "mode": "create",
                        "code": "asset:cash:reserve",
                        "name": "Reserve",
                        "account_type": "asset",
                    },
                },
            )
            assert mut_acct.status_code == 503

            # Autonomous agent reads remain halted under Pause.
            with pytest.raises(PausedError):
                asyncio.run(
                    rt.gateway.call_action(
                        ActionCallRequest(actor_id="agent:ceo", action="agent.list")
                    )
                )

            # Resuming unlocks Board mutations again.
            resumed = client.delete("/v1/admin/pause/company:all")
            assert resumed.status_code == 200
            after_resume = client.post(
                "/v1/admin/actions/call",
                json={"action": "work.create", "args": {"title": "Allowed after resume"}},
            )
            assert after_resume.status_code == 200
    finally:
        rt.state.close()
        if isinstance(rt.events, SqlEventTransport):
            rt.events.close()

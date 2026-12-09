"""Wave 5 (REQ-REF-17) failure-mode contract & recovery verification suite."""

from __future__ import annotations

import http.server
import json
import pathlib
import struct
import threading
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, ClassVar

import httpx
import pytest
from external.drivers.mcp import (
    McpConnectorAdapter,
    McpConnectorConfig,
    compute_tool_schema_hash,
)
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent.runner import AgentShiftRunner, GitPushResult
from sourdough.company.connectors.service import (
    ConnectorService,
    ConnectorServiceHooks,
    RegisterConnectorInput,
)
from sourdough.company.governance.agents import HireAgentInput
from sourdough.company.governance.audit import AuditService
from sourdough.foundation.contracts.connector import ConnectorAdapter
from sourdough.foundation.contracts.execution import (
    SessionRecord,
    ShiftExecutionInput,
    ShiftTriggerEvent,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ShiftPrincipal
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ExecResult,
    NetworkEndpointRule,
    ReconcileReport,
    RepoMountSpec,
    SandboxCapabilities,
    SandboxHandle,
    SandboxPolicy,
    SandboxSpec,
)
from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.foundation.contracts.state_models import (
    ConnectorOutboxRecord,
    InboxItemRecord,
    ShiftRecord,
)
from sourdough.foundation.errors import OutcomeUnknownError, PreconditionFailedError
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.proxy import (
    LlmProxyService,
    ProviderEndpoint,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    create_sandbox_proxy_app,
)
from sourdough.runtime.sandbox.docker_http import HttpDockerClient
from sourdough.sdk.client import ActionClientError, SourdoughClient
from sourdough.server import build_control_plane


class _MemorySecrets:
    store_name = "memory"

    def __init__(self, initial: Mapping[str, str] | None = None) -> None:
        self._data = dict(initial or {})

    def has_secret(self, secret_ref: str) -> bool:
        return secret_ref in self._data

    def resolve_secret(self, secret_ref: str) -> MaskedSecret:
        return MaskedSecret(self._data[secret_ref])

    def put_secret(self, key: str, secret: str) -> str:
        self._data[key] = secret
        return key

    def delete_secret(self, key: str) -> bool:
        return self._data.pop(key, None) is not None


# ---------------------------------------------------------------------------
# 1. httpx.TimeoutException / ConnectError across LLM Proxy & Connectors
# ---------------------------------------------------------------------------


def test_llm_proxy_maps_timeout_and_connect_error_to_504_and_502(tmp_path: pathlib.Path) -> None:
    tokens = ShiftTokenRegistry()
    tok = tokens.mint(ShiftPrincipal("inst-1", "ceo", "sh-1", 1, expires_at_ns=10**19))
    secrets = _MemorySecrets({"openai_key": "sk-test-123"})
    endpoint = ProviderEndpoint(
        provider="openai",
        upstream_base_url="https://api.openai.test",
        secret_ref="openai_key",
    )

    def _timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream stalled", request=req)

    def _connect_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("upstream refused", request=req)

    for handler, expected_status, expected_code in (
        (_timeout_handler, 504, "gateway_timeout"),
        (_connect_handler, 502, "bad_gateway"),
    ):
        llm_proxy = LlmProxyService(
            endpoints={"openai": endpoint},
            secret_store=secrets,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        rt = build_control_plane(
            tmp_path / f"llm_{expected_status}", sandbox_override=FakeSandboxRuntime(tmp_path)
        )
        try:
            app = create_sandbox_proxy_app(
                SandboxProxyDeps(
                    tokens=tokens,
                    dispatcher=rt.gateway,
                    bare_repo_path=tmp_path / "repo.git",
                    repo_write_lock=threading.Lock(),
                    llm_proxy=llm_proxy,
                )
            )
            with TestClient(app, base_url="http://127.0.0.1:8000") as cli:
                resp = cli.post(
                    "/v1/llm/openai/v1/responses",
                    headers={"Authorization": f"Bearer {tok}"},
                    content=b'{"model":"gpt-test","input":"hi"}',
                )
            assert resp.status_code == expected_status
            body = resp.json()
            assert body["ok"] is False
            assert body["error"]["code"] == expected_code
            assert body["error"]["retryable"] is True
        finally:
            rt.state.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "idem_key"),
    [
        (lambda req: httpx.ReadTimeout("mcp timed out", request=req), "idem-timeout-1"),
        (lambda req: httpx.ConnectError("mcp refused", request=req), "idem-connect-1"),
    ],
)
async def test_connector_invoke_transport_faults_mark_outbox_outcome_unknown(
    tmp_path: pathlib.Path,
    exc_factory: Any,
    idem_key: str,
) -> None:
    state = SqlStateStore.from_data_dir(tmp_path / f"db_{idem_key}")
    transport = FakeEventTransport()
    audit = AuditService(state=state)
    tool_schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    pin = compute_tool_schema_hash("place_order", "Place order", tool_schema)

    def _mcp_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if body["method"] == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "tools": [
                            {
                                "name": "place_order",
                                "description": "Place order",
                                "inputSchema": tool_schema,
                            }
                        ]
                    },
                },
            )
        raise exc_factory(req)

    adapters: dict[str, ConnectorAdapter] = {"mcp": McpConnectorAdapter()}
    svc = ConnectorService(
        state=state,
        secrets=_MemorySecrets(),
        transport=transport,
        adapters=adapters,
        hooks=ConnectorServiceHooks(
            audit=audit,
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_mcp_handler),
        ),
    )
    svc.register_connector(
        RegisterConnectorInput(
            name="broker",
            adapter_type="mcp",
            ledger_authority="none",
            config=McpConnectorConfig(
                server_url="https://api.vendor.test/mcp",
                pinned_tool_hashes={"place_order": pin},
            ).model_dump(mode="json"),
            auth_kind="none",
            call_policy={"allowed_hosts": ["api.vendor.test"]},
        )
    )
    await svc.sync_actions("broker")
    with pytest.raises(OutcomeUnknownError):
        await svc.invoke_connector_action(
            ActionCallRequest(
                actor_id="agent:ceo",
                action="connector.broker.place_order",
                args={"x": "buy"},
                idempotency_key=idem_key,
            )
        )
    with state.begin_read() as ro:
        ob = ro.connectors.get_outbox_by_key(idem_key)
    assert ob is not None
    assert ob.state == "outcome_unknown"
    state.close()


def test_docker_http_exec_propagates_timeout_and_connect_errors() -> None:
    """REQ-REF-17: Docker exec transport timeouts and connect failures fail closed explicitly."""

    def _timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("docker proxy timed out", request=req)

    def _connect(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("docker proxy refused", request=req)

    cli_timeout = HttpDockerClient(
        base_url="http://docker.test", transport=httpx.MockTransport(_timeout)
    )
    with pytest.raises(httpx.ReadTimeout):
        cli_timeout.api.exec_start("exec-timeout", demux=True)

    cli_connect = HttpDockerClient(
        base_url="http://docker.test", transport=httpx.MockTransport(_connect)
    )
    with pytest.raises(httpx.ConnectError):
        cli_connect.api.exec_create("cid-1", cmd=["/bin/true"])


# ---------------------------------------------------------------------------
# 2. Truncated / Malformed JSON on :8000, :8080, and sdk/client.py
# ---------------------------------------------------------------------------


class _TruncatedJsonHandler(http.server.BaseHTTPRequestHandler):
    raw_body: ClassVar[bytes] = b'{"ok": tru'

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.raw_body)))
        self.end_headers()
        self.wfile.write(self.raw_body)


def test_truncated_and_malformed_json_across_proxies_and_sdk(tmp_path: pathlib.Path) -> None:
    rt = build_control_plane(tmp_path / "json_err", sandbox_override=FakeSandboxRuntime(tmp_path))
    try:
        tok = rt.tokens.mint(ShiftPrincipal("inst-1", "ceo", "sh-1", 1, expires_at_ns=10**19))
        with (
            TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as admin_c,
            TestClient(rt.server.sandbox_app, base_url="http://127.0.0.1:8000") as sbx_c,
        ):
            for bad_body in (b'{"action":', b"[]", b"\xff\xfe"):
                r_sbx = sbx_c.post(
                    "/v1/actions/call",
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    content=bad_body,
                )
                assert r_sbx.status_code == 422
                assert r_sbx.json()["error"]["code"] == "validation_error"

                r_adm = admin_c.post(
                    "/v1/admin/pause",
                    headers={"Content-Type": "application/json"},
                    content=bad_body,
                )
                assert r_adm.status_code == 422
                assert r_adm.headers["content-type"].startswith("application/problem+json")
    finally:
        rt.state.close()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TruncatedJsonHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cli = SourdoughClient(gateway_url=f"http://127.0.0.1:{port}", shift_token="tok")
        with pytest.raises(ActionClientError) as exc_info:
            cli.call("work.list")
        assert exc_info.value.code == "outcome_unknown"
        assert exc_info.value.retryable is False
        assert exc_info.value.status_code == 200
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 3. End-to-End MCP Non-Terminal Reconcile & isError Fail-Closed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_non_terminal_and_is_error_reconcile_end_to_end(
    tmp_path: pathlib.Path,
) -> None:
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    transport = FakeEventTransport()
    audit = AuditService(state=state)
    tool_schema = {"type": "object", "properties": {"idempotency_key": {"type": "string"}}}
    pin = compute_tool_schema_hash("check_order", "Check order status", tool_schema)

    def _mcp_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if body["method"] == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "tools": [
                            {
                                "name": "check_order",
                                "description": "Check order status",
                                "inputSchema": tool_schema,
                            }
                        ]
                    },
                },
            )
        key = body["params"]["arguments"]["idempotency_key"]
        if key == "k-err":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "text": "boom"}}
            )
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "result": {"status": "in_progress"}}
        )

    adapters: dict[str, ConnectorAdapter] = {"mcp": McpConnectorAdapter()}
    svc = ConnectorService(
        state=state,
        secrets=_MemorySecrets(),
        transport=transport,
        adapters=adapters,
        hooks=ConnectorServiceHooks(
            audit=audit,
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_mcp_handler),
        ),
    )
    rec = svc.register_connector(
        RegisterConnectorInput(
            name="orders",
            adapter_type="mcp",
            ledger_authority="none",
            config=McpConnectorConfig(
                server_url="https://api.vendor.test/mcp",
                pinned_tool_hashes={"check_order": pin},
                reconcile_action="check_order",
            ).model_dump(mode="json"),
            auth_kind="none",
            call_policy={"allowed_hosts": ["api.vendor.test"]},
        )
    )
    with state.begin_write() as uow:
        for oid, ik in (("ob-p", "k-pending"), ("ob-e", "k-err")):
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    outbox_id=oid,
                    idempotency_key=ik,
                    request_hash="h",
                    connector_id=rec.connector_id,
                    action_name="place",
                    actor_id="agent:ceo",
                    state="outcome_unknown",
                    attempt_count=1,
                    request_redacted_json="{}",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
        uow.commit()

    res = await svc.reconcile_outbox("orders", idempotency_key="k-pending")
    assert res["state"] == "outcome_unknown"
    assert res["outcome"] == "still_pending"
    with pytest.raises(PreconditionFailedError):
        await svc.reconcile_outbox("orders", idempotency_key="k-err")

    with state.begin_read() as ro:
        assert ro.connectors.get_outbox("ob-p") is not None
        assert ro.connectors.get_outbox("ob-p").state == "outcome_unknown"  # type: ignore[union-attr]
        assert any(
            a.action == "connector.orders.reconcile" for a in ro.audit.list_entries(limit=10)
        )
    state.close()


# ---------------------------------------------------------------------------
# 4. Multi-Chunk HttpDockerClient Streaming Cap (demux=True)
# ---------------------------------------------------------------------------


def test_docker_http_multi_chunk_demux_streaming_cap() -> None:
    def _frame(stream_id: int, payload: bytes) -> bytes:
        return struct.pack(">BxxxI", stream_id, len(payload)) + payload

    raw_frames = b"".join(_frame(1 if i % 2 == 0 else 2, b"X" * 300) for i in range(20))

    class _ChunkedByteStream(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            for pos in range(0, len(raw_frames), 128):
                yield raw_frames[pos : pos + 128]

    cli = HttpDockerClient(
        base_url="http://docker.test",
        max_output_bytes=1024,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=_ChunkedByteStream())),
    )
    demuxed = cli.api.exec_start("exec-1", demux=True)
    assert isinstance(demuxed, tuple)
    stdout_b, stderr_b = demuxed
    assert stdout_b is not None and stderr_b is not None
    assert len(stdout_b) + len(stderr_b) <= 1024
    assert len(stdout_b) > 0 and len(stderr_b) > 0


# ---------------------------------------------------------------------------
# 5. Full Process Crash-Restart Recovery via build_control_plane()
# ---------------------------------------------------------------------------


class _OfflineHarnessSandbox(FakeSandboxRuntime):
    """FakeSandboxRuntime running real git commands while returning exit 0 for harness execs."""

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> Any:
        if request.argv and request.argv[0] == "git":
            return super().start_exec(handle, request)
        self.exec_history.append(request)
        return _MinimalExecHandle(ExecResult(exit_code=0, stdout=b"resumed ok\n", stderr=b""))


@pytest.mark.asyncio
async def test_control_plane_process_crash_restart_reclaims_and_reexecutes(
    tmp_path: pathlib.Path,
) -> None:
    data_dir = tmp_path / "cp_crash"
    rt1 = build_control_plane(data_dir, sandbox_override=_OfflineHarnessSandbox(tmp_path / "sbx1"))
    rt1.repo.ensure_repo()
    rt1.agents.hire(
        HireAgentInput(
            agent_id="ceo",
            name="Chief Exec",
            role="CEO",
            mission="Operate company.",
            execution_profile_ref="default",
            actor_id="board:owner",
        )
    )
    with rt1.state.begin_write() as uow:
        uow.scheduler.insert_shift(
            ShiftRecord(
                shift_id="sh-crashed-1",
                agent_id="ceo",
                fencing_token=1,
                execution_profile_snapshot_json="{}",
                status="running",
                started_at_ns=100,
            )
        )
        uow.scheduler.enqueue_inbox_idempotent(
            InboxItemRecord(
                item_id="inb-crashed-1",
                agent_id="ceo",
                event_id="ev-crashed-1",
                topic="board.steer",
                event_payload_json='{"source":"board","payload":{"message":"Resume task"}}',
                priority=0,
                state="running",
                attempt_count=1,
                next_attempt_at_ns=100,
                created_at_ns=100,
                updated_at_ns=100,
                shift_id="sh-crashed-1",
                fencing_token=1,
                lease_expires_at_ns=200,
            )
        )
        uow.commit()
    rt1.state.close()

    # Boot fresh Control Plane runtime on the same data_dir and re-execute reclaimed work.
    sbx2 = _OfflineHarnessSandbox(tmp_path / "sbx2")
    rt2 = build_control_plane(data_dir, sandbox_override=sbx2)
    try:
        reclaimed, _report = rt2.dispatcher.startup_reconcile()
        assert "sh-crashed-1" in reclaimed
        with rt2.state.begin_read() as ro:
            crashed = ro.scheduler.get_shift("sh-crashed-1")
            inbox_items = ro.scheduler.list_inbox_items(agent_id="ceo", state="queued", limit=10)
            ag = ro.agents.get("ceo")
        assert crashed is not None and crashed.status == "timed_out"
        assert crashed.error_code == "shift_lease_expired"
        assert len(inbox_items) == 1 and inbox_items[0].item_id == "inb-crashed-1"
        assert ag is not None and ag.fencing_token >= 1

        # Actually dispatch the reclaimed inbox item on the restarted runtime.
        outcome = await rt2.dispatcher.dispatch_agent(
            "ceo", repo_proxy_url=str(data_dir / "repo.git")
        )
        assert outcome.dispatched is True
        assert outcome.shift_id is not None and outcome.shift_id != "sh-crashed-1"
        assert outcome.result is not None and outcome.result.status == "succeeded"
        with rt2.state.begin_read() as ro:
            fresh_shift = ro.scheduler.get_shift(outcome.shift_id)
            done_items = ro.scheduler.list_inbox_items(agent_id="ceo", state="done", limit=10)
            ag_after = ro.agents.get("ceo")
        assert fresh_shift is not None and fresh_shift.status == "succeeded"
        assert fresh_shift.fencing_token > 1
        assert any(it.item_id == "inb-crashed-1" for it in done_items)
        assert ag_after is not None and ag_after.fencing_token == fresh_shift.fencing_token
    finally:
        rt2.state.close()


# ---------------------------------------------------------------------------
# 6. AgentShiftRunner._finalize() & Best-Effort Cleanup Fault Recovery
# ---------------------------------------------------------------------------


class _FailingSessionStore:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def append(self, agent_id: str, record: SessionRecord) -> None:
        del agent_id
        self.calls.append(record.kind)
        if record.kind == "shift_end":
            raise OSError("disk full")

    def read_recent(self, agent_id: str, *, limit: int = 50) -> Sequence[SessionRecord]:
        del agent_id, limit
        return ()

    def read_shift(self, agent_id: str, shift_id: str) -> Sequence[SessionRecord]:
        del agent_id, shift_id
        return ()


class _MinimalExecHandle:
    exec_id = "ex-1"

    def __init__(self, res: ExecResult) -> None:
        self._res = res
        self.killed = False

    def wait(
        self, *, cancel_event: threading.Event | None = None, timeout_seconds: float | None = None
    ) -> ExecResult:
        del cancel_event, timeout_seconds
        return self._res

    def kill(self) -> None:
        self.killed = True


class _FaultyCleanupSandbox:
    runtime_name = "faulty"

    def __init__(self) -> None:
        self.released: list[tuple[str, bool]] = []

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            kernel_isolated=True,
            supports_l7_egress_policy=False,
            supports_warm_reuse=True,
            supports_write_file=True,
        )

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    def reconcile_instance(self, instance_id: str) -> ReconcileReport:
        return ReconcileReport(instance_id=instance_id)

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> list[str]:
        del instance_id, active_run_token
        return []

    def acquire(self, spec: SandboxSpec) -> SandboxHandle:
        return SandboxHandle("sbx-1", "faulty", spec.instance_id, spec.agent_id, spec.policy_sha)

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None:
        del handle, sandbox_path
        if content == b"":
            raise OSError("cleanup write failed")

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> _MinimalExecHandle:
        del handle, request
        return _MinimalExecHandle(ExecResult(0, b'{"type":"result","summary":"done"}\n', b""))

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        self.released.append((handle.sandbox_id, destroy))


class _MinimalAdapter:
    adapter_name = "minimal"

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        del shift
        return {}

    def build_prepare_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        del shift
        return None

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        del shift, warm_sandbox
        return ExecRequest(argv=("echo", prompt_path), cwd="/repo")

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        del shift
        return ExecRequest(argv=("kill", "1"), cwd="/repo")

    def build_drain_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        del shift
        return None


@pytest.mark.asyncio
async def test_runner_finalize_session_failure_still_destroys_sandbox_once() -> None:
    sbx = _FaultyCleanupSandbox()
    sessions = _FailingSessionStore()
    runner = AgentShiftRunner(
        sandbox=sbx,
        adapter=_MinimalAdapter(),
        sessions=sessions,
        git_pull=lambda *_: "sha-before",
        git_push=lambda *_: GitPushResult(status="clean", commit_sha="sha-before"),
    )
    shift = ShiftExecutionInput(
        instance_id="inst-1",
        shift_id="sh-fin-1",
        agent_id="ceo",
        name="CEO",
        role="CEO",
        fencing_token=1,
        adapter="acp",
        provider="openai_codex",
        model="gpt-test",
        reasoning_effort="low",
        mission="Lead",
        sandbox_image="sourdough-agent:test",
        sandbox_policy=SandboxPolicy(
            allowed_endpoints=(NetworkEndpointRule("p", "127.0.0.1", 8000, "http"),)
        ),
        repo_mount=RepoMountSpec(
            mount_path="/repo",
            agent_dir="agents/ceo",
            proxy_url="http://127.0.0.1:8000/v1/git/repo.git",
        ),
        gateway_url="http://127.0.0.1:8000",
        shift_token="tok",
        triggers=(
            ShiftTriggerEvent(
                event_id="ev-1",
                topic="board.steer",
                payload={"message": "go"},
                trust="internal",
                source="board",
            ),
        ),
        authorized_actions=(),
    )
    with pytest.raises(OSError, match="disk full"):
        await runner.run_shift(shift)
    # Even though BOTH _finalize() sessions.append AND fallback shift_end sessions.append failed,
    # original OSError is preserved and sandbox.release(destroy=True) executes exactly once.
    assert sessions.calls.count("shift_end") == 2
    assert sbx.released == [("sbx-1", True)]


def test_docker_sandbox_runtime_translates_httpx_errors_at_port_boundary() -> None:
    """DockerSandboxRuntime translates raw httpx transport/timeout errors into Port errors."""
    from sourdough.foundation.contracts.sandbox import SandboxSpec
    from sourdough.foundation.errors import ExternalTransportError
    from sourdough.runtime.sandbox.docker import DockerSandboxRuntime

    def _connect_err(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("docker proxy refused", request=req)

    def _status_err(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="daemon unavailable", request=req)

    def _timeout_err(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("docker proxy timed out", request=req)

    spec = SandboxSpec(
        instance_id="inst-1",
        agent_id="ceo",
        image="sourdough-agent:test",
        policy=SandboxPolicy(
            allowed_endpoints=(NetworkEndpointRule("p", "127.0.0.1", 8000, "http"),)
        ),
        policy_sha="sha-1",
    )

    rt_conn = DockerSandboxRuntime(
        socket_proxy_url="http://docker.test",
        client=HttpDockerClient(
            base_url="http://docker.test", transport=httpx.MockTransport(_connect_err)
        ),
    )
    with pytest.raises(ExternalTransportError, match="Docker sandbox acquire"):
        rt_conn.acquire(spec)

    rt_status = DockerSandboxRuntime(
        socket_proxy_url="http://docker.test",
        client=HttpDockerClient(
            base_url="http://docker.test", transport=httpx.MockTransport(_status_err)
        ),
    )
    with pytest.raises(ExternalTransportError, match="Docker sandbox acquire"):
        rt_status.acquire(spec)

    rt_timeout = DockerSandboxRuntime(
        socket_proxy_url="http://docker.test",
        client=HttpDockerClient(
            base_url="http://docker.test", transport=httpx.MockTransport(_timeout_err)
        ),
    )
    with pytest.raises(TimeoutError, match="Docker sandbox acquire"):
        rt_timeout.acquire(spec)


@pytest.mark.asyncio
async def test_dispatcher_settles_shift_on_httpx_connect_error(tmp_path: pathlib.Path) -> None:
    """CompanyDispatcher MUST settle shift & schedule inbox retry when runner raises httpx error."""
    from sourdough.company.dispatch.dispatcher import CompanyDispatcher, DispatcherHooks
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.contracts.execution import ShiftExecutionResult
    from sourdough.foundation.contracts.state_models import AgentRecord, InboxItemRecord
    from sourdough.runtime.proxy.tokens import ShiftTokenRegistry

    state = SqlStateStore.from_data_dir(tmp_path / "disp-db")
    tokens = ShiftTokenRegistry()
    events = FakeEventTransport()

    with state.begin_write() as uow:
        uow.agents.insert(
            AgentRecord(
                agent_id="ceo",
                name="CEO",
                agent_dir="agents/ceo",
                mission="Lead",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=1_000,
            )
        )
        uow.scheduler.enqueue_inbox_idempotent(
            InboxItemRecord(
                item_id="inb-1",
                agent_id="ceo",
                event_id="ev-1",
                topic="board.steer",
                event_payload_json='{"message":"go"}',
                priority=1,
                state="queued",
                attempt_count=0,
                next_attempt_at_ns=0,
                created_at_ns=1_000,
                updated_at_ns=1_000,
            )
        )
        uow.commit()

    class _ConnectErrorRunner:
        async def run_shift(self, shift_input: ShiftExecutionInput) -> ShiftExecutionResult:
            del shift_input
            raise httpx.ConnectError("docker socket proxy unreachable")

        async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
            del agent_id, shift_id
            return False

    try:
        disp = CompanyDispatcher(
            state=state,
            config_provider=RuntimeConfig,
            runner=_ConnectErrorRunner(),
            tokens=tokens,
            hooks=DispatcherHooks(transport=events),
        )
        outcome = await disp.dispatch_agent("ceo")
        assert outcome.dispatched is True
        assert outcome.shift_id is not None
        assert outcome.result is not None
        assert outcome.result.status == "failed"
        with state.begin_read() as ro:
            sh = ro.scheduler.get_shift(outcome.shift_id)
            assert sh is not None and sh.status == "failed"
            inbox = ro.scheduler.list_inbox_items(agent_id="ceo")
            assert len(inbox) == 1 and inbox[0].state == "queued"
    finally:
        state.close()


def test_stream_cursor_flush_recovers_from_storage_operational_error(
    tmp_path: pathlib.Path,
) -> None:
    """SqlStateStore translates OperationalError to StorageError; stream flush recovers cleanly."""
    from sourdough.company.connectors.stream_runner import (
        ConnectorStreamManager,
        StreamManagerDeps,
        StreamTarget,
    )
    from sourdough.foundation.contracts.connector import NormalizedInboundEvent
    from sourdough.foundation.contracts.state_models import ConnectorRecord

    state = SqlStateStore.from_data_dir(tmp_path / "stream-db")
    try:

        def _persist_via_readonly_conn(name: str, cursor: str, now_ns: int) -> None:
            # Force a real SQLite OperationalError (write on read-only connection) through UoW.
            with state.begin_read() as ro:
                ro.connectors.update_stream_cursor(name, stream_cursor=cursor, updated_at_ns=now_ns)

        async def _unused_target(_rec: ConnectorRecord) -> StreamTarget:
            raise NotImplementedError

        async def _unused_event(_rec: ConnectorRecord, _ev: NormalizedInboundEvent) -> bool:
            return True

        mgr = ConnectorStreamManager(
            StreamManagerDeps(
                list_connectors=list,
                resolve_stream_target=_unused_target,
                on_event=_unused_event,
                persist_cursor=_persist_via_readonly_conn,
                cursor_flush_interval_seconds=0.0,
                cursor_flush_event_threshold=1,
            )
        )
        mgr._on_cursor_observed("gh", "cursor-42")
        # Flush failed safely (StorageError caught), preserving dirty cursor for next retry.
        assert mgr._cursors["gh"] == "cursor-42"
        assert mgr._persisted_cursors.get("gh") is None
        assert mgr._dirty_events["gh"] == 1
    finally:
        state.close()


@pytest.mark.asyncio
async def test_nats_publish_failure_translated_and_dispatcher_preserves_settlement(
    tmp_path: pathlib.Path,
) -> None:
    """NatsJetStreamTransport translates nats.errors.* so lifecycle publish never skips settle."""
    from sourdough.company.dispatch.dispatcher import CompanyDispatcher, DispatcherHooks
    from sourdough.foundation.config import NatsConfig, RuntimeConfig
    from sourdough.foundation.contracts.events import EventEnvelope
    from sourdough.foundation.contracts.execution import ShiftExecutionResult
    from sourdough.foundation.contracts.state_models import AgentRecord, InboxItemRecord
    from sourdough.foundation.errors import ExternalTransportError
    from sourdough.runtime.events.nats import NatsJetStreamTransport
    from sourdough.runtime.proxy.tokens import ShiftTokenRegistry

    nats_closed = type("ConnectionClosedError", (Exception,), {"__module__": "nats.errors"})

    class _FailingJs:
        async def add_stream(self, **_kwargs: Any) -> None:
            return None

        async def publish(self, *_args: Any, **_kwargs: Any) -> object:
            raise nats_closed("nats: connection closed")

        async def pull_subscribe(self, *_args: Any, **_kwargs: Any) -> object:
            raise NotImplementedError

    class _FakeNc:
        def jetstream(self) -> _FailingJs:
            return _FailingJs()

        async def close(self) -> None:
            return None

    async def _factory(_url: str) -> _FakeNc:
        return _FakeNc()

    nats_transport = NatsJetStreamTransport(NatsConfig(), client_factory=_factory)

    # 1. Direct publish translates nats.errors.ConnectionClosedError -> ExternalTransportError.
    with pytest.raises(ExternalTransportError, match="NATS publish failed"):
        await nats_transport.publish(
            EventEnvelope(
                event_id="ev-nats-1",
                topic="shift.started",
                source="system",
                payload={"shift_id": "sh-1"},
                occurred_at_ns=1_000,
            )
        )

    # 2. Dispatcher best-effort lifecycle publish absorbs translated NATS failure and runs/settles.
    state = SqlStateStore.from_data_dir(tmp_path / "nats-disp-db")
    with state.begin_write() as uow:
        uow.agents.insert(
            AgentRecord(
                agent_id="ceo",
                name="CEO",
                agent_dir="agents/ceo",
                mission="Lead",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=1_000,
            )
        )
        uow.scheduler.enqueue_inbox_idempotent(
            InboxItemRecord(
                item_id="inb-nats-1",
                agent_id="ceo",
                event_id="ev-nats-inb-1",
                topic="board.steer",
                event_payload_json='{"message":"go"}',
                priority=1,
                state="queued",
                attempt_count=0,
                next_attempt_at_ns=0,
                created_at_ns=1_000,
                updated_at_ns=1_000,
            )
        )
        uow.commit()

    class _OkRunner:
        async def run_shift(self, shift_input: ShiftExecutionInput) -> ShiftExecutionResult:
            return ShiftExecutionResult(shift_id=shift_input.shift_id, status="succeeded")

        async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
            del agent_id, shift_id
            return False

    try:
        disp = CompanyDispatcher(
            state=state,
            config_provider=RuntimeConfig,
            runner=_OkRunner(),
            tokens=ShiftTokenRegistry(),
            hooks=DispatcherHooks(transport=nats_transport),
        )
        outcome = await disp.dispatch_agent("ceo")
        assert outcome.dispatched is True and outcome.shift_id is not None
        assert outcome.result is not None and outcome.result.status == "succeeded"
        with state.begin_read() as ro:
            sh = ro.scheduler.get_shift(outcome.shift_id)
            assert sh is not None and sh.status == "succeeded"
    finally:
        state.close()


@pytest.mark.asyncio
async def test_local_git_subprocess_failure_translated_and_approval_records_failed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LocalGitRepoStore translates CalledProcessError so approval execution finalizes cleanly."""
    import subprocess

    from sourdough.company.governance.approval_models import (
        ApprovalRequestInput,
        ApprovalServiceHooks,
    )
    from sourdough.company.governance.approvals import ApprovalService
    from sourdough.company.governance.policy_service import PolicyService
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.errors import ExternalTransportError
    from sourdough.runtime.repos.local_git import LocalGitRepoStore

    repo = LocalGitRepoStore(tmp_path / "broken-repo.git")

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.CalledProcessError(128, ["git", "init"], stderr=b"fatal: disk error")

    monkeypatch.setattr(subprocess, "run", _boom)

    # 1. LocalGitRepoStore._git translates CalledProcessError -> ExternalTransportError.
    with pytest.raises(ExternalTransportError, match="Git operation failed"):
        repo.ensure_repo()

    # 2. ApprovalService.decide_approval records terminal 'failed' when local git fails.
    state = SqlStateStore.from_data_dir(tmp_path / "approval-git-db")
    try:

        async def _hire_executor(
            _action: str, _payload: Mapping[str, object], _requester: str, _approver: str
        ) -> dict[str, object]:
            repo.ensure_repo()
            return {"ok": True}

        approvals = ApprovalService(
            state=state,
            policies=PolicyService(state=state, config_provider=RuntimeConfig),
            hooks=ApprovalServiceHooks(local_executor=_hire_executor),
        )
        created, _ = await approvals.request_approval(
            ApprovalRequestInput(
                requester_id="agent:ceo",
                action="agent.hire",
                resource="agent:eng",
                args={
                    "agent_id": "eng",
                    "name": "Eng",
                    "mission": "Build",
                    "execution_profile_ref": "default",
                },
            )
        )
        decided = await approvals.decide_approval(
            created.approval_id, decision="approve", actor_id="board:owner"
        )
        assert decided.record.status == "failed"
        assert decided.execution_error is not None
        assert "Git operation failed" in decided.execution_error
        with state.begin_read() as ro:
            saved = ro.approvals.get(created.approval_id)
            assert saved is not None and saved.status == "failed"
            assert saved.executed_at_ns is not None
    finally:
        state.close()

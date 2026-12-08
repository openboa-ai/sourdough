"""Unit & connected tests for HttpDockerClient, SSE LLM proxy, and ControlPlaneOrchestrator."""

from __future__ import annotations

import asyncio
import pathlib
import struct
import threading
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company import (
    BootstrapDeps,
    BootstrapRequest,
    CreateWorkInput,
    load_template_bundle,
    run_bootstrap,
)
from sourdough.foundation.contracts.proxy import ShiftPrincipal, UsageRecordInput
from sourdough.foundation.contracts.sandbox import (
    ExecHandle,
    ExecRequest,
    ExecResult,
    SandboxHandle,
)
from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.runtime.proxy.llm import LlmProxyService, ProviderEndpoint
from sourdough.runtime.proxy.llm_codec import (
    extract_tokens,
    normalize_upstream_body,
    parse_credential_headers,
)
from sourdough.runtime.proxy.server import SandboxProxyDeps, create_sandbox_proxy_app
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry
from sourdough.runtime.sandbox.docker_http import demux_docker_stream
from sourdough.server import build_control_plane


def _pack_frame(stream_type: int, payload: bytes) -> bytes:
    return bytes([stream_type, 0, 0, 0]) + struct.pack(">I", len(payload)) + payload


def test_demux_docker_stream_separates_stdout_and_stderr() -> None:
    raw = _pack_frame(1, b"hello ") + _pack_frame(2, b"warn!") + _pack_frame(1, b"world")
    out, err = demux_docker_stream(raw)
    assert out == b"hello world"
    assert err == b"warn!"
    assert demux_docker_stream(b"plain-unframed") == (b"plain-unframed", b"")


def test_llm_proxy_oauth_json_headers_nested_usage_and_store_false() -> None:
    ep = ProviderEndpoint(
        provider="openai_codex",
        upstream_base_url="https://chatgpt.com/backend-api/codex",
        secret_ref="file:openai_codex_oauth",
        billing_mode="subscription",
    )
    oauth_secret = (
        '{"auth_mode":"chatgpt","tokens":{"access_token":"tok-abc","account_id":"acct-123"}}'
    )
    headers = parse_credential_headers(ep, oauth_secret)
    assert headers["Authorization"] == "Bearer tok-abc"
    assert headers["ChatGPT-Account-Id"] == "acct-123"

    normalized = normalize_upstream_body(ep, b'{"model":"gpt-6-luna","stream":true}')
    assert b'"store": false' in normalized

    model, in_t, out_t, cached_t, reason_t = extract_tokens(
        {
            "response": {
                "model": "gpt-6-luna",
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 80,
                    "input_tokens_details": {"cached_tokens": 200},
                    "output_tokens_details": {"reasoning_tokens": 12},
                },
            }
        }
    )
    assert (model, in_t, out_t, cached_t, reason_t) == ("gpt-6-luna", 500, 80, 200, 12)


class _StaticSecrets:
    store_name = "test"

    def has_secret(self, secret_ref: str) -> bool:
        return True

    def resolve_secret(self, secret_ref: str) -> MaskedSecret:
        return MaskedSecret("sk-test-secret-0000")

    def put_secret(self, name: str, value: str) -> str:
        return f"env:{name}"

    def delete_secret(self, name: str) -> bool:
        return False

    def list_secret_names(self) -> tuple[str, ...]:
        return ()


class _NoopDispatcher:
    async def list_actions(self, actor_id: str, **kwargs: Any) -> tuple[Any, ...]:
        return ()

    async def describe_action(self, actor_id: str, action: str) -> Any:
        raise AssertionError(action)

    async def call_action(self, request: Any) -> Any:
        raise AssertionError(request)


def test_llm_proxy_dynamic_endpoint_and_sse_usage_extraction() -> None:
    recorded: list[UsageRecordInput] = []

    class _Sink:
        def record_shift_usage(self, record: UsageRecordInput) -> None:
            recorded.append(record)

    sse_payload = (
        b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
        b'data: {"type":"response.completed","response":{"model":"gpt-6-luna",'
        b'"usage":{"input_tokens":120,"output_tokens":45,"cache_read_input_tokens":10}}}\n\n'
        b"data: [DONE]\n\n"
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer sk-test-secret-0000"
        return httpx.Response(
            200, content=sse_payload, headers={"content-type": "text/event-stream"}
        )

    tokens = ShiftTokenRegistry()
    tok = tokens.mint(
        ShiftPrincipal(
            instance_id="inst-a",
            agent_id="ceo",
            shift_id="sh-sse-1",
            fencing_token=1,
            expires_at_ns=10**20,
            repo_access="rw",
            agent_dir="agents/ceo",
        )
    )
    llm_proxy = LlmProxyService(
        endpoints={},
        secret_store=_StaticSecrets(),
        usage_sink=_Sink(),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
        endpoint_resolver=lambda prov: (
            ProviderEndpoint(
                provider=prov,
                upstream_base_url="https://api.openai.com",
                secret_ref="env:OPENAI_API_KEY",
                billing_mode="api_usage",
            )
            if prov == "openai_codex"
            else None
        ),
    )

    app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=_NoopDispatcher(),
            bare_repo_path=pathlib.Path("/tmp/unused"),
            repo_write_lock=threading.Lock(),
            llm_proxy=llm_proxy,
        )
    )
    client = TestClient(app)
    resp = client.post(
        "/v1/llm/openai_codex/v1/responses",
        headers={"Authorization": f"Bearer {tok}"},
        json={"model": "gpt-6-luna", "input": "ping"},
    )
    assert resp.status_code == 200
    flushed = llm_proxy.flush_shift_usage("sh-sse-1")
    assert len(flushed) == 1
    assert flushed[0].model == "gpt-6-luna"
    assert flushed[0].input_tokens == 120
    assert flushed[0].output_tokens == 45
    assert flushed[0].cached_tokens == 10
    assert len(recorded) == 1


class _StaticExecHandle:
    def __init__(self, result: ExecResult) -> None:
        self.exec_id = "static-exec"
        self._result = result

    def kill(self) -> None:
        return

    def wait(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float | None = None,
    ) -> ExecResult:
        del cancel_event, timeout_seconds
        return self._result


class _StubAcpSandbox:
    runtime_name = "fake-acp"

    def __init__(self, base_dir: pathlib.Path, executed_prompts: list[str]) -> None:
        self._inner = FakeSandboxRuntime(base_dir)
        self._executed_prompts = executed_prompts

    def capabilities(self) -> Any:
        return self._inner.capabilities()

    def is_available(self) -> tuple[bool, str | None]:
        return self._inner.is_available()

    def reconcile_instance(self, instance_id: str) -> Any:
        return self._inner.reconcile_instance(instance_id)

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> list[str]:
        return self._inner.reconcile_orphans(
            instance_id=instance_id, active_run_token=active_run_token
        )

    def acquire(self, spec: Any) -> SandboxHandle:
        return self._inner.acquire(spec)

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None:
        self._inner.write_file(handle, sandbox_path, content)

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> ExecHandle:
        self._inner.exec_history.append(request)
        if request.argv and request.argv[0] == "acpx" and "prompt" in request.argv:
            entry = self._inner._sandboxes[handle.sandbox_id]
            prompt_text = (entry.root_dir / "tmp" / "shift_prompt.md").read_text(encoding="utf-8")
            self._executed_prompts.append(prompt_text)
            return _StaticExecHandle(ExecResult(exit_code=0, stdout=b'{"ok": true}\n', stderr=b""))
        return _StaticExecHandle(ExecResult(exit_code=0, stdout=b"deadbeef\n", stderr=b""))

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        self._inner.release(handle, destroy=destroy)


@pytest.mark.asyncio
async def test_control_plane_orchestrator_routes_message_and_dispatches_shift(
    tmp_path: pathlib.Path,
) -> None:
    executed_prompts: list[str] = []
    fake_sbx = _StubAcpSandbox(tmp_path / "sbx", executed_prompts)
    runtime = build_control_plane(tmp_path / "data", sandbox_override=fake_sbx)
    templates_dir = pathlib.Path(__file__).resolve().parents[2] / "templates" / "founding"
    spec, repo_files = load_template_bundle(templates_dir)
    await run_bootstrap(
        BootstrapDeps(
            state=runtime.state,
            repo=runtime.repo,
            policies=runtime.policies,
            agents=runtime.agents,
            work_board=runtime.work_board,
            timers=runtime.timer_scheduler,
            audit=runtime.audit,
        ),
        BootstrapRequest(template_spec=spec, repo_files=repo_files, actor_id="board:owner"),
    )

    stop_event = asyncio.Event()
    loop_task = asyncio.create_task(runtime.orchestrator.run(stop_event))
    try:
        # Assign work item to ceo -> EventTransport -> EventRouter -> Inbox -> Shift!
        await runtime.work_board.create_item(
            CreateWorkInput(
                title="Please review Q1 operations",
                description="Review Q1 operations and post executive summary.",
                created_by="board:owner",
                assignee_id="ceo",
            )
        )
        for _ in range(40):
            if executed_prompts:
                break
            await asyncio.sleep(0.05)
    finally:
        stop_event.set()
        await loop_task
        runtime.state.close()

    assert len(executed_prompts) == 1
    assert "Please review Q1 operations" in executed_prompts[0]
    layer1_files = [
        content.decode("utf-8", errors="ignore")
        for entry in fake_sbx._inner._sandboxes.values()
        for path, content in entry.written_files.items()
        if path.endswith("AGENTS.md")
    ]
    assert layer1_files
    assert "work.create" in layer1_files[0]
    assert "ledger.post" not in layer1_files[0]

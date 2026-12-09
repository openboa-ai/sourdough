"""Unit tests for Dual-Listener Proxy (:8000 vs :8080), ShiftTokenRegistry, and LLM Proxy."""

from __future__ import annotations

import pathlib
import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from sourdough.foundation.contracts.admin import (
    ConfigPatchResponseDto,
    ConfigResponseDto,
    HealthStatusDto,
    SystemStatusDto,
)
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionCallResult,
    ActionDescriptor,
    AdminSseEvent,
    PauseState,
    ShiftPrincipal,
    UsageRecordInput,
)
from sourdough.foundation.errors import NotFoundError, VersionConflictError
from sourdough.runtime.proxy import (
    AdminIngressDeps,
    LlmProxyService,
    ProviderEndpoint,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    create_admin_ingress_app,
    create_sandbox_proxy_app,
)
from sourdough.runtime.repos import LocalGitRepoStore
from sourdough.runtime.secrets import EnvSecretStore


class _FakeClock:
    def __init__(self, now_ns: int = 1_000_000) -> None:
        self.current = now_ns

    def now_ns(self) -> int:
        return self.current


class _StubDispatcher:
    async def list_actions(
        self, actor_id: str, *, query: str | None = None, namespace: str | None = None
    ) -> Sequence[ActionDescriptor]:
        return (
            ActionDescriptor(
                name="work.list",
                namespace="work",
                summary="List work items.",
                input_schema={"type": "object"},
            ),
        )

    async def describe_action(self, actor_id: str, action: str) -> ActionDescriptor:
        if action == "work.list":
            return ActionDescriptor(
                name="work.list",
                namespace="work",
                summary="List work items.",
                input_schema={"type": "object"},
            )
        raise NotFoundError(f"Unknown action '{action}'.", hint="Did you mean 'work.list'?")

    async def call_action(self, request: ActionCallRequest) -> ActionCallResult:
        if request.action == "work.list":
            return ActionCallResult(
                action="work.list", data={"actor": request.actor_id, "items": []}
            )
        raise NotFoundError(f"Unknown action '{request.action}'.")


class _StubPause:
    def __init__(self, paused: bool = False) -> None:
        self.paused = paused

    def is_paused(
        self, *, agent_id: str | None = None, connector_name: str | None = None
    ) -> PauseState | None:
        if self.paused:
            return PauseState(
                scope="company:all", reason="drill", engaged_by="board:owner", engaged_at_ns=1
            )
        return None


class _StubAdmin:
    async def health(self) -> HealthStatusDto:
        return HealthStatusDto(ok=True, service="sourdough-server")

    async def status(self) -> SystemStatusDto:
        return SystemStatusDto(
            instance_id="inst-a",
            agent_count=0,
            active_pauses=(),
            repo_backend="local_git",
            repo_available=True,
            repo_error=None,
        )

    async def get_config(self) -> ConfigResponseDto:
        return ConfigResponseDto(
            base_hash="h1", config={}, json_schema={}, env_overrides={}, backend_health={}
        )

    async def patch_config(
        self,
        patch: Mapping[str, Any],
        *,
        base_hash: str,
        replace_paths: Sequence[str] = (),
        actor_id: str = "board:owner",
        override_readiness_gate: bool = False,
        override_reason: str | None = None,
    ) -> ConfigPatchResponseDto:
        del replace_paths, actor_id, override_readiness_gate, override_reason
        if base_hash != "h1":
            raise VersionConflictError("Stale base_hash.")
        return ConfigPatchResponseDto(base_hash="h2", config=dict(patch), env_overrides={})

    async def fetch_connector_view(
        self, connector_name: str, view_id: str, *, params: Mapping[str, Any], refresh: bool = False
    ) -> Mapping[str, Any]:
        del connector_name, params, refresh
        return {"view_id": view_id, "layout": "metrics", "data": {"items": []}}

    async def stream_events(
        self, *, last_event_id: str | None = None
    ) -> AsyncIterator[AdminSseEvent]:
        del last_event_id
        yield AdminSseEvent(event_id="ev-1", event_type="work.updated", data={"work_id": "W-1"})


def test_shift_token_registry_digest_only_instant_revoke_and_expiry() -> None:
    clk = _FakeClock(100)
    reg = ShiftTokenRegistry(clock=clk)
    principal = ShiftPrincipal("inst-a", "ceo", "sh-1", 1, expires_at_ns=500)
    raw = reg.mint(principal)
    assert len(raw) >= 32
    assert reg.verify(raw).agent_id == "ceo"
    assert reg.revoke_shift("sh-1") is True
    assert reg.active_count == 0
    with pytest.raises(Exception, match="Invalid or revoked"):
        reg.verify(raw)

    raw2 = reg.mint(principal)
    clk.current = 500
    with pytest.raises(Exception, match="expired"):
        reg.verify(raw2)


def test_dual_listener_isolation_actions_pause_and_rfc9457(tmp_path: pathlib.Path) -> None:
    tokens = ShiftTokenRegistry(clock=_FakeClock(100))
    pause = _StubPause(paused=False)
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    repo.ensure_repo()

    sandbox_app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=_StubDispatcher(),
            bare_repo_path=repo.bare_repo_path,
            repo_write_lock=threading.Lock(),
            pause_guard=pause,
        )
    )
    admin_app = create_admin_ingress_app(
        AdminIngressDeps(admin=_StubAdmin(), dispatcher=_StubDispatcher())
    )

    s_client = TestClient(sandbox_app)
    a_client = TestClient(admin_app)

    # :8000 MUST NOT expose :8080 admin or webhook routes (REQ-EXE-01).
    assert s_client.get("/v1/admin/status").status_code == 404
    assert s_client.post("/v1/webhooks/billing").status_code == 404

    # :8000 requires valid Bearer ShiftToken.
    assert s_client.get("/v1/actions").status_code == 401
    tok = tokens.mint(ShiftPrincipal("inst-a", "ceo", "sh-1", 1, expires_at_ns=10_000))
    headers = {"Authorization": f"Bearer {tok}"}

    res_list = s_client.get("/v1/actions", headers=headers)
    assert res_list.status_code == 200
    assert res_list.json()["data"]["actions"][0]["name"] == "work.list"

    res_call = s_client.post("/v1/actions/call", headers=headers, json={"action": "work.list"})
    assert res_call.status_code == 200
    assert res_call.json()["data"]["actor"] == "agent:ceo"

    # Engaging Operational Pause blocks :8000 immediately (503 paused).
    pause.paused = True
    res_paused = s_client.post("/v1/actions/call", headers=headers, json={"action": "work.list"})
    assert res_paused.status_code == 503
    assert res_paused.json()["error"]["code"] == "paused"

    # :8080 returns RFC 9457 application/problem+json on stale config patch + SSE stream.
    bad_patch = a_client.patch("/v1/admin/config", json={"base_hash": "stale", "patch": {}})
    assert bad_patch.status_code == 409
    assert bad_patch.headers["content-type"].startswith("application/problem+json")
    assert bad_patch.json()["code"] == "version_conflict"

    sse = a_client.get("/v1/admin/events/stream")
    assert sse.status_code == 200
    assert "event: work.updated" in sse.text

    # :8000 Git Smart HTTP serves info/refs for authenticated ShiftToken and blocks ro writes.
    pause.paused = False
    refs = s_client.get("/v1/git/repo.git/info/refs?service=git-upload-pack", headers=headers)
    assert refs.status_code == 200
    assert b"git-upload-pack" in refs.content

    ro_tok = tokens.mint(
        ShiftPrincipal("inst-a", "ceo", "sh-ro", 2, expires_at_ns=10_000, repo_access="ro")
    )
    ro_push = s_client.post(
        "/v1/git/repo.git/git-receive-pack",
        headers={"Authorization": f"Bearer {ro_tok}"},
        content=b"",
    )
    assert ro_push.status_code == 403


def test_llm_proxy_header_normalization_oauth_refresh_and_usage_flush(
    tmp_path: pathlib.Path,
) -> None:
    secrets = EnvSecretStore(prefix="LLM_TEST_", environ={})
    ref = secrets.put_secret("claude_key", "initial-secret")
    recorded: list[UsageRecordInput] = []

    class _Sink:
        def record_shift_usage(self, usage: UsageRecordInput) -> None:
            recorded.append(usage)

    seen_headers: list[str] = []
    calls = {"n": 0}

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_headers.append(req.headers.get("x-api-key", ""))
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(
            200,
            json={"model": "claude-test", "usage": {"input_tokens": 120, "output_tokens": 30}},
        )

    async def _refresh(provider: str) -> str:
        return "refreshed-secret"

    llm = LlmProxyService(
        endpoints={
            "anthropic_claude": ProviderEndpoint(
                provider="anthropic_claude",
                upstream_base_url="https://api.anthropic.test",
                secret_ref=ref,
                auth_header="x-api-key",
                auth_prefix="",
                billing_mode="api_usage",
            )
        },
        secret_store=secrets,
        usage_sink=_Sink(),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
        oauth_refresher=_refresh,
    )
    tokens = ShiftTokenRegistry(clock=_FakeClock(100))
    tok = tokens.mint(ShiftPrincipal("inst-a", "ceo", "sh-llm", 1, expires_at_ns=10_000))
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=_StubDispatcher(),
            bare_repo_path=repo.bare_repo_path,
            repo_write_lock=threading.Lock(),
            llm_proxy=llm,
        )
    )
    client = TestClient(app)
    resp = client.post(
        "/v1/llm/anthropic_claude/v1/messages",
        headers={"Authorization": f"Bearer {tok}"},
        json={"model": "claude-test"},
    )
    assert resp.status_code == 200
    assert seen_headers == ["initial-secret", "refreshed-secret"]

    flushed = llm.flush_shift_usage("sh-llm")
    assert len(flushed) == 1
    assert flushed[0].input_tokens == 120
    assert flushed[0].output_tokens == 30
    assert len(recorded) == 1

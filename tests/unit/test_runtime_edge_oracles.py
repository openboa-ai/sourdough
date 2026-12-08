"""Focused Wave 3 audit regression & oracle tests (REQ-REF-09..12)."""

from __future__ import annotations

import asyncio
import gzip
import json
import pathlib
import struct
from collections.abc import AsyncIterator, Sequence
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport

from sourdough.company.admin.overview import AdminEventHub
from sourdough.company.dispatch.context_vm import SessionLifecycleTracker
from sourdough.company.work.board import (
    CreateWorkInput,
    UpdateWorkInput,
    WorkBoardHooks,
    WorkBoardService,
)
from sourdough.company.work.publish import PublishCoordinator, PublishFlowInput
from sourdough.foundation.config import ExecutionProfileConfig, NatsConfig, RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.execution import ShiftExecutionResult
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    EventSubscriptionRecord,
    WorkItemRecord,
    WorkRelationRecord,
)
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError
from sourdough.foundation.storage.engine import SqlStateStore
from sourdough.foundation.storage.event_stream import serialize_envelope
from sourdough.foundation.storage.stores_scheduler import SqlSchedulerStore
from sourdough.runtime.events.nats import NatsJetStreamTransport
from sourdough.runtime.proxy.admin import AdminIngressDeps, handle_sse_stream
from sourdough.runtime.proxy.body import build_problem_exception_handlers, read_bounded_body
from sourdough.runtime.proxy.llm import (
    LlmProxyService,
    ProviderEndpoint,
    _BoundedUsageCapture,
    _StreamRequest,
)
from sourdough.runtime.proxy.llm_codec import extract_tokens_from_body
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.runtime.sandbox.docker_exec import demux_docker_stream
from sourdough.runtime.secrets.env import EnvSecretStore


def test_wave3_rfc9457_405_500_and_chunked_body_caps() -> None:
    """REQ-REF-09: 405 & unhandled 500 return application/problem+json; streaming body cap works."""

    async def _boom(_req: Request) -> JSONResponse:
        raise RuntimeError("secret-internal-trace")

    async def _echo(req: Request) -> JSONResponse:
        raw = await read_bounded_body(req, max_bytes=64, label="Payload")
        return JSONResponse({"len": len(raw)})

    app = Starlette(
        routes=[
            Route("/boom", _boom, methods=["GET"]),
            Route("/echo", _echo, methods=["POST"]),
        ],
        exception_handlers=build_problem_exception_handlers(),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        r405 = client.post("/boom")
        assert r405.status_code == 405
        assert "application/problem+json" in r405.headers.get("content-type", "")

        r500 = client.get("/boom")
        assert r500.status_code == 500
        assert "application/problem+json" in r500.headers.get("content-type", "")
        assert "secret-internal-trace" not in r500.text
        assert r500.json()["code"] == "internal_error"

        r_neg = client.post("/echo", headers={"Content-Length": "-5"}, content=b"")
        assert r_neg.status_code == 422
        assert "Invalid Content-Length" in r_neg.json()["detail"]

        def _chunks() -> Any:
            yield b"a" * 40
            yield b"b" * 40

        r_chunked = client.post("/echo", content=_chunks())
        assert r_chunked.status_code == 422


async def test_wave3_http_sse_max_subscribers_returns_409() -> None:
    """REQ-REF-12: GET /v1/admin/events/stream returns 409 problem+json when at subscriber cap."""
    hub = AdminEventHub(FakeEventTransport(), max_subscribers=1)
    held = hub.subscribe()

    class _FakeAdmin:
        def stream_events(self, *, last_event_id: str | None = None) -> AsyncIterator[Any]:
            return hub.subscribe(last_event_id=last_event_id)

    deps = AdminIngressDeps(admin=_FakeAdmin(), dispatcher=object())  # type: ignore[arg-type]

    async def _sse(request: Request) -> Any:
        return await handle_sse_stream(request, deps)

    app = Starlette(
        routes=[Route("/v1/admin/events/stream", _sse, methods=["GET"])],
        exception_handlers=build_problem_exception_handlers(),
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as cli:
            res = await cli.get("/v1/admin/events/stream")
        assert res.status_code == 409
        assert "application/problem+json" in res.headers.get("content-type", "")
        # Closing an unstarted subscription MUST release its reserved subscriber slot.
        await held.aclose()
        second = hub.subscribe()
        await second.aclose()
    finally:
        await hub.stop()


async def test_wave3_llm_capture_midrange_and_send_error_cleanup() -> None:
    """REQ-REF-09: _BoundedUsageCapture preserves 64-576KiB intact & send() errors close client."""
    body = json.dumps({"model": "gpt-test", "pad": "x" * 70_000, "usage": {"input_tokens": 9}})
    raw = body.encode("utf-8")
    cap = _BoundedUsageCapture()
    cap.feed(raw)
    snap = cap.snapshot()
    assert snap == raw
    parsed1 = extract_tokens_from_body(snap)
    assert parsed1 is not None
    model, inp, _out, _cached, _reas = parsed1
    assert model == "gpt-test" and inp == 9

    pad_line = b"data: " + (b"a" * 65_510) + b"\n"
    usage_line = b'data: {"model":"gpt-sse","usage":{"input_tokens":12,"output_tokens":34}}\n'
    cap2 = _BoundedUsageCapture()
    cap2.feed(pad_line + usage_line)
    parsed2 = extract_tokens_from_body(cap2.snapshot())
    assert parsed2 is not None
    m2, i2, o2, _, _ = parsed2
    assert (m2, i2, o2) == ("gpt-sse", 12, 34)

    ep = ProviderEndpoint(
        provider="openai_codex",
        upstream_base_url="https://api.example.test/v1",
        secret_ref="env:OPENAI_KEY",
    )
    svc = LlmProxyService(endpoints={"openai_codex": ep}, secret_store=EnvSecretStore(environ={}))
    fake_client = AsyncMock()
    fake_client.build_request = lambda *a, **kw: object()
    fake_client.send = AsyncMock(side_effect=RuntimeError("upstream dial failed"))
    fake_client.aclose = AsyncMock()
    with (
        patch("sourdough.runtime.proxy.llm.httpx.AsyncClient", return_value=fake_client),
        pytest.raises(RuntimeError, match="upstream dial failed"),
    ):
        await svc._stream_live_response(
            _StreamRequest("POST", "https://api.example.test/v1/r", {}, b"{}", "ceo", "sh-1", ep)
        )
    fake_client.aclose.assert_awaited_once()

    # Non-streaming _send strips content-encoding after aiter_bytes() decompresses gzip.
    gz_payload = gzip.compress(b'{"model":"gpt-gz","ok":true}')
    gz_transport = httpx.MockTransport(
        lambda _r: httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=gz_payload)
    )
    async with httpx.AsyncClient(transport=gz_transport) as gz_cli:
        svc_gz = LlmProxyService(
            endpoints={"openai_codex": ep},
            secret_store=EnvSecretStore(environ={}),
            http_client=gz_cli,
        )
        rebuilt = await svc_gz._send("POST", "https://api.example.test/v1/r", {}, b"{}")
    assert rebuilt.content == b'{"model":"gpt-gz","ok":true}'
    assert "content-encoding" not in {k.lower() for k in rebuilt.headers}


def test_wave3_docker_demux_truncated_frame_strips_header() -> None:
    """REQ-REF-09: Truncated Docker frames strip the 8-byte header and route stderr properly."""
    frame_out = struct.pack(">BxxxI", 1, 5) + b"hello"
    trunc_err = struct.pack(">BxxxI", 2, 100) + b"err123"
    out, err = demux_docker_stream(frame_out + trunc_err)
    assert out == b"hello"
    assert err == b"err123"


async def test_wave3_publish_cas_retry_and_uow_begin_deferred(tmp_path: pathlib.Path) -> None:
    """REQ-REF-10: PublishCoordinator retries CAS version conflict & SQLite reads BEGIN DEFERRED."""
    state = SqlStateStore.from_data_dir(tmp_path / "pdb")
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    repo.ensure_repo()
    try:
        seen_sql: list[str] = []
        orig_connect = state._read_engine.connect

        class _ConnWrap:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def exec_driver_sql(self, sql: str, *a: Any, **kw: Any) -> Any:
                seen_sql.append(sql)
                return self._inner.exec_driver_sql(sql, *a, **kw)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        with (
            patch.object(
                state._read_engine, "connect", side_effect=lambda: _ConnWrap(orig_connect())
            ),
            state.begin_read() as ro,
        ):
            ro.agents.list()
        assert "BEGIN DEFERRED" in seen_sql

        with state.begin_write() as uow:
            uow.agents.insert(
                AgentRecord(
                    agent_id="ceo",
                    name="CEO",
                    role="Lead",
                    avatar_type="cat",
                    avatar_color="amber",
                    agent_dir="agents/ceo",
                    mission="lead",
                    adapter="acp",
                    provider="openai_codex",
                    execution_profile_ref="default",
                    fencing_token=1,
                    status="active",
                    created_at_ns=1,
                )
            )
            uow.commit()
        wb = WorkBoardService(
            state=state,
            transport=FakeEventTransport(),
            hooks=WorkBoardHooks(repo=repo),
        )
        item, _ = await wb.create_item(
            CreateWorkInput(
                title="Deliver report",
                created_by="board:owner",
                assignee_id="ceo",
            )
        )
        await wb.update_item(
            UpdateWorkInput(
                work_id=item.work_id,
                expected_version=item.version,
                actor_id="board:owner",
                description="concurrent edit",
            )
        )
        coord = PublishCoordinator(
            state=state,
            config_provider=RuntimeConfig,
            repo=repo,
            work_board=wb,
        )
        req = PublishFlowInput(
            mode="merge",
            branch="work/ceo/demo",
            actor_id="board:owner",
            work_id=item.work_id,
            complete_work=True,
            expected_work_version=item.version,
        )
        completed, _ = await coord._complete_merged_work(req, item, commit_sha="abc1234")
        assert completed.status == "done"
        assert "commit:abc1234" in json.loads(completed.links_json)
    finally:
        state.close()


def test_wave3_storage_dag_cycle_savepoint_and_pg_bool(tmp_path: pathlib.Path) -> None:
    """REQ-REF-11: Cycle/DAG bounds, AgentStore savepoint recovery & PG boolean binding."""
    state = SqlStateStore.from_data_dir(tmp_path / "dag")
    try:
        with state.begin_write() as uow:
            a1 = AgentRecord(
                agent_id="ceo",
                name="CEO",
                role="Lead",
                avatar_type="cat",
                avatar_color="amber",
                agent_dir="agents/ceo",
                mission="lead",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=1,
            )
            uow.agents.insert(a1)
            with pytest.raises(ValidationFailedError):
                uow.agents.insert(a1)
            assert uow.agents.get("ceo") is not None

            for wid in ("w-a", "w-b"):
                uow.collab.create_work_item(
                    WorkItemRecord(
                        work_id=wid,
                        kind="work",
                        parent_id=None,
                        title=wid,
                        description="",
                        priority=2,
                        status="open",
                        assignee_id="ceo",
                        reviewer_id=None,
                        created_by="board:owner",
                        links_json="[]",
                        version=1,
                        created_at_ns=1,
                        updated_at_ns=1,
                    )
                )
            uow.collab.add_relation(WorkRelationRecord("w-a", "w-b", "blocks", "board:owner", 1))
            with pytest.raises(PreconditionFailedError, match="Relation cycle"):
                uow.collab.add_relation(
                    WorkRelationRecord("w-b", "w-a", "blocks", "board:owner", 2)
                )
            uow.commit()
    finally:
        state.close()

    captured: list[Any] = []

    class _PgConn:
        dialect = type("D", (), {"name": "postgresql"})()

        def execute(self, stmt: Any) -> Any:
            captured.append(stmt)
            return type(
                "R",
                (),
                {
                    "scalar_one_or_none": lambda self: None,
                    "mappings": lambda self: type("M", (), {"first": lambda self: None})(),
                },
            )()

    sched = SqlSchedulerStore(_PgConn())  # type: ignore[arg-type]
    sched.upsert_subscription(
        EventSubscriptionRecord(
            subscription_id="sub-1",
            agent_id="ceo",
            label="work",
            topic_pattern="work.*",
            enabled=True,
            assigned_by="board:owner",
            created_at_ns=1,
            updated_at_ns=1,
        )
    )
    insert_stmt = captured[-1]
    params = insert_stmt.compile().params
    assert params["enabled"] is True and type(params["enabled"]) is bool


async def test_wave3_context_vm_lru_bounds_and_nats_resilience() -> None:
    """REQ-REF-12: Context VM LRU caps across mutations & NATS survives handler/idle errors."""
    tracker = SessionLifecycleTracker(max_tracked_scopes=3)
    prof = ExecutionProfileConfig(adapter="acp", provider="openai_codex", model="m")
    for i in range(6):
        tracker.record_outcome(
            agent_id="ceo",
            session_scope=f"work-w{i}",
            result=ShiftExecutionResult(shift_id=f"sh-{i}", status="failed", summary="boom"),
            profile=prof,
            agent_dir="agents/ceo",
        )
        tracker.mark_work_closed(f"w{i}")
    ceo_state = tracker._agents.get("ceo")
    assert ceo_state is not None
    assert len(ceo_state.scopes) == 3
    assert len(tracker._closed_work_scopes) == 3
    latest = ceo_state.scopes.get("work-w5")
    assert latest is not None and latest.tainted and latest.seen
    assert "work-w0" not in ceo_state.scopes

    nats_timeout = type("TimeoutError", (Exception,), {"__module__": "nats.errors"})
    env = EventEnvelope("ev-nats-1", "work.created", "test", "system")
    acked = {"n": 0}

    class _FakeMsg:
        data = serialize_envelope(env).encode("utf-8")

        async def ack(self) -> None:
            acked["n"] += 1

    calls = {"n": 0}

    class _FakeSub:
        async def fetch(self, *, batch: int, timeout: float) -> list[Any]:
            del batch, timeout
            calls["n"] += 1
            if calls["n"] == 1:
                raise nats_timeout("idle")
            if calls["n"] in (2, 3):
                return [_FakeMsg()]
            await asyncio.sleep(0.05)
            return []

    class _FakeJs:
        async def pull_subscribe(self, topic: str, durable: str) -> Any:
            del topic, durable
            return _FakeSub()

    nats_t = NatsJetStreamTransport(NatsConfig(url="nats://127.0.0.1:4222"))
    nats_t._js = _FakeJs()
    done = asyncio.Event()
    fail_once = {"v": True}

    async def _handler(batch: Sequence[EventEnvelope]) -> None:
        if fail_once["v"]:
            fail_once["v"] = False
            raise RuntimeError("transient handler crash")
        assert [e.event_id for e in batch] == ["ev-nats-1"]
        done.set()

    handle = await nats_t.pull_consume(
        consumer_name="c-nats", topic_filter=">", batch_size=5, handler=_handler
    )
    try:
        await asyncio.wait_for(done.wait(), timeout=2.0)
    finally:
        await handle.stop()
    assert acked["n"] == 1

"""Wave 3 (REQ-REF-09..12) boundary, streaming-cap, transaction-isolation & resilience tests."""

from __future__ import annotations

import ast
import asyncio
import json
import pathlib
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent.sessions import JsonlSessionStore
from sourdough.company import (
    AdminEventHub,
    CreateWorkInput,
    HealthWatchdog,
    OperationalPauseService,
    PinnedSsrfHttpClient,
    ScheduleTimerInput,
    SessionLifecycleTracker,
    SsrfPolicy,
    TimerScheduler,
    UpdateWorkInput,
    WatchdogConfig,
    WorkBoardHooks,
    WorkBoardService,
)
from sourdough.company.dispatch.wake_context import build_wake_context_md
from sourdough.company.events.router import SourceRateLimit, _SlidingSourceLimiter
from sourdough.foundation.config import ExecutionProfileConfig, GitHubRepoConfig, RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, PublishReceipt
from sourdough.foundation.contracts.execution import SessionRecord
from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    ConnectorOutboxRecord,
    ConnectorRecord,
    InboxItemRecord,
    LedgerAccountRecord,
    LedgerEntryRecord,
    LedgerTransactionRecord,
    ShiftRecord,
    UsageRecord,
    WorkEntryRecord,
    WorkRelationRecord,
)
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.foundation.storage import SqlStateStore, SqlUnitOfWork
from sourdough.foundation.storage.event_stream import SqlEventStreamStore
from sourdough.runtime.events import SqlEventTransport
from sourdough.runtime.proxy.llm import _BoundedUsageCapture
from sourdough.runtime.repos import GitHubRepoStore, LocalGitRepoStore
from sourdough.runtime.sandbox.docker_http import HttpDockerClient
from sourdough.runtime.secrets import EnvSecretStore
from sourdough.server import build_control_plane

SRC_ROOT = pathlib.Path(__file__).resolve().parents[2] / "src" / "sourdough"


class _Clock:
    def __init__(self, t: int = 100_000_000_000) -> None:
        self.t = t

    def now_ns(self) -> int:
        return self.t


async def test_wave3_ssrf_streaming_cap_and_docker_http_exec_cap() -> None:
    """REQ-REF-09: PinnedSsrfHttpClient & HttpDockerClient cap streamed bytes incrementally."""
    chunks_pulled = {"n": 0}

    class _RunawayStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(50):
                chunks_pulled["n"] += 1
                yield b"A" * 256

    client = PinnedSsrfHttpClient(
        SsrfPolicy(allowed_hosts=("api.vendor.test",), max_response_bytes=1024),
        resolver=lambda _h, _p: ["93.184.216.34"],
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=_RunawayStream())),
    )
    resp = await client.request("GET", "https://api.vendor.test/big")
    assert len(resp.body) == 1024
    assert chunks_pulled["n"] <= 5

    # HttpDockerClient caps runaway exec_start stream at max_output_bytes.
    big_payload = b"X" * 10_000
    docker_cli = HttpDockerClient(
        base_url="http://docker.test",
        max_output_bytes=2048,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=big_payload)),
    )
    raw = docker_cli.api.exec_start("exec-1", demux=False)
    assert isinstance(raw, bytes) and len(raw) == 2048


def test_wave3_llm_bounded_usage_capture_and_ingress_bounds_rfc9457(tmp_path: pathlib.Path) -> None:
    """REQ-REF-09: Bounded SSE capture, oversized body 422 & RFC 9457 404 on :8000/:8080."""
    cap = _BoundedUsageCapture()
    cap.feed(b'data: {"model":"gpt-test","usage":{"input_tokens":10}}\n')
    for _ in range(128):
        cap.feed(b"data: " + (b"x" * 16_384) + b"\n")
    cap.feed(b'data: {"model":"gpt-test","usage":{"input_tokens":10,"output_tokens":42}}\n')
    snap = cap.snapshot()
    assert len(snap) <= (64 + 512) * 1024 + 4
    assert b'"output_tokens":42' in snap

    rt = build_control_plane(tmp_path / "ing", sandbox_override=FakeSandboxRuntime(tmp_path))
    try:
        with (
            TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as admin_c,
            TestClient(rt.server.sandbox_app, base_url="http://127.0.0.1:8000") as sbx_c,
        ):
            # Unknown routes return RFC 9457 application/problem+json on both listeners.
            r404 = admin_c.get("/v1/admin/does-not-exist")
            assert r404.status_code == 404
            assert "application/problem+json" in r404.headers.get("content-type", "")
            assert r404.json()["code"] == "not_found"

            s404 = sbx_c.get("/v1/does-not-exist")
            assert s404.status_code == 404
            assert "application/problem+json" in s404.headers.get("content-type", "")

            # Oversized Content-Length rejected fail-closed with 422 before buffering.
            big_admin = admin_c.post(
                "/v1/admin/pause",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(5 * 1024 * 1024),
                },
                content=b"{}",
            )
            assert big_admin.status_code == 422

            tok = rt.tokens.mint(
                ShiftPrincipal(
                    instance_id="sourdough-main",
                    agent_id="ceo",
                    shift_id="sh-big",
                    fencing_token=1,
                    expires_at_ns=9_999_999_999_999_999_999,
                )
            )
            big_sbx = sbx_c.post(
                "/v1/actions/call",
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                    "Content-Length": str(2 * 1024 * 1024),
                },
                content=b"{}",
            )
            assert big_sbx.status_code == 422
    finally:
        rt.state.close()


def test_wave3_uow_closes_connection_when_begin_fails() -> None:
    """REQ-REF-10: SqlUnitOfWork.__enter__ closes acquired connection if BEGIN raises."""
    closed = {"v": False}

    class _FakeConn:
        def exec_driver_sql(self, sql: str) -> None:
            raise RuntimeError(f"boom on {sql}")

        def close(self) -> None:
            closed["v"] = True

    class _FakeEngine:
        dialect = type("D", (), {"name": "sqlite"})()

        def connect(self) -> Any:
            return _FakeConn()

    uow = SqlUnitOfWork(_FakeEngine(), read_only=False)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="BEGIN IMMEDIATE"):
        uow.__enter__()
    assert closed["v"] is True


async def test_wave3_zero_repo_io_inside_db_uow_and_github_write_lock(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-10: WorkBoardService & wake_context keep RepoStore outside DB transactions."""
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    repo.ensure_repo()
    depth = {"read": 0, "write": 0}
    orig_read = state.begin_read
    orig_write = state.begin_write

    class _TrackedUow:
        def __init__(self, inner: Any, kind: str) -> None:
            self._inner = inner
            self._kind = kind

        def __enter__(self) -> Any:
            depth[self._kind] += 1
            return self._inner.__enter__()

        def __exit__(self, *args: Any) -> Any:
            try:
                return self._inner.__exit__(*args)
            finally:
                depth[self._kind] -= 1

    state_any: Any = state
    state_any.begin_read = lambda: _TrackedUow(orig_read(), "read")
    state_any.begin_write = lambda: _TrackedUow(orig_write(), "write")

    class _GuardedRepo:
        def __getattr__(self, item: str) -> Any:
            return getattr(repo, item)

        def list_branches(self, *, prefix: str = "") -> Any:
            assert depth["write"] == 0, "list_branches called while holding SQLite write UoW!"
            return repo.list_branches(prefix=prefix)

        def diff(self, base: str, head: str, *, path: str = "") -> Any:
            assert depth["read"] == 0, "repo.diff called while holding SQLite read UoW!"
            return repo.diff(base, head, path=path)

    try:
        wb = WorkBoardService(
            state=state,
            transport=FakeEventTransport(),
            hooks=WorkBoardHooks(
                config_provider=RuntimeConfig,
                repo=_GuardedRepo(),
            ),
        )
        created, _ = await wb.create_item(
            CreateWorkInput(title="Deliverable", created_by="board:owner", links=("work/ceo/ok",))
        )
        # Transition to in_review triggers branch check strictly outside begin_write().
        with pytest.raises(PreconditionFailedError):
            await wb.update_item(
                UpdateWorkInput(
                    work_id=created.work_id,
                    expected_version=created.version,
                    actor_id="board:owner",
                    status="in_review",
                )
            )
        batch = (
            InboxItemRecord(
                item_id="inb-1",
                agent_id="ceo",
                event_id="ev-1",
                topic="work.assigned",
                event_payload_json=json.dumps({"work_id": created.work_id}),
                priority=1,
                state="running",
                attempt_count=1,
                next_attempt_at_ns=0,
                created_at_ns=1,
                updated_at_ns=1,
            ),
        )
        md = build_wake_context_md(state, batch, repo=_GuardedRepo())
        assert created.work_id in md

        # GitHubRepoStore exposes the exact underlying mirror repo_write_lock.
        gh = GitHubRepoStore(
            bare_mirror_path=tmp_path / "gh_mirror.git",
            config=GitHubRepoConfig(org="openboa-ai", repo="demo"),
            secret_store=EnvSecretStore(prefix="GH_", environ={}),
        )
        assert gh.repo_write_lock is gh._mirror.repo_write_lock
    finally:
        state.close()


async def test_wave3_timer_starvation_avoided_and_publish_errors_isolated(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-10: Retired/paused timers do not starve active agents; publish errors isolated."""
    state = SqlStateStore.from_data_dir(tmp_path / "tdb")
    pause = OperationalPauseService(state_path=tmp_path / "pause.json")
    clk = _Clock(1_000_000_000_000)

    class _FlakyTransport(FakeEventTransport):
        def __init__(self) -> None:
            super().__init__()
            self.fail_first = False

        async def publish(self, event: EventEnvelope) -> PublishReceipt:
            if self.fail_first:
                self.fail_first = False
                raise RuntimeError("transient broker error")
            return await super().publish(event)

    transport = _FlakyTransport()
    try:
        with state.begin_write() as uow:
            for aid, st in (
                ("retired_a", "retired"),
                ("paused_b", "active"),
                ("active_c", "active"),
            ):
                uow.agents.insert(
                    AgentRecord(
                        agent_id=aid,
                        name=aid,
                        role="Worker",
                        avatar_type="cat",
                        avatar_color="blue",
                        agent_dir=f"agents/{aid}",
                        mission="work",
                        adapter="acp",
                        provider="openai_codex",
                        execution_profile_ref="default",
                        fencing_token=1,
                        status=st,  # type: ignore[arg-type]
                        created_at_ns=1,
                    )
                )
            uow.commit()
        pause.engage("agent:paused_b", reason="hold", actor_id="board:owner")
        sched = TimerScheduler(state=state, transport=transport, pause_guard=pause, clock=clk)
        for i in range(4):
            sched.create_timer(
                ScheduleTimerInput(
                    agent_id="retired_a",
                    kind="once",
                    label=f"r-{i}",
                    actor_id="board:owner",
                    due_at_ns=clk.t - 1000 + i,
                )
            )
            sched.create_timer(
                ScheduleTimerInput(
                    agent_id="paused_b",
                    kind="once",
                    label=f"p-{i}",
                    actor_id="board:owner",
                    due_at_ns=clk.t - 500 + i,
                )
            )
        sched.create_timer(
            ScheduleTimerInput(
                agent_id="active_c",
                kind="once",
                label="live-1",
                actor_id="board:owner",
                due_at_ns=clk.t - 10,
            )
        )
        sched.create_timer(
            ScheduleTimerInput(
                agent_id="active_c",
                kind="once",
                label="live-2",
                actor_id="board:owner",
                due_at_ns=clk.t - 5,
            )
        )
        # Even with limit=2 (smaller than the 8 retired/paused due timers), active_c fires!
        transport.fail_first = True
        fired = await sched.tick(limit=2)
        assert len(fired) == 1
        assert fired[0].target_ids == ("active_c",)
    finally:
        state.close()


def test_wave3_storage_bounds_open_elicitations_stats_and_atomic_tx(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-11: SQL open-elicitation filter, JOIN stats, tx guard & idempotent inserts."""
    state = SqlStateStore.from_data_dir(tmp_path / "sdb")
    try:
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
            uow.collab.create_work_item(
                type(
                    "W",
                    (),
                    {
                        "work_id": "wrk-1",
                        "kind": "work",
                        "parent_id": None,
                        "idempotency_key": None,
                        "title": "W1",
                        "description": "",
                        "priority": 2,
                        "status": "in_progress",
                        "health": None,
                        "assignee_id": "ceo",
                        "reviewer_id": None,
                        "created_by": "board:owner",
                        "links_json": "[]",
                        "expected_outcome": "",
                        "outcome_status": "none",
                        "outcome_summary": "",
                        "outcome_review_at_ns": None,
                        "version": 1,
                        "due_at_ns": None,
                        "completed_at_ns": None,
                        "created_at_ns": 1,
                        "updated_at_ns": 1,
                    },
                )()
            )
            uow.collab.create_work_item(
                type(
                    "W2",
                    (),
                    {
                        "work_id": "wrk-2",
                        "kind": "work",
                        "parent_id": None,
                        "idempotency_key": None,
                        "title": "W2",
                        "description": "",
                        "priority": 2,
                        "status": "open",
                        "health": None,
                        "assignee_id": "ceo",
                        "reviewer_id": None,
                        "created_by": "board:owner",
                        "links_json": "[]",
                        "expected_outcome": "",
                        "outcome_status": "none",
                        "outcome_summary": "",
                        "outcome_review_at_ns": None,
                        "version": 1,
                        "due_at_ns": None,
                        "completed_at_ns": None,
                        "created_at_ns": 1,
                        "updated_at_ns": 1,
                    },
                )()
            )
            e_open, _ = uow.collab.add_work_entry(
                WorkEntryRecord(
                    entry_id=0,
                    work_id="wrk-1",
                    kind="elicitation",
                    author_id="agent:ceo",
                    body="q1",
                    meta_json=json.dumps({"target_id": "board:owner", "resolved": False}),
                    created_at_ns=10,
                )
            )
            e_closed, _ = uow.collab.add_work_entry(
                WorkEntryRecord(
                    entry_id=0,
                    work_id="wrk-1",
                    kind="elicitation",
                    author_id="agent:ceo",
                    body="q2",
                    meta_json=json.dumps({"target_id": "board:owner", "resolved": False}),
                    created_at_ns=11,
                )
            )
            uow.collab.add_work_entry(
                WorkEntryRecord(
                    entry_id=0,
                    work_id="wrk-1",
                    kind="comment",
                    author_id="board:owner",
                    body="answer",
                    reply_to_entry_id=e_closed.entry_id,
                    created_at_ns=12,
                )
            )
            uow.scheduler.insert_shift(
                ShiftRecord(
                    shift_id="sh-1",
                    agent_id="ceo",
                    fencing_token=1,
                    execution_profile_snapshot_json="{}",
                    status="succeeded",
                    started_at_ns=100,
                    finished_at_ns=200,
                    work_id="wrk-1",
                )
            )
            uow.ledger.record_usage(
                UsageRecord(
                    usage_id="u-1",
                    recorded_at_ns=150,
                    agent_id="ceo",
                    shift_id="sh-1",
                    provider="openai_codex",
                    model="m1",
                    billing_mode="api_usage",
                    request_count=1,
                    input_tokens=100,
                    output_tokens=50,
                    cached_tokens=10,
                    cost_minor=25,
                )
            )
            uow.ledger.create_account(
                LedgerAccountRecord("a-cash", "1000", "Cash", "asset", "USD", 2, "active", 1)
            )
            uow.ledger.create_account(
                LedgerAccountRecord("a-rev", "4000", "Rev", "revenue", "USD", 2, "active", 1)
            )
            uow.ledger.post_transaction(
                LedgerTransactionRecord(
                    "tx-p", "ik-p", "pending", "hold", "board:owner", "s1", "{}", 10
                ),
                (
                    LedgerEntryRecord("e1", "tx-p", "a-cash", "debit", 100, "USD"),
                    LedgerEntryRecord("e2", "tx-p", "a-rev", "credit", 100, "USD"),
                ),
            )
            uow.connectors.upsert_connector(
                ConnectorRecord(
                    connector_id="c1",
                    name="demo",
                    adapter_type="http_webhook",
                    ledger_authority="simulated",
                    config_json="{}",
                    auth_kind="none",
                    inbound_mode="none",
                    call_policy_json="{}",
                    status="active",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()

        with state.begin_write() as uow:
            open_els = uow.collab.list_open_elicitations(work_id="wrk-1")
            assert [e.entry_id for e in open_els] == [e_open.entry_id]

            stats = uow.collab.get_work_execution_stats("wrk-1")
            assert stats.shift_count == 1
            assert stats.total_input_tokens == 100
            assert stats.total_output_tokens == 50

            uow.ledger.transition_pending_transaction("tx-p", new_status="posted", at_ns=20)
            with pytest.raises(PreconditionFailedError):
                uow.ledger.transition_pending_transaction("tx-p", new_status="voided", at_ns=30)

            # ON CONFLICT DO NOTHING idempotency on work_relations, inbox & outbox.
            uow.collab.add_relation(
                WorkRelationRecord("wrk-1", "wrk-2", "relates_to", "board:owner", 1)
            )
            uow.collab.add_relation(
                WorkRelationRecord("wrk-1", "wrk-2", "relates_to", "board:owner", 2)
            )
            ob = ConnectorOutboxRecord(
                "ob-1", "ik-1", "h1", "c1", "act", "agent:ceo", "pending", 1, "{}", 1, 1
            )
            assert uow.connectors.prepare_outbox(ob).outbox_id == "ob-1"
            assert uow.connectors.prepare_outbox(ob).outbox_id == "ob-1"
            uow.commit()
    finally:
        state.close()


async def test_wave3_watchdog_limiter_and_context_vm_unlocked_io(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-12: Watchdog dedupe after publish, bounded limiter & unlocked disk hydration."""
    # 1. Watchdog only caches dedupe_key AFTER publish() succeeds.
    state = SqlStateStore.from_data_dir(tmp_path / "wdb")
    should_fail = {"v": True}

    class _ToggleTransport(FakeEventTransport):
        async def publish(self, event: EventEnvelope) -> PublishReceipt:
            if should_fail["v"]:
                raise RuntimeError("broker offline")
            return await super().publish(event)

    transport = _ToggleTransport()
    try:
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
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id="dl-1",
                    agent_id="ceo",
                    event_id="ev-dl",
                    topic="work.assigned",
                    event_payload_json="{}",
                    priority=1,
                    state="dead_letter",
                    attempt_count=5,
                    next_attempt_at_ns=0,
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()
        wd = HealthWatchdog(
            state=state, transport=transport, config=WatchdogConfig(interval_seconds=0.0)
        )
        assert await wd.check_if_due(force=True) == []
        should_fail["v"] = False
        emitted = await wd.check_if_due(force=True)
        assert len(emitted) == 1
    finally:
        state.close()

    # 2. _SlidingSourceLimiter bounds max tracked source keys.
    limiter = _SlidingSourceLimiter(SourceRateLimit(max_events_per_window=5), max_sources=3)
    for i in range(10):
        assert limiter.allow(f"connector.s{i}", 1000 + i) is True
    assert len(limiter._windows) <= 3

    # 3. SessionLifecycleTracker performs read_recent() OUTSIDE self._lock.
    lock_held_during_io = {"v": False}

    class _SpySessions:
        def append(self, agent_id: str, record: SessionRecord) -> None:
            del agent_id, record

        def read_recent(self, agent_id: str, *, limit: int = 50) -> Sequence[SessionRecord]:
            del agent_id, limit
            lock_held_during_io["v"] = tracker._lock.locked()
            return ()

        def read_shift(self, agent_id: str, shift_id: str) -> Sequence[SessionRecord]:
            del agent_id, shift_id
            return ()

    tracker = SessionLifecycleTracker(sessions=_SpySessions())
    tracker.decide(
        "ceo",
        (),
        is_consolidation=False,
        profile=ExecutionProfileConfig(adapter="acp", provider="openai_codex", model="m"),
        agent_dir="agents/ceo",
    )
    assert lock_held_during_io["v"] is False


async def test_wave3_sse_cap_corrupt_jsonl_and_sql_loop_retry(tmp_path: pathlib.Path) -> None:
    """REQ-REF-12: SSE max_subscribers ceiling, corrupt JSONL skip & SqlEventTransport retry."""
    # 4. AdminEventHub enforces max_subscribers ceiling eagerly on subscribe().
    hub = AdminEventHub(FakeEventTransport(), max_subscribers=1)
    gen1 = hub.subscribe()
    with pytest.raises(PreconditionFailedError, match="Maximum concurrent SSE subscribers"):
        hub.subscribe()
    aclose = getattr(gen1, "aclose", None)
    if callable(aclose):
        await aclose()
    await hub.stop()

    # 5. JsonlSessionStore skips crash-truncated trailing JSONL line cleanly.
    store = JsonlSessionStore(tmp_path / "sess")
    store.append("ceo", SessionRecord("sh-ok", "ceo", 10, "shift_start", {"a": 1}))
    sfile = tmp_path / "sess" / "state" / "agents" / "ceo" / "sessions" / "sh-ok.jsonl"
    with sfile.open("ab") as fh:
        fh.write(b'{"shift_id":"sh-ok","broken":')
    recs = store.read_shift("ceo", "sh-ok")
    assert len(recs) == 1 and recs[0].kind == "shift_start"

    # 6. SqlEventTransport pull_consume survives handler failure and retries cleanly.
    sql_ev = SqlEventTransport(
        SqlEventStreamStore.from_data_dir(tmp_path / "ev"), poll_interval_seconds=0.02
    )
    seen: list[str] = []
    flaky = {"fail": True}
    done = asyncio.Event()

    async def _handler(batch: Sequence[EventEnvelope]) -> None:
        if flaky["fail"]:
            flaky["fail"] = False
            raise RuntimeError("transient handler crash")
        seen.extend(e.event_id for e in batch)
        done.set()

    try:
        await sql_ev.publish(EventEnvelope("ev-retry-1", "work.created", "test", "system"))
        handle = await sql_ev.pull_consume(
            consumer_name="c1", topic_filter=">", batch_size=5, handler=_handler
        )
        try:
            await asyncio.wait_for(done.wait(), timeout=2.0)
        finally:
            await handle.stop()
        assert seen == ["ev-retry-1"]
    finally:
        sql_ev.close()


def test_wave3_all_subprocess_calls_specify_timeout() -> None:
    """REQ-REF-12: Every subprocess.run/check_output call in src/sourdough/ MUST set timeout=."""
    missing: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
                and func.attr in {"run", "check_output", "check_call"}
                and not any(kw.arg == "timeout" for kw in node.keywords)
            ):
                rel = path.relative_to(SRC_ROOT).as_posix()
                missing.append(f"{rel}:{node.lineno} subprocess.{func.attr}() missing timeout=")
    assert not missing, "\n".join(missing)

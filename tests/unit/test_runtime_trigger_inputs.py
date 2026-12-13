"""Exercise event delivery across real runner and supervisor transitions."""

from __future__ import annotations

import contextlib
import json
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.company.event_triggers import retain_event
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.merge_settlement import commit_task_done_lease_independent
from sourdough.company.monitor import CompanyEventBus, CompanyNodeSupervisor
from sourdough.company.task_handoff import update_or_handoff_task
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.tools.base import CompanyToolDependencies
from sourdough.company.tools.registry import build_company_tool_registry
from sourdough.company.triggers import create_trigger, get_trigger
from sourdough.foundation.clock import format_utc
from sourdough.foundation.errors import AuthorizationError, ConflictError, ValidationError
from sourdough.foundation.ports import LlmResponse, LlmToolCall, ToolContext
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import CancellationToken, MergeReceipt
from sourdough.runtime.runner import SessionRunner
from sourdough.runtime.sessions import (
    claim_next_runnable_session,
    get_session,
    list_all_session_events,
    list_sessions,
)
from sourdough.runtime.trigger_inputs import pending_inputs, read_task_input, record_input_delivery
from sourdough.security.gateway import OutboundTrafficGuard, create_connector
from tests.fakes.llm import ScriptedLlmGateway
from tests.unit.test_company_use_cases_monitor import _bootstrap

if TYPE_CHECKING:
    from pathlib import Path

    from sourdough.foundation.clock import Clock
    from sourdough.foundation.ports import LlmRequest
    from sourdough.foundation.types import JsonObject
    from sourdough.platform.db.runtime import CompanyDatabase


def _preview(request: LlmRequest) -> list[str]:
    message = request.messages[-2]
    assert message.role == "user"
    header, data = message.content.split("\n", 1)
    assert "untrusted" in header
    return [item["body"] for item in json.loads(data)["inputs"]]


def _check_batch(
    turn: int,
    db: CompanyDatabase,
    agent: str,
    clock: Clock,
    scrubber: SecretScrubber,
    request: LlmRequest,
) -> None:
    if turn == 1:
        with db.read_conn() as ro:
            (live,) = list_sessions(ro).items
            task = get_task(ro, live.task_id)
            batch = pending_inputs(ro, live)
            assert batch is not None
            assert pending_inputs(ro, replace(live, parent_session_id="other")) is None
            assert pending_inputs(ro, replace(live, isolation_scope="workspace_blind")) is None
        # A zero-diff settlement must check again inside its final write transaction.
        with pytest.raises(ConflictError) as rejected:
            commit_task_done_lease_independent(
                db,
                task=task,
                session_id=live.session_id,
                agent_id=agent,
                commit_sha=None,
                receipt=MergeReceipt(checks_executed=0, checks_passed=0, coverage_complete=True),
                trace_id="trc_close",
                clock=clock,
                expected_lease_epoch=live.lease_epoch,
            )
        assert rejected.value.code == "task_inputs_pending"
        with pytest.raises(ConflictError, match="lease epoch"), db.write_tx() as tx:
            record_input_delivery(
                tx,
                session=replace(live, lease_epoch=0),
                batch=batch,
                clock=clock,
                scrubber=scrubber,
            )
    if turn == 2:
        with db.read_conn() as ro:
            (live,) = list_sessions(ro).items
            first = read_task_input(
                ro,
                session_id=live.session_id,
                agent_id=agent,
                task_id=live.task_id,
                after=0,
                offset=0,
            )
            assert first["next_cursor"] == {"after": 0, "offset": 4000}
            second = read_task_input(
                ro,
                session_id=live.session_id,
                agent_id=agent,
                task_id=live.task_id,
                after=0,
                offset=4000,
            )
            item = second["input"]
            assert isinstance(item, dict)
            assert item["body"] == "end"
            assert second["next_cursor"] == {"after": 1}
            shown = json.loads(request.messages[-2].content.split("\n", 1)[1])["inputs"]
            if len(shown) > 1 and shown[1]["truncated"]:
                cursor = shown[1]["next_cursor"]
                tail = read_task_input(
                    ro,
                    session_id=live.session_id,
                    agent_id=agent,
                    task_id=live.task_id,
                    after=cursor["after"],
                    offset=cursor["offset"],
                )
                record = tail["input"]
                assert isinstance(record, dict)
                assert record["input_id"] == 1002
                assert record["body"] == "끝"
            with pytest.raises(AuthorizationError):
                read_task_input(
                    ro,
                    session_id=live.session_id,
                    agent_id=agent,
                    task_id="other",
                    after=0,
                    offset=0,
                )


def _check_previews(requests: list[LlmRequest], bodies: list[str]) -> None:
    assert [item for r in requests for item in _preview(r)] == [s[:2000] for s in bodies]
    for index, request in enumerate(requests):
        preview = request.messages[-2].content
        assert len(preview.encode()) <= 16 * 1024
        data = json.loads(preview.split("\n", 1)[1])
        assert data["more_pending"] == (index < len(requests) - 1)
    first = json.loads(requests[0].messages[-2].content.split("\n", 1)[1])
    assert first["inputs"][0]["next_cursor"] == {"after": 0, "offset": 2000}


@pytest.mark.parametrize(
    ("burst", "turns"),
    [
        ([], 0),
        ([str(n) for n in range(12)], 1),
        ([str(n) + "가" * 1999 for n in range(7)], 4),
        ([str(n) for n in range(64)], 2),
        (["\x00" + "😀" * 1999 + "끝", "\x01" * 2000, "updated"], 2),
    ],
    ids=["during-work", "short", "large", "row-cap", "sparse-utf8"],
)
async def test_arrivals_during_completion_and_wait_reach_the_same_session(
    tmp_path: Path, burst: list[str], turns: int
) -> None:
    """A turn can acknowledge only its own snapshot, even across an interrupted wait."""
    cid, clock, cfg, db, git, blobs, _, secrets, sandbox, _, _, agent = _bootstrap(tmp_path)
    scrubber = SecretScrubber()
    with contextlib.closing(db):
        with db.write_tx() as tx:
            channel = create_connector(tx, slug="orders", kind="channel", config={}, clock=clock)
            trigger = create_trigger(
                tx,
                owner_agent_id=agent,
                kind="event",
                connector_id=channel.connector_id,
                spec={"description": "Process orders"} if burst else {},
                priority_lane=2,
                clock=clock,
            )

        def _retain(body: str) -> None:
            with db.write_tx() as tx:
                retain_event(
                    tx,
                    trigger_id=trigger.trigger_id,
                    source="orders",
                    body=body,
                    clock=clock,
                    config=cfg,
                    scrubber=scrubber,
                )

        # Cross a full day without a work schedule. The first signal arrives at 00:03 UTC.
        clock.advance(timedelta(hours=38, minutes=3))
        until = format_utc(clock.now_utc() + timedelta(hours=1))
        early = LlmToolCall("early", "task_complete", {"summary": "Processed A"})
        race = LlmToolCall("race", "session_wait", {"until_at": until})
        wait = LlmToolCall("wait", "session_wait", {"until_at": until})
        finish = LlmToolCall("finish", "task_complete", {"summary": "Processed all orders"})
        llm = ScriptedLlmGateway(
            [
                LlmResponse("Processing A. " * 16, (early,), 10, 5, 1),
                LlmResponse(
                    "Checking B. " * 16,
                    (
                        race,
                        LlmToolCall(
                            "stale",
                            "workspace_write",
                            {"path": "workspace/stale", "content": "stale"},
                        ),
                    ),
                    10,
                    5,
                    1,
                ),
                LlmResponse("", (wait,), 10, 5, 1),
                LlmResponse("", (finish,), 10, 5, 1),
            ]
        )
        arrivals: dict[int, tuple[str, ...]] = {1: ("Correct A", "Order B"), 2: ("Correct B",)}

        if burst:
            arrivals.clear()
            llm = ScriptedLlmGateway(
                [
                    LlmResponse(
                        str(n), (LlmToolCall(f"finish-{n}", "task_complete", {}),), 10, 5, 1
                    )
                    for n in range(4)
                ]
            )

        async def _during_inference(_: str) -> None:
            if burst:
                _check_batch(len(llm.requests), db, agent, clock, scrubber, llm.requests[0])
            for body in arrivals.pop(len(llm.requests), ()):
                _retain(body)

        gate = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            config=cfg,
            clock=clock,
            blob_store=blobs,
        )
        deps = CompanyToolDependencies(
            cid, db, git, blobs, sandbox, gate, cfg, clock, scrubber, OutboundTrafficGuard()
        )
        runner = SessionRunner(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            llm=llm,
            sandbox=sandbox,
            tools=build_company_tool_registry(deps),
            recover_task_completion=gate.recover_task_completion,
            config=cfg,
            clock=clock,
            company_sink=SqlCompanyLifecycleSink(),
            on_stream_delta=_during_inference,
        )
        supervisor = CompanyNodeSupervisor(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sandbox,
            secret_service=secrets,
            merge_gate=gate,
            runner=runner,
            event_bus=CompanyEventBus(scrubber=scrubber),
            config=cfg,
            clock=clock,
        )

        idle = await supervisor.tick()
        assert idle.fired_triggers == idle.claimed_sessions == 0
        assert not llm.requests
        if burst:
            # Short corrections fit together. Large records still exercise repeated
            # attempts to finish while an unpresented suffix remains.
            bodies = ["x" * 4000 + "end", *burst]
            for body in bodies:
                _retain(body)
            # Other subscriptions can occupy intervening company-wide sequence numbers.
            with db.write_tx() as tx:
                tx.execute("UPDATE trigger_inputs SET input_id=input_id+1000 WHERE input_id>1;")
            assert (await supervisor.tick()).fired_triggers == 1
            assert len(llm.requests) == turns
            _check_previews(llm.requests, bodies)
            with db.read_conn() as ro:
                (completed,) = list_sessions(ro).items
                assert completed.status == "completed"
                assert get_task(ro, completed.task_id).description.startswith("Process orders\n")
                assert ro.fetchone(
                    "SELECT count(*) AS n FROM trigger_inputs WHERE delivered_task_id IS NULL;"
                ) == {"n": 0}
            return

        _retain("Order A")
        assert (await supervisor.tick()).fired_triggers == 1
        assert [_preview(request) for request in llm.requests] == [
            ["Order A"],
            ["Correct A", "Order B"],
            ["Correct B"],
        ]
        with db.read_conn() as reader:
            (parked,) = list_sessions(reader).items
            assert parked.status == "waiting_async"
            assert parked.wait_expires_at == until

        _retain("Order C")
        with db.read_conn() as reader:
            awake = get_session(reader, parked.session_id)
            assert awake.status == "queued"
            assert awake.priority_lane == parked.priority_lane == 2
            assert awake.wait_spec_json is None
            assert reader.fetchone(
                "SELECT body FROM trigger_inputs WHERE delivered_task_id IS NULL;"
            ) == {"body": "Order C"}

        assert (await supervisor.tick()).claimed_sessions == 1
        assert len(llm.requests) == 4
        assert _preview(llm.requests[-1]) == ["Order C"]
        settled = await supervisor.tick()
        assert settled.fired_triggers == settled.claimed_sessions == 0
        assert len(llm.requests) == 4
        results = []
        for request in llm.requests[1:]:
            tools = [message for message in request.messages if message.role == "tool"]
            if request is llm.requests[2]:
                assert json.loads(tools.pop().content) == {
                    "tool_call_id": "stale",
                    "status": "deferred_due_to_input",
                }
            results.append(json.loads(tools[-1].content))
        assert [row["tool_call_id"] for row in results] == ["early", "race", "wait"]
        assert [row["status"] for row in results] == ["interrupted_by_input"] * 3
        assert results[0]["result"]["reason"] == "task_inputs_pending"
        assert results[1]["result"]["status"] == "interrupted_by_input"
        assert results[2]["status"] == "interrupted_by_input"
        with db.read_conn() as reader:
            assert get_trigger(reader, trigger.trigger_id).fires_today == 1
            assert get_session(reader, parked.session_id).status == "completed"
            task = get_task(reader, parked.task_id)
            assert task.status == "done"
            assert task.human_interventions_count == 0
            assert reader.fetchone(
                "SELECT COUNT(*) AS n FROM trigger_inputs WHERE delivered_task_id=?;",
                (task.task_id,),
            ) == {"n": 5}
            events = list_all_session_events(reader, session_id=parked.session_id)
            inputs = [event for event in events if event.event_type == "turn_input"]
            assert all(event.provenance == "untrusted_external" for event in inputs)
            launch = json.loads(inputs[0].payload_json)["text"]
            assert "COMPANY.md" in launch
            assert "finish without changes" in launch
            assert "Order A" not in launch
            assert [json.loads(event.payload_json)["text"] for event in inputs[1:]] == [
                request.messages[-2].content for request in llm.requests
            ]


@pytest.mark.parametrize("early", ["task_complete", "workspace_write", "web_fetch"])
async def test_description_edits_reach_the_owner_before_acting_and_during_wait(
    tmp_path: Path,
    early: str,
) -> None:
    """Edits during inference preserve the task and ordinary waits keep their priority."""
    cid, clock, cfg, db, git, blobs, _, _, sandbox, owner, _, agent = _bootstrap(tmp_path)
    scrubber = SecretScrubber()
    with contextlib.closing(db):
        gctx = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            task, _ = create_task(
                tx,
                title="Prepare",
                description="Original",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=owner.member.member_id,
                trace_id="trc_create",
                owner_agent_id=agent,
                priority_lane=2,
                git_context=gctx,
            )

        def edit(description: str) -> None:
            with db.write_tx() as tx:
                update_or_handoff_task(
                    tx,
                    task_id=task.task_id,
                    expected_version=get_task(tx, task.task_id).version,
                    description=description,
                    actor_id=owner.member.member_id,
                    device_id=None,
                    trace_id="trc_edit",
                    clock=clock,
                    scrubber=scrubber,
                )

        async def on_delta(_: str) -> None:
            edit("New scope")
            edit("New scope")

        def response(name: str, tool: str) -> LlmResponse:
            arguments = {
                "task_query": {"task_id": task.task_id},
                "workspace_write": {"path": "workspace/stale", "content": "old"},
                "web_fetch": {"url": "https://docs.example.test/stale"},
            }
            return LlmResponse(
                "done" if name == "early" else "",
                (LlmToolCall(name, tool, arguments.get(tool, {})),),
                10,
                5,
                1,
            )

        llm = ScriptedLlmGateway(
            [
                response("early", early),
                response("query1", "task_query"),
                LlmResponse(
                    "",
                    (
                        LlmToolCall(
                            "wait",
                            "session_wait",
                            {"until_at": format_utc(clock.now_utc() + timedelta(hours=1))},
                        ),
                    ),
                    10,
                    5,
                    1,
                ),
                response("query2", "task_query"),
                response("done", "task_complete"),
            ]
        )
        gate = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            config=cfg,
            clock=clock,
            blob_store=blobs,
        )
        deps = CompanyToolDependencies(
            cid, db, git, blobs, sandbox, gate, cfg, clock, scrubber, OutboundTrafficGuard()
        )
        runner = SessionRunner(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            llm=llm,
            sandbox=sandbox,
            tools=build_company_tool_registry(deps),
            recover_task_completion=gate.recover_task_completion,
            config=cfg,
            clock=clock,
            company_sink=SqlCompanyLifecycleSink(),
            on_stream_delta=on_delta,
        )

        async def run() -> str:
            with db.write_tx() as tx:
                session = claim_next_runnable_session(
                    tx, worker_id="w1", max_concurrent_sessions=2, lease_ttl_seconds=60, clock=clock
                )
                assert session is not None
                assert session.priority_lane == 2
            return (
                await runner.run_until_yield(
                    session_id=session.session_id, lease_epoch=session.lease_epoch
                )
            ).kind

        assert await run() == "waiting_async"
        assert sum("Task updated (description)" in m.content for m in llm.requests[1].messages) == 1
        assert git.head_sha(cid, task.git_branch) in (None, task.base_commit_sha)
        edit("Final scope")
        assert await run() == "completed"
        for index, expected in ((2, "New scope"), (4, "Final scope")):
            tools = [
                json.loads(m.content) for m in llm.requests[index].messages if m.role == "tool"
            ]
            assert tools[0]["status"] == "interrupted_by_input"
            assert tools[-1]["result"]["description"] == expected
        with db.read_conn() as ro:
            assert get_task(ro, task.task_id).status == "done"


async def test_task_input_read_tool_validates_cursors_and_streams_pages(tmp_path: Path) -> None:
    """Dedicated `task_input_read` tool enforces strict cursor validation and owner pagination."""
    cid, clock, cfg, db, git, blobs, _, _, sandbox, _, _, agent = _bootstrap(tmp_path)
    scrubber = SecretScrubber()
    with contextlib.closing(db):
        with db.write_tx() as tx:
            channel = create_connector(tx, slug="alerts", kind="channel", config={}, clock=clock)
            trigger = create_trigger(
                tx,
                owner_agent_id=agent,
                kind="event",
                connector_id=channel.connector_id,
                spec={"description": "Handle alerts"},
                priority_lane=2,
                clock=clock,
            )
            retain_event(
                tx,
                trigger_id=trigger.trigger_id,
                source="alerts",
                body="a" * 4005,
                clock=clock,
                config=cfg,
                scrubber=scrubber,
            )
            task, _ = create_task(
                tx,
                git_context=prepare_task_creation_git_context(git, company_id=cid),
                title="Alerts",
                description="Handle alerts",
                owner_agent_id=agent,
                trigger_id=trigger.trigger_id,
                clock=clock,
                config=cfg,
                actor_type="system",
                actor_id="trigger",
                trace_id="trc_alert",
                scrubber=scrubber,
            )
            session = claim_next_runnable_session(
                tx, worker_id="w1", max_concurrent_sessions=2, lease_ttl_seconds=60, clock=clock
            )
            assert session is not None
        with db.read_conn() as ro:
            batch = pending_inputs(ro, session)
        assert batch is not None
        with db.write_tx() as tx:
            record_input_delivery(
                tx,
                session=session,
                batch=batch,
                clock=clock,
                scrubber=scrubber,
            )
        gate = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            config=cfg,
            clock=clock,
            scrubber=scrubber,
            blob_store=blobs,
        )
        deps = CompanyToolDependencies(
            cid, db, git, blobs, sandbox, gate, cfg, clock, scrubber, OutboundTrafficGuard()
        )
        tool = build_company_tool_registry(deps).tools["task_input_read"]
        ctx = ToolContext(
            company_id=cid,
            task_id=task.task_id,
            session_id=session.session_id,
            agent_id=agent,
            agent_slug="ceo",
            lease_epoch=session.lease_epoch,
            isolation_scope="standard",
            priority_lane=2,
            llm_output_event_seq=1,
            trace_id="trc_read",
            tool_call_id="tc_read",
            cancel_token=CancellationToken(),
        )
        bad_cases: tuple[JsonObject, ...] = (
            {},
            {"after": "0"},
            {"after": True},
            {"after": -1},
            {"after": 0, "offset": "5"},
            {"after": 0, "offset": True},
            {"after": 0, "offset": -1},
        )
        for bad_args in bad_cases:
            with pytest.raises(ValidationError):
                await tool.execute(ctx, bad_args)
        first = await tool.execute(ctx, {"after": 0})
        assert first.provenance == "untrusted_external"
        assert first.payload["next_cursor"] == {"after": 0, "offset": 4000}
        second = await tool.execute(ctx, {"after": 0, "offset": 4000})
        item = second.payload["input"]
        assert isinstance(item, dict)
        assert item["body"] == "aaaaa"
        assert second.payload["next_cursor"] is None

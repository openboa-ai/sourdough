"""Exercise redirects against live child turns and real private sandbox commands."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.tools.registry import build_company_tool_registry
from sourdough.foundation.clock import format_utc
from sourdough.foundation.ports import LlmResponse, LlmToolCall
from sourdough.runtime.runner import SessionRunner
from tests.fakes.llm import ScriptedLlmGateway
from tests.unit import test_child_exports as drafts

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.foundation.ports import ExecResult, SandboxHandle
    from tests.unit.test_shared_findings import Desk

desk = drafts.desk
office = drafts.office


@pytest.mark.parametrize("arrival", ["before_wait", "before_command", "during_command"])
async def test_redirect_preempts_only_unstarted_actions(
    office: Desk, monkeypatch: pytest.MonkeyPatch, arrival: str
) -> None:
    deps, owner, _, _ = office
    child = await drafts._child(deps, owner, "workspace/old")
    registry = build_company_tool_registry(deps)
    corrections = ["Switch to the new panel.", "Exclude the withdrawn record."]
    calls = []
    if arrival == "during_command":
        calls.append(drafts._draft("workspace/started").tool_calls[0])
    stale = drafts._draft("workspace/old").tool_calls[0]
    wait = LlmToolCall(
        "sleep", "session_wait", {"until_at": format_utc(deps.clock.now_utc() + timedelta(days=1))}
    )
    calls.extend((wait, stale) if arrival == "before_wait" else (stale, wait))
    gateway = ScriptedLlmGateway(
        [
            LlmResponse("Preparing the old panel. " * 12, tuple(calls), 10, 5, 1),
            drafts._draft("workspace/new"),
            LlmResponse("Corrected.", (), 10, 5, 1),
        ]
    )

    async def redirect() -> None:
        for note in corrections:
            await registry.tools["session_message"].execute(
                owner, {"child_session_id": child.session_id, "message": note}
            )

    sent = False

    async def during_inference(_: str) -> None:
        nonlocal sent
        if arrival != "during_command" and not sent:
            sent = True
            await redirect()

    executed: list[str] = []
    run = deps.sandbox.exec

    async def observe(handle: SandboxHandle, argv: Sequence[str], **kwargs: Any) -> ExecResult:
        executed.append(argv[-1])
        if argv[-1] == "workspace/started":
            await redirect()
        return await run(handle, argv, **kwargs)

    monkeypatch.setattr(deps.sandbox, "exec", observe)
    runner = SessionRunner(
        company_id=deps.company_id,
        db=deps.db,
        git=deps.git,
        blob_store=deps.blob_store,
        llm=gateway,
        sandbox=deps.sandbox,
        tools=registry,
        recover_task_completion=deps.merge_gate.recover_task_completion,
        config=deps.config,
        clock=deps.clock,
        company_sink=SqlCompanyLifecycleSink(),
        on_stream_delta=during_inference,
    )
    result = await runner.run_until_yield(
        session_id=child.session_id, lease_epoch=child.lease_epoch
    )
    assert result.kind == "completed"
    assert len(gateway.requests) == 3
    messages = gateway.requests[1].messages
    tools = [m for m in messages if m.role == "tool"]
    assert [m.tool_call_id for m in tools] == [call.tool_call_id for call in calls]
    results = [json.loads(m.content) for m in tools]
    expected = ["interrupted_by_input", "deferred_due_to_input"]
    if arrival == "during_command":
        assert executed == ["workspace/started", "workspace/new"]
        assert results[0]["result"]["exported_blobs"][0]["path"] == "/workspace/workspace/started"
        expected.insert(0, "ok")
    else:
        assert executed == ["workspace/new"]
    assert [r["status"] for r in results] == expected
    updates = [m for m in messages if m.role == "user" and m.content in corrections]
    assert [m.content for m in updates] == corrections
    assert messages.index(tools[-1]) < messages.index(updates[0])
    (ref,) = await drafts._exports(deps, owner, child)
    assert ref["path"] == "workspace/new"

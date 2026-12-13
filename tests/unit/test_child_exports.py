"""Exercise isolated child drafts through native leases, sandbox events and task Git."""

from __future__ import annotations

import asyncio
import hashlib
import sys
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.tools.registry import build_company_tool_registry
from sourdough.foundation.errors import AuthorizationError, ConflictError, ValidationError
from sourdough.foundation.ports import LlmResponse, LlmToolCall
from sourdough.runtime.continuity_store import record_session_exports
from sourdough.runtime.runner import SessionRunner
from sourdough.runtime.runner_convergence import converge_interrupted_tool_calls
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    list_all_session_events,
)
from tests.fakes.llm import ScriptedLlmGateway
from tests.fakes.sandbox import InProcessSandboxProvider
from tests.unit import test_shared_findings as findings

if TYPE_CHECKING:
    from pathlib import Path

    from sourdough.company.tools.base import CompanyToolDependencies
    from sourdough.foundation.ports import ToolContext
    from sourdough.foundation.types import JsonObject

desk = findings.desk


@pytest.fixture
def office(desk: findings.Desk, tmp_path: Path) -> findings.Desk:
    desk[0].sandbox = InProcessSandboxProvider(tmp_path / "sandboxes")
    return desk


async def _child(
    deps: CompanyToolDependencies, parent: ToolContext, path: str, *, max_turns: int = 8
) -> ToolContext:
    spawn = build_company_tool_registry(deps).tools["session_spawn_child"]
    result = await spawn.execute(
        replace(parent, tool_call_id=f"spawn-{path}"),
        {"isolation_scope": "read_only", "prompt": f"Draft {path}", "max_turns": max_turns},
    )
    return _claim(deps, parent, str(result.payload["child_session_id"]))


def _claim(deps: CompanyToolDependencies, parent: ToolContext, sid: str) -> ToolContext:
    with deps.db.write_tx() as tx:
        held = claim_next_runnable_session(
            tx, worker_id=sid, lease_ttl_seconds=120, max_concurrent_sessions=4, clock=deps.clock
        )
    assert held is not None
    assert held.session_id == sid
    return replace(
        parent, session_id=sid, isolation_scope=held.isolation_scope, lease_epoch=held.lease_epoch
    )


def _draft(path: str, *, verbose: bool = False, fail: bool = False) -> LlmResponse:
    script = (
        "from pathlib import Path; import sys; p=Path(sys.argv[1]); "
        "p.parent.mkdir(parents=True, exist_ok=True); p.write_text('draft '+sys.argv[1]); "
        f"print('x'*{65536 if verbose else 0}); sys.exit({int(fail)})"
    )
    call = LlmToolCall(
        f"export-{path}",
        "sandbox_exec",
        {"argv": [sys.executable, "-c", script, path], "export_paths": [f"/workspace/{path}"]},
    )
    return LlmResponse("", (call,), 10, 5, 1)


async def _run(
    deps: CompanyToolDependencies,
    child: ToolContext,
    *turns: LlmResponse,
    expected: str = "completed",
) -> ScriptedLlmGateway:
    gateway = ScriptedLlmGateway([*turns, LlmResponse("Finished.", (), 10, 5, 1)])
    runner = SessionRunner(
        company_id=deps.company_id,
        db=deps.db,
        git=deps.git,
        blob_store=deps.blob_store,
        llm=gateway,
        sandbox=deps.sandbox,
        tools=build_company_tool_registry(deps),
        recover_task_completion=deps.merge_gate.recover_task_completion,
        config=deps.config,
        clock=deps.clock,
        company_sink=SqlCompanyLifecycleSink(),
    )
    result = await runner.run_until_yield(
        session_id=child.session_id, lease_epoch=child.lease_epoch
    )
    assert result.kind == expected, result
    return gateway


async def _exports(
    deps: CompanyToolDependencies, parent: ToolContext, child: ToolContext
) -> list[JsonObject]:
    wait = build_company_tool_registry(deps).tools["session_wait"]
    result = await wait.execute(parent, {"child_session_ids": [child.session_id]})
    targets = result.payload["targets"]
    assert isinstance(targets, list)
    assert len(targets) == 1
    assert targets[0]["provenance"] == result.provenance
    exports = targets[0].get("exports", [])
    assert isinstance(exports, list)
    return exports


async def test_owner_integrates_disjoint_drafts_including_spill(office: findings.Desk) -> None:
    deps, _, owner, _ = office
    git, cid = deps.git, deps.company_id
    base, branch = git.head_sha(cid), f"task/{owner.task_id}"
    paths = ["workspace/a.md", "workspace/b.md"]
    a, b = [await _child(deps, owner, path) for path in paths]
    tools = build_company_tool_registry(deps).tools
    write = tools["workspace_write"]
    adopt = tools["workspace_adopt_export"]
    assert "read_only" not in write.allowed_isolation_scopes
    assert "read_only" not in adopt.allowed_isolation_scopes
    write_props = write.input_schema["properties"]
    assert isinstance(write_props, dict)
    assert "from_child" not in write_props
    with pytest.raises(AuthorizationError) as denied:
        await write.execute(a, {"path": paths[0], "content": "direct"})
    assert denied.value.code == "workspace_write_scope_denied"
    await asyncio.gather(
        _run(deps, a, _draft(paths[0], verbose=True)), _run(deps, b, _draft(paths[1]))
    )
    with deps.db.read_conn() as ro:
        events = list_all_session_events(ro, session_id=a.session_id)
        assert any(event.event_type == "tool_result" and event.blob_ref for event in events)
    assert git.head_sha(cid, branch) is None
    for child, path in zip((a, b), paths, strict=True):
        (ref,) = await _exports(deps, owner, child)
        data = f"draft {path}".encode()
        assert ref == {
            "path": path,
            "blob_id": ref["blob_id"],
            "input_commit_sha": base,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        source = {"session_id": child.session_id, "blob_id": ref["blob_id"]}
        receipt = await adopt.execute(owner, {"path": path, **source})
        assert receipt.provenance == "untrusted_external"
        assert receipt.payload["adopted_from"] == source
    for path in paths:
        assert git.read_file(cid, branch, path) == f"draft {path}".encode()
    assert git.head_sha(cid) == base


async def test_reference_is_bound_to_owner_path_and_snapshot(office: findings.Desk) -> None:
    deps, owner, peer, _ = office
    path = "workspace/draft.md"
    child = await _child(deps, owner, path)
    await _run(deps, child, _draft("workspace/old.md"), _draft(path))
    (ref,) = await _exports(deps, owner, child)
    assert ref["path"] == path
    args: JsonObject = {"path": path, "session_id": child.session_id, "blob_id": ref["blob_id"]}
    tools = build_company_tool_registry(deps).tools
    write = tools["workspace_write"]
    adopt = tools["workspace_adopt_export"]
    for ctx, target in ((peer, path), (owner, "workspace/copy.md")):
        with pytest.raises(AuthorizationError) as denied:
            await adopt.execute(ctx, {**args, "path": target})
        assert denied.value.code == "child_export_unavailable"
    with pytest.raises(ValidationError) as missing:
        await adopt.execute(owner, {"path": path, "session_id": child.session_id})
    assert missing.value.code == "invalid_adopt_export"
    await write.execute(owner, {"path": path, "content": "newer"})
    with pytest.raises(ConflictError) as conflict:
        await adopt.execute(owner, args)
    assert conflict.value.code == "child_export_conflict"
    assert deps.git.read_file(deps.company_id, f"task/{owner.task_id}", path) == b"newer"


async def test_private_copy_only_refreshes_when_redirected(office: findings.Desk) -> None:
    deps, owner, _, _ = office
    tools = build_company_tool_registry(deps).tools
    write = tools["workspace_write"]
    adopt = tools["workspace_adopt_export"]
    path = "workspace/draft.md"
    await write.execute(owner, {"path": path, "content": "v1"})
    child = await _child(deps, owner, path)
    await write.execute(owner, {"path": path, "content": "v2"})
    read = await tools["workspace_read"].execute(child, {"path": path})
    assert read.payload["content"] == "v1"
    gateway = await _run(deps, child, _draft(path))
    assert "turns left including this reply: 8" in gateway.requests[0].messages[-1].content
    assert "turns left including this reply: 7" in gateway.requests[1].messages[-1].content
    (ref,) = await _exports(deps, owner, child)
    with pytest.raises(ConflictError) as conflict:
        await adopt.execute(
            owner, {"path": path, "session_id": child.session_id, "blob_id": ref["blob_id"]}
        )
    assert conflict.value.code == "child_export_conflict"
    await tools["session_message"].execute(
        owner, {"child_session_id": child.session_id, "message": "Reconcile with v2."}
    )
    resumed = _claim(deps, owner, child.session_id)
    read = await tools["workspace_read"].execute(resumed, {"path": path})
    assert read.payload["content"] == "v2"
    await _run(deps, resumed, _draft(path))
    (new,) = await _exports(deps, owner, resumed)
    assert new["input_commit_sha"] != ref["input_commit_sha"]
    await adopt.execute(
        owner, {"path": path, "session_id": child.session_id, "blob_id": new["blob_id"]}
    )


async def test_owner_path_policy_still_applies_to_drafts(office: findings.Desk) -> None:
    deps, owner, peer, _ = office
    path = f"agents/{peer.agent_slug}/memory.md"
    child = await _child(deps, owner, path)
    await _run(deps, child, _draft(path))
    (ref,) = await _exports(deps, owner, child)
    adopt = build_company_tool_registry(deps).tools["workspace_adopt_export"]
    with pytest.raises(AuthorizationError) as denied:
        await adopt.execute(
            owner, {"path": path, "session_id": child.session_id, "blob_id": ref["blob_id"]}
        )
    assert denied.value.code == "hard_denied_path"
    assert deps.git.head_sha(deps.company_id, f"task/{owner.task_id}") is None


@pytest.mark.parametrize("failed_retry", [False, True])
async def test_correction_retires_prior_export(office: findings.Desk, failed_retry: bool) -> None:
    deps, owner, _, _ = office
    path = "workspace/draft.md"
    child = await _child(deps, owner, path)
    await _run(deps, child, _draft(path))
    (ref,) = await _exports(deps, owner, child)
    tools = build_company_tool_registry(deps).tools
    await tools["session_message"].execute(
        owner, {"child_session_id": child.session_id, "message": "Withdraw that draft."}
    )
    resumed = _claim(deps, owner, child.session_id)
    retry = (
        [_draft("workspace/revision.md"), _draft("workspace/retry.md", fail=True)]
        if failed_retry
        else []
    )
    await _run(deps, resumed, *retry)
    assert await _exports(deps, owner, child) == []
    with pytest.raises(AuthorizationError) as denied:
        await tools["workspace_adopt_export"].execute(
            owner, {"path": path, "session_id": child.session_id, "blob_id": ref["blob_id"]}
        )
    assert denied.value.code == "child_export_unavailable"


async def test_last_export_survives_only_if_it_is_the_final_successful_action(
    office: findings.Desk,
) -> None:
    deps, owner, _, _ = office
    tools = build_company_tool_registry(deps).tools
    path = "workspace/partial.md"
    child = await _child(deps, owner, path, max_turns=1)
    await _run(deps, child, _draft(path), expected="failed")
    result = await tools["session_wait"].execute(owner, {"child_session_ids": [child.session_id]})
    targets = result.payload["targets"]
    assert isinstance(targets, list)
    target = targets[0]
    assert target["target_status"] == "failed"
    assert target["partial"] is True
    args: JsonObject = {
        "path": path,
        "session_id": child.session_id,
        "blob_id": target["exports"][0]["blob_id"],
    }
    branch = f"task/{owner.task_id}"
    assert deps.git.head_sha(deps.company_id, branch) is None
    await tools["workspace_adopt_export"].execute(owner, args)
    assert deps.git.read_file(deps.company_id, branch, path) == f"draft {path}".encode()


async def test_interrupted_export_does_not_revive_a_previous_batch(office: findings.Desk) -> None:
    deps, owner, _, _ = office
    path = "workspace/a.md"
    child = await _child(deps, owner, path)
    await _run(deps, child, _draft(path))
    assert await _exports(deps, owner, child)
    # Recreate the journal suffix written by interrupted-call recovery.
    with deps.db.write_tx() as tx:
        append_session_event(
            tx,
            session_id=child.session_id,
            event_type="llm_output",
            provenance="internal_workspace",
            clock=deps.clock,
            payload={
                "turn_start_event_seq": 4,
                "tool_calls": [
                    {
                        "tool_call_id": "retry",
                        "name": "sandbox_exec",
                        "arguments": {"export_paths": [f"/workspace/{path}"]},
                    }
                ],
            },
        )
        append_session_event(
            tx,
            session_id=child.session_id,
            event_type="tool_result",
            provenance="internal_workspace",
            clock=deps.clock,
            payload={"tool_call_id": "retry", "status": "interrupted"},
        )
    assert await _exports(deps, owner, child) == []


async def test_in_flight_turn_does_not_use_an_unseen_redirect(office: findings.Desk) -> None:
    deps, owner, _, _ = office
    tools = build_company_tool_registry(deps).tools
    path = "workspace/assignment.md"
    await tools["workspace_write"].execute(owner, {"path": path, "content": "first"})
    child = await _child(deps, owner, path)
    with deps.db.read_conn() as ro:
        seen = list_all_session_events(ro, session_id=child.session_id)[-1].event_seq
    await tools["workspace_write"].execute(owner, {"path": path, "content": "second"})
    await tools["session_message"].execute(
        owner, {"child_session_id": child.session_id, "message": "Use the second revision."}
    )
    with deps.db.write_tx() as tx:
        old = append_session_event(
            tx,
            session_id=child.session_id,
            event_type="llm_output",
            provenance="internal_workspace",
            clock=deps.clock,
            payload={},
            turn_start_event_seq=seen,
        )
    prior = replace(child, llm_output_event_seq=old.event_seq)
    read = await tools["workspace_read"].execute(prior, {"path": path})
    assert read.payload["content"] == "first"
    result = await tools["sandbox_exec"].execute(prior, _draft(path).tool_calls[0].arguments)
    assert result.payload["input_commit_sha"] == read.payload["ref"]
    await _run(deps, child, _draft(path))
    (ref,) = await _exports(deps, owner, child)
    assert ref["input_commit_sha"] != read.payload["ref"]


async def test_interrupted_second_export_in_same_turn_retires_first_export(
    office: findings.Desk,
) -> None:
    """Interrupted sibling sandbox_exec(export_paths) retires earlier exports in the same turn."""
    deps, owner, _, _ = office
    path_a, path_b = "workspace/a.md", "workspace/b.md"
    child = await _child(deps, owner, path_a)
    base = deps.git.head_sha(deps.company_id)
    assert base is not None
    with deps.db.write_tx() as tx:
        llm_ev = append_session_event(
            tx,
            session_id=child.session_id,
            event_type="llm_output",
            provenance="internal_workspace",
            clock=deps.clock,
            turn_start_event_seq=1,
            payload={
                "tool_calls": [
                    {
                        "tool_call_id": "tc1",
                        "name": "sandbox_exec",
                        "arguments": {"export_paths": [f"/workspace/{path_a}"]},
                    },
                    {
                        "tool_call_id": "tc2",
                        "name": "sandbox_exec",
                        "arguments": {"export_paths": [f"/workspace/{path_b}"]},
                    },
                ]
            },
        )
        res_ev = append_session_event(
            tx,
            session_id=child.session_id,
            event_type="tool_result",
            provenance="internal_workspace",
            clock=deps.clock,
            payload={"tool_call_id": "tc1", "tool_name": "sandbox_exec", "status": "ok"},
        )
        record_session_exports(
            tx,
            session_id=child.session_id,
            tool_call_id="tc1",
            event_seq=res_ev.event_seq,
            turn_start_event_seq=1,
            input_commit_sha=base,
            exports=[
                {
                    "path": f"/workspace/{path_a}",
                    "blob_id": "blb_first",
                    "sha256": "a" * 64,
                    "size_bytes": 5,
                }
            ],
        )
    assert llm_ev.event_seq >= 2
    await converge_interrupted_tool_calls(
        deps.db,
        recover_task_completion=deps.merge_gate.recover_task_completion,
        git=deps.git,
        company_id=deps.company_id,
        session_id=child.session_id,
        lease_epoch=child.lease_epoch,
        trace_id="trc_recover",
        config=deps.config,
        clock=deps.clock,
        company_sink=SqlCompanyLifecycleSink(),
        cancel_token=child.cancel_token,
    )
    await _run(deps, child)
    assert await _exports(deps, owner, child) == []


async def test_nested_read_only_grandchild_inherits_parent_assigned_revision(
    office: findings.Desk,
) -> None:
    """Nested `read_only` grandchild inherits its parent child's pinned revision on spawn/msg."""
    deps, owner, _, _ = office
    tools = build_company_tool_registry(deps).tools
    path = "workspace/nested.md"
    await tools["workspace_write"].execute(owner, {"path": path, "content": "v1"})
    child = await _child(deps, owner, path)
    await tools["workspace_write"].execute(owner, {"path": path, "content": "v2"})
    grandchild = await _child(deps, child, path)
    read_spawn = await tools["workspace_read"].execute(grandchild, {"path": path})
    assert read_spawn.payload["content"] == "v1"
    exec_spawn = await tools["sandbox_exec"].execute(
        grandchild, _draft(path).tool_calls[0].arguments
    )
    assert exec_spawn.payload["input_commit_sha"] == read_spawn.payload["ref"]
    await _run(deps, grandchild)
    await tools["session_message"].execute(
        child, {"child_session_id": grandchild.session_id, "message": "Verify v1 again."}
    )
    resumed = _claim(deps, child, grandchild.session_id)
    read_msg = await tools["workspace_read"].execute(resumed, {"path": path})
    assert read_msg.payload["content"] == "v1"
    assert read_msg.payload["ref"] == read_spawn.payload["ref"]

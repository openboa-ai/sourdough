"""Measure committed workspace revisions independently of a mutable task draft."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from sourdough.company.tasks import get_task
from sourdough.company.tools.base import CachedSandboxState
from sourdough.company.tools.registry import build_company_tool_registry
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ports import (
    FileChange,
    LlmResponse,
    LlmToolCall,
    SandboxHandle,
    SandboxSpec,
)
from sourdough.runtime.sessions import get_session
from tests.fakes.sandbox import InProcessSandboxProvider
from tests.unit import test_child_exports as drafts

if TYPE_CHECKING:
    from sourdough.foundation.types import JsonObject, JsonValue
    from tests.unit.test_shared_findings import Desk

desk = drafts.desk
office = drafts.office


async def test_main_and_pinned_trials_leave_the_task_and_publication_intact(office: Desk) -> None:
    deps, owner, _, _ = office
    tools = build_company_tool_registry(deps).tools
    run = tools["sandbox_exec"]
    git, cid = deps.git, owner.company_id

    def publish(value: bytes) -> str:
        return git.commit_tree(
            cid,
            "main",
            git.head_sha(cid),
            [FileChange(path="workspace/live", content=value)],
            author_name="Peer",
            author_email="peer@example.test",
            message="Update baseline",
        )

    first = publish(b"old")
    await tools["workspace_write"].execute(owner, {"path": "workspace/mine", "content": "draft"})
    inspect = (
        "from pathlib import Path; p=Path('workspace'); "
        "print((p/'live').read_text(), (p/'mine').exists(), (p/'temp').exists())"
    )
    observe: JsonObject = {"argv": [sys.executable, "-c", inspect]}
    sync = tools["workspace_sync_main"]
    synced = await sync.execute(owner, {})
    assert synced.payload["included_main_sha"] == first
    warm = await run.execute(owner, observe)
    assert warm.payload["stdout"] == "old True False\n"
    assert warm.payload["workspace"] == "draft"
    draft = warm.payload["input_commit_sha"]
    assert isinstance(draft, str)
    second = publish(b"new")
    experiment = inspect + "; (p/'temp').write_text('sample'); raise SystemExit(2)"
    detached = await run.execute(
        owner,
        {
            "argv": [sys.executable, "-c", experiment],
            "ref": "main",
            "export_paths": ["/workspace/workspace/temp"],
        },
    )
    assert detached.payload["stdout"] == "new False False\n"
    assert detached.payload["workspace"] == "main"
    assert detached.payload["edits"] == "discarded"
    assert detached.payload["input_commit_sha"] == second
    assert detached.payload["exit_code"] == 2
    assert detached.payload["changed_files"] == []
    assert detached.payload["head_commit_sha"] is None
    exports = detached.payload["exported_blobs"]
    assert isinstance(exports, list)
    assert isinstance(exports[0], dict)
    assert deps.blob_store.get(cid, str(exports[0]["blob_id"]))[0] == b"sample"
    pinned = await run.execute(owner, {**observe, "ref": first})
    assert pinned.payload["workspace"] == "commit"
    assert pinned.payload["input_commit_sha"] == first
    assert pinned.payload["stdout"] == "old False False\n"
    with deps.db.read_conn() as ro:
        branch = get_task(ro, owner.task_id).git_branch
        assert get_session(ro, owner.session_id).sandbox_id is None
    assert git.head_sha(cid, branch) == draft
    assert git.head_sha(cid) == second
    resumed = await run.execute(owner, observe)
    assert resumed.payload["stdout"] == "old True False\n"
    assert resumed.payload["input_commit_sha"] == draft
    assert resumed.payload["head_commit_sha"] is None
    assert "edits" not in resumed.payload
    resynced = await sync.execute(owner, {})
    assert resynced.payload["included_main_sha"] == second
    combined = await run.execute(owner, observe)
    assert combined.payload["stdout"] == "new True False\n"
    assert combined.payload["workspace"] == "draft"


async def test_invalid_or_unauthorized_ref_cannot_run_a_writable_command(office: Desk) -> None:
    deps, owner, _, _ = office
    deps.config = deps.config.model_copy(update={"sandbox_compute_second_micros": 10})
    run = build_company_tool_registry(deps).tools["sandbox_exec"]
    args: JsonObject = {"argv": [sys.executable, "-c", "open('oops','w').close()"], "ref": "main"}
    invalid: list[JsonValue] = [None, False, 0, "", " main", "main\n", "HEAD", "a" * 39, "A" * 40]
    for ref in invalid:
        with pytest.raises(ValidationError):
            await run.execute(owner, {**args, "ref": ref})
    with pytest.raises(NotFoundError):
        await run.execute(owner, {**args, "ref": "0" * 40})
    with pytest.raises(ConflictError):
        await run.execute(replace(owner, lease_epoch=owner.lease_epoch + 1), args)
    child = await drafts._child(deps, owner, "workspace/note")
    with pytest.raises(AuthorizationError):
        await run.execute(child, args)
    with deps.db.read_conn() as ro:
        assert get_session(ro, owner.session_id).active_reservation_micros == 0
        assert get_session(ro, owner.session_id).cost_micros == 0
        assert get_session(ro, owner.session_id).sandbox_id is None
        assert deps.git.head_sha(owner.company_id, get_task(ro, owner.task_id).git_branch) is None


async def test_disposable_copy_is_destroyed_on_timeout_and_export_error(office: Desk) -> None:
    deps, owner, _, _ = office
    deps.config = deps.config.model_copy(update={"sandbox_compute_second_micros": 10})
    assert isinstance(deps.sandbox, InProcessSandboxProvider)
    run = build_company_tool_registry(deps).tools["sandbox_exec"]
    timeout = await run.execute(
        owner,
        {
            "ref": "main",
            "argv": [sys.executable, "-c", "import time; time.sleep(4)"],
            "timeout_seconds": 1,
        },
    )
    assert timeout.payload["timed_out"]
    assert timeout.payload["workspace"] == "main"
    with pytest.raises(ValidationError):
        await run.execute(
            owner,
            {"ref": "main", "argv": [sys.executable, "-c", "pass"], "export_paths": ["relative"]},
        )
    assert len(deps.sandbox.destroyed_ids) == 2
    assert not deps.active_sandboxes
    with deps.db.read_conn() as ro:
        session = get_session(ro, owner.session_id)
        assert session.sandbox_id is None
        assert session.active_reservation_micros == 0
        assert session.cost_micros > 0


@pytest.mark.parametrize("warm", [True, False])
async def test_unconfirmed_teardown_prevents_success_and_reuse(
    office: Desk, monkeypatch: pytest.MonkeyPatch, *, warm: bool
) -> None:
    deps, owner, _, _ = office
    deps.config = deps.config.model_copy(update={"sandbox_compute_second_micros": 10})
    run = build_company_tool_registry(deps).tools["sandbox_exec"]
    command: JsonObject = {"argv": [sys.executable, "-c", "pass"]}
    if warm:
        await run.execute(owner, command)
    with deps.db.read_conn() as ro:
        before = get_session(ro, owner.session_id)
    refused: list[str] = []

    async def fail(sandbox_id: str) -> None:
        refused.append(sandbox_id)
        raise ServiceUnavailableError("sandbox_teardown_unconfirmed", "still present")

    with monkeypatch.context() as patch:
        patch.setattr(deps.sandbox, "destroy", fail)
        with pytest.raises(ServiceUnavailableError) as error:
            await run.execute(owner, {**command, "ref": "main"})
    assert error.value.code == "sandbox_teardown_unconfirmed"
    assert len(refused) == 1
    assert not deps.active_sandboxes
    with deps.db.read_conn() as ro:
        after = get_session(ro, owner.session_id)
        assert after.sandbox_id is None
        assert after.active_reservation_micros == 0
        if warm:
            assert before.sandbox_id == refused[0]
            assert after.cost_micros == before.cost_micros
        else:
            assert after.cost_micros > before.cost_micros
    await deps.sandbox.destroy(refused[0])
    await run.execute(owner, command)
    with deps.db.read_conn() as ro:
        assert get_session(ro, owner.session_id).sandbox_id != refused[0]


async def test_main_measurement_keeps_its_source_after_spilling(office: Desk) -> None:
    deps, owner, _, _ = office
    main = deps.git.head_sha(owner.company_id)
    trial = LlmToolCall(
        "test", "sandbox_exec", {"argv": [sys.executable, "-c", "print('x'*65536)"], "ref": "main"}
    )
    gateway = await drafts._run(
        deps,
        owner,
        LlmResponse("", (trial,), 10, 5, 1),
        LlmResponse("", (LlmToolCall("finish", "task_complete", {}),), 10, 5, 1),
    )
    (message,) = [m for m in gateway.requests[1].messages if m.role == "tool"]
    event = json.loads(message.content)
    assert event["blob_ref"]
    assert event["result"]["workspace"] == "main"
    assert event["result"]["edits"] == "discarded"
    assert event["result"]["input_commit_sha"] == main
    assert event["result"]["head_commit_sha"] is None


async def test_workspace_sync_main_does_not_evict_replacement_worker_sandbox(office: Desk) -> None:
    """Stale `workspace_sync_main` cache eviction only pops its own snapshotted sandbox handle."""
    deps, owner, _, _ = office
    sync = build_company_tool_registry(deps).tools["workspace_sync_main"]
    with deps.db.write_tx() as tx:
        tx.execute(
            "UPDATE sessions SET sandbox_id = 'sbx_stale', sandbox_created_at = updated_at "
            "WHERE session_id = ?;",
            (owner.session_id,),
        )
    replacement = CachedSandboxState(
        handle=SandboxHandle(
            sandbox_id="sbx_replacement",
            company_id=owner.company_id,
            session_id=owner.session_id,
            spec=SandboxSpec(image="test:latest"),
        ),
        synced_sha=deps.git.head_sha(owner.company_id) or "",
        baseline={},
        baseline_modes={},
        tree_blob_shas={},
    )
    deps.active_sandboxes = {owner.session_id: replacement}
    await sync.execute(owner, {})
    assert deps.active_sandboxes.get(owner.session_id) is replacement

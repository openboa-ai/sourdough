"""Submit a selected task draft across experiments and concurrent workspace changes."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

import pytest

from sourdough.company.tasks import get_task
from sourdough.company.tools.registry import build_company_tool_registry
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ports import FileChange, LlmResponse, LlmToolCall
from tests.unit import test_child_exports as drafts

if TYPE_CHECKING:
    from sourdough.foundation.types import JsonValue
    from tests.unit.test_shared_findings import Desk

desk = drafts.desk
office = drafts.office


async def test_trials_can_be_distinguished_and_stale_submission_is_recoverable(
    office: Desk,
) -> None:
    deps, owner, _, _ = office
    tools = build_company_tool_registry(deps).tools
    git, cid = deps.git, owner.company_id
    path = "workspace/result"
    base = git.head_sha(cid)
    assert base is not None
    run = tools["sandbox_exec"]

    async def trial(value: str) -> str:
        script = (
            "from pathlib import Path; import sys; p=Path(sys.argv[1]); "
            "p.parent.mkdir(parents=True, exist_ok=True); p.write_text(sys.argv[2])"
        )
        result = await run.execute(owner, {"argv": [sys.executable, "-c", script, path, value]})
        assert result.payload["exit_code"] == 0
        head = result.payload["head_commit_sha"]
        assert isinstance(head, str)
        return head

    first = await trial("chosen")
    second = await trial("experiment")
    complete = tools["task_complete"]
    with pytest.raises(ConflictError) as stale:
        await complete.execute(owner, {"expected_head_commit_sha": first, "summary": "chosen"})
    assert stale.value.code == "task_candidate_changed"
    assert first in stale.value.message
    assert second in stale.value.message
    delta = stale.value.details["changes_since_selection"]
    assert isinstance(delta, str)
    assert "-chosen" in delta
    assert "+experiment" in delta
    assert git.head_sha(cid) == base
    with deps.db.read_conn() as ro:
        task = get_task(ro, owner.task_id)
        assert task.merge_receipt_json is None
        assert git.head_sha(cid, task.git_branch) == second

    diff = await tools["workspace_diff"].execute(owner, {})
    assert diff.payload["head_commit_sha"] == second
    assert diff.payload["base_commit_sha"] == base
    assert "experiment" in str(diff.payload["unified_diff"])
    chosen = await trial("chosen")
    check = await run.execute(owner, {"argv": [sys.executable, "-c", "print('ok')"]})
    assert check.payload["input_commit_sha"] == chosen
    assert check.payload["head_commit_sha"] is None
    landed = await complete.execute(owner, {"expected_head_commit_sha": chosen})
    assert landed.payload["status"] == "merged"
    assert git.read_file(cid, "main", path) == b"chosen"


async def test_a_pin_cannot_silently_become_an_unconditional_completion(desk: Desk) -> None:
    deps, owner, _, _ = desk
    tool = build_company_tool_registry(deps).tools["task_complete"]
    invalid: list[JsonValue] = ["", "HEAD", "0" * 39, "1" * 40 + " ", 42, False, None]
    for value in invalid:
        with pytest.raises(ValidationError):
            await tool.execute(owner, {"expected_head_commit_sha": value})
    unrelated = deps.git.commit_tree(
        owner.company_id,
        "orphan/root",
        None,
        [FileChange(path="other", content=b"unrelated")],
        author_name="Peer",
        author_email="peer@example.test",
        message="unrelated root",
    )
    for unavailable in ["0" * 40, unrelated]:
        with pytest.raises(ConflictError) as stale:
            await tool.execute(owner, {"expected_head_commit_sha": unavailable})
        assert stale.value.code == "task_candidate_changed"
        assert not stale.value.details
        assert "workspace_read" not in stale.value.remediation
    base = deps.git.head_sha(owner.company_id)
    done = await tool.execute(owner, {"expected_head_commit_sha": base})
    assert done.payload["status"] == "zero_diff"


async def test_review_attests_the_peer_diff_and_finishes_its_own_task(desk: Desk) -> None:
    deps, owner, reviewer, _ = desk
    tools = build_company_tool_registry(deps).tools
    written = await tools["workspace_write"].execute(
        owner, {"path": "workspace/result", "content": "draft"}
    )
    with deps.db.write_tx() as tx:
        branch = get_task(tx, owner.task_id).git_branch
        tx.execute("UPDATE tasks SET review_branch=? WHERE task_id=?;", (branch, reviewer.task_id))
    review = await tools["workspace_diff"].execute(reviewer, {})
    assert review.payload["head_commit_sha"] == written.payload["head_commit_sha"]
    attested = await tools["workspace_attest"].execute(
        reviewer,
        {
            "target_task_id": owner.task_id,
            "reviewed_diff_digest_sha256": review.payload["diff_digest_sha256"],
            "outcome": "approved",
        },
    )
    assert attested.status == "ok"
    done = await tools["task_complete"].execute(reviewer, {})
    assert done.payload["status"] == "zero_diff"
    assert deps.git.head_sha(owner.company_id, branch) == written.payload["head_commit_sha"]


@pytest.mark.parametrize("declare", [False, True])
async def test_selection_allows_disjoint_progress_and_protects_declared_files(
    desk: Desk, *, declare: bool
) -> None:
    deps, owner, _, _ = desk
    git, cid = deps.git, owner.company_id
    tools = build_company_tool_registry(deps).tools
    change = await tools["workspace_write"].execute(
        owner, {"path": "workspace/selected", "content": "v1"}
    )
    head = change.payload["head_commit_sha"]
    assert isinstance(head, str)
    peer = git.commit_tree(
        cid,
        "main",
        git.head_sha(cid),
        [FileChange(path="workspace/other", content=b"peer")],
        author_name="Peer",
        author_email="peer@example.test",
        message="unrelated",
    )
    complete = tools["task_complete"]
    if declare:
        with pytest.raises(ConflictError) as changed:
            await complete.execute(
                owner,
                {
                    "expected_head_commit_sha": head,
                    "artifact_refs": [
                        {"path": "workspace/other", "title": "Also mine", "kind": "file"}
                    ],
                },
            )
        assert changed.value.code == "task_candidate_changed"
        assert git.head_sha(cid) == peer
    else:
        done = await complete.execute(owner, {"expected_head_commit_sha": head})
        assert done.payload["status"] == "merged"
        assert git.read_file(cid, "main", "workspace/selected") == b"v1"
        assert git.read_file(cid, "main", "workspace/other") == b"peer"


async def test_same_change_on_main_cannot_silently_empty_a_selection(desk: Desk) -> None:
    deps, owner, _, _ = desk
    git, cid = deps.git, owner.company_id
    tools = build_company_tool_registry(deps).tools
    change = await tools["workspace_write"].execute(
        owner, {"path": "workspace/result", "content": "chosen"}
    )
    peer = git.commit_tree(
        cid,
        "main",
        git.head_sha(cid),
        [FileChange(path="workspace/result", content=b"chosen")],
        author_name="Peer",
        author_email="peer@example.test",
        message="same contribution",
    )
    with pytest.raises(ConflictError) as changed:
        await tools["task_complete"].execute(
            owner, {"expected_head_commit_sha": change.payload["head_commit_sha"]}
        )
    assert changed.value.code == "task_candidate_changed"
    assert git.head_sha(cid) == peer
    with deps.db.read_conn() as ro:
        assert get_task(ro, owner.task_id).merge_receipt_json is None


async def test_spilled_command_keeps_draft_identity_inline(office: Desk) -> None:
    deps, owner, _, _ = office
    gateway = await drafts._run(
        deps,
        owner,
        drafts._draft("workspace/report", verbose=True),
        LlmResponse("", (LlmToolCall("finish", "task_complete", {}),), 10, 5, 1),
    )
    (message,) = [m for m in gateway.requests[1].messages if m.role == "tool"]
    event = json.loads(message.content)
    assert event["blob_ref"]
    result = event["result"]
    assert result["input_commit_sha"] != result["head_commit_sha"]
    assert (
        deps.git.read_file(owner.company_id, result["head_commit_sha"], "workspace/report")
        == b"draft workspace/report"
    )


async def test_large_diff_and_conflict_keep_the_revision_and_remedy_inline(desk: Desk) -> None:
    deps, owner, _, _ = desk
    deps.config = deps.config.model_copy(update={"max_inline_tool_result_bytes": 1024})
    base = deps.git.head_sha(owner.company_id)
    write = build_company_tool_registry(deps).tools["workspace_write"]
    draft = await write.execute(owner, {"path": "workspace/result", "content": "x" * 4096})
    head = draft.payload["head_commit_sha"]
    gateway = await drafts._run(
        deps,
        owner,
        LlmResponse("", (LlmToolCall("diff", "workspace_diff", {}),), 10, 5, 1),
        LlmResponse(
            "", (LlmToolCall("old", "task_complete", {"expected_head_commit_sha": base}),), 10, 5, 1
        ),
        LlmResponse(
            "", (LlmToolCall("new", "task_complete", {"expected_head_commit_sha": head}),), 10, 5, 1
        ),
    )
    diff, error = [m.content for m in gateway.requests[2].messages if m.role == "tool"]
    for raw in (diff, error):
        assert len(raw.encode()) <= 1024
        assert json.loads(raw)["blob_ref"]
    assert json.loads(diff)["result"]["head_commit_sha"] == head
    result = json.loads(error)["result"]
    assert result["error_code"] == "task_candidate_changed"
    assert "workspace_diff" in result["remediation"]

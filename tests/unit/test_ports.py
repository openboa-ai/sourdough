"""Unit tests for the Six Swappable Infrastructure Port contracts and ToolRegistry."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.ports import (
    BlobMetadata,
    BlobMount,
    DiffEntry,
    ExecResult,
    ExportedFile,
    FileChange,
    GitDiffResult,
    GitSearchHit,
    GitSearchResult,
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmToolCall,
    LlmToolSchema,
    MergeCommitScan,
    MergeIntoBranchResult,
    PushWakeSignal,
    SandboxHandle,
    SandboxSpec,
    SurgicalEdit,
    ToolContext,
    ToolOutcome,
    ToolRegistry,
    TreeEntry,
    WebhookIngressFrame,
    WebhookResponseFrame,
    WorkspaceDiff,
)
from sourdough.foundation.types import CancellationToken

if TYPE_CHECKING:
    from sourdough.foundation.types import ActionRisk, IsolationScope, JsonObject, Provenance


class _StubTool:
    def __init__(self, name: str, scopes: frozenset[IsolationScope]) -> None:
        self._name = name
        self._scopes = scopes

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"Stub tool {self._name}"

    @property
    def input_schema(self) -> JsonObject:
        return {"type": "object", "properties": {}}

    @property
    def action_risk(self) -> ActionRisk:
        return "read"

    @property
    def provenance_output(self) -> Provenance:
        return "internal_workspace"

    @property
    def allowed_isolation_scopes(self) -> frozenset[IsolationScope]:
        return self._scopes

    @property
    def is_stateful_or_yielding(self) -> bool:
        return False

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        return ToolOutcome(
            payload={"tool": self._name, "task": ctx.task_id, "arg_count": len(arguments)},
            provenance="internal_workspace",
        )


def test_port_value_types_are_frozen_and_well_typed() -> None:
    edit = SurgicalEdit(old_text="a", new_text="b")
    change = FileChange(path="README.md", edits=(edit,))
    tree = TreeEntry(path="README.md", mode=0o100644, blob_sha="a" * 40, size_bytes=12)
    diff_entry = DiffEntry(
        path="README.md",
        mode=0o100644,
        base_blob_sha="0" * 40,
        head_blob_sha="1" * 40,
        status="modified",
    )
    diff_result = GitDiffResult(
        base_ref="main",
        head_ref="task/tsk_01",
        merge_base_sha="0" * 40,
        entries=(diff_entry,),
        diff_digest_sha256="d" * 64,
        unified_diff="+b\n",
    )
    hit = GitSearchHit(path="README.md", line_number=1, snippet="hello", score=1.0)
    search = GitSearchResult(
        results=(hit,),
        ref="main",
        head_commit_sha="1" * 40,
        has_more=False,
        coverage_complete=True,
    )
    scan = MergeCommitScan(commit_sha="a" * 40, scan_complete=True, next_cursor=None)
    merge_clean = MergeIntoBranchResult(merged_commit_sha="b" * 40)
    merge_conflict = MergeIntoBranchResult(merged_commit_sha=None, conflicting_paths=("README.md",))
    blob = BlobMetadata(
        blob_id="blb_01",
        tier="artifacts",
        size_bytes=5,
        sha256="c" * 64,
        content_type="text/plain",
        provenance="internal_workspace",
        created_at="2026-01-01T00:00:00Z",
    )
    wake = PushWakeSignal(node_id="nod_01", urgency="normal", event_id="evt_01")
    ingress = WebhookIngressFrame(
        request_id="req_01",
        webhook_route_id="whk_01",
        headers={"x-test": "1"},
        body=b"{}",
    )
    response = WebhookResponseFrame(
        request_id="req_01",
        status_code=200,
        headers={"content-type": "application/json"},
        body=b"{}",
    )
    spec = SandboxSpec(image="ghcr.io/openboa/base:latest")
    handle = SandboxHandle(sandbox_id="sbx_01", company_id="cmp_01", session_id="ses_01", spec=spec)
    mount = BlobMount(blob_id="blb_01", data=b"hello")
    exec_res = ExecResult(
        exit_code=0,
        stdout="ok",
        stderr="",
        timed_out=False,
        cancelled=False,
        billed_compute_seconds=Decimal("0.25"),
    )
    ws_diff = WorkspaceDiff(changes=(change,), rejected_paths=())
    exported = ExportedFile(path="out.txt", data=b"hi", size_bytes=2, sha256="e" * 64)
    schema = LlmToolSchema(name="ping", description="Ping", input_schema={"type": "object"})
    call = LlmToolCall(tool_call_id="tc_1", name="ping", arguments={})
    msg = LlmMessage(role="assistant", content="", tool_calls=(call,))
    req = LlmRequest(model="gpt-test", messages=(msg,), tools=(schema,))
    resp = LlmResponse(
        text="done",
        tool_calls=(),
        input_tokens=10,
        output_tokens=5,
        cost_micros=42,
    )

    assert diff_result.changed_paths == ("README.md",)
    assert search.results[0].path == tree.path
    assert scan.scan_complete is True
    assert merge_clean.has_conflicts is False
    assert merge_conflict.has_conflicts is True
    assert blob.size_bytes == 5
    assert wake.node_id == "nod_01"
    assert ingress.request_id == response.request_id
    assert handle.sandbox_id == "sbx_01"
    assert mount.blob_id == "blb_01"
    assert exec_res.billed_compute_seconds == Decimal("0.25")
    assert ws_diff.changes == (change,)
    assert exported.size_bytes == 2
    assert req.adapter_kind == "openai-native"
    assert resp.cost_micros == 42

    with pytest.raises(FrozenInstanceError):
        edit.old_text = "mutated"  # type: ignore[misc]


@pytest.mark.asyncio
async def test_tool_registry_isolation_sorting_and_immutability() -> None:
    tool_b = _StubTool("z_read", frozenset({"standard", "read_only"}))
    tool_a = _StubTool("a_write", frozenset({"standard"}))
    source_map: dict[str, _StubTool] = {"z_read": tool_b, "a_write": tool_a}
    registry = ToolRegistry(tools=source_map)

    # Mutating caller dict after construction must not mutate the registry.
    source_map["injected"] = _StubTool("injected", frozenset({"standard"}))
    assert registry.get("injected") is None
    assert registry.get("z_read") is tool_b
    assert [t.name for t in registry.for_scope("standard")] == ["a_write", "z_read"]
    assert [t.name for t in registry.for_scope("read_only")] == ["z_read"]
    assert registry.for_scope("workspace_blind") == ()

    with pytest.raises(TypeError):
        registry.tools["hack"] = tool_a  # type: ignore[index]

    ctx = ToolContext(
        company_id="cmp_01",
        task_id="tsk_01",
        session_id="ses_01",
        agent_id="agt_01",
        agent_slug="builder",
        isolation_scope="standard",
        priority_lane=1,
        lease_epoch=1,
        llm_output_event_seq=1,
        tool_call_id="tc_1",
        trace_id="trc_1",
        cancel_token=CancellationToken(),
    )
    outcome = await tool_a.execute(ctx, {"k": "v"})
    assert outcome.status == "ok"
    assert outcome.payload["task"] == "tsk_01"

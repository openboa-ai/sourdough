"""Unit tests for L3 scope-isolated, cache-stable context assembly (`harness.md` §2.2)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import NotFoundError
from sourdough.foundation.ports import (
    FileChange,
    GitPrefixReadResult,
    GitTreeFileSummary,
    TreeEntry,
)
from sourdough.runtime.context import (
    assemble_session_messages,
    build_memory_topic_index,
    build_skills_prompt_index,
    build_taste_proposals_section,
)
from sourdough.runtime.session_store import SessionEventRecord, SessionRecord
from sourdough.security.gateway import ConnectorRecord
from sourdough.security.proposals import ProposalRecord

if TYPE_CHECKING:
    from pathlib import Path

    from sourdough.foundation.ports import LlmMessage
    from sourdough.foundation.types import IsolationScope


@dataclass
class _StubGit:
    files: dict[str, bytes]
    head_commit: str = "a" * 40
    snapshots: dict[str, dict[str, bytes]] = field(default_factory=dict)
    commit_times: dict[str, str] = field(default_factory=dict)
    seen_refs: list[str] = field(default_factory=list)
    head_reads: int = 0

    def _files_for_ref(self, ref: str) -> dict[str, bytes]:
        if ref in self.snapshots:
            return self.snapshots[ref]
        return self.files

    def head_sha(self, company_id: str, ref: str = "main") -> str | None:
        _ = (company_id, ref)
        self.head_reads += 1
        return self.head_commit

    def changed_paths(
        self, company_id: str, before: str, after: str, *, limit: int
    ) -> tuple[str, ...]:
        """List up to limit paths changed between snapshots, without rendering file bodies."""
        _ = company_id
        old, new = self._files_for_ref(before), self._files_for_ref(after)
        return tuple(p for p in sorted(old.keys() | new.keys()) if old.get(p) != new.get(p))[:limit]

    def list_tree(self, company_id: str, ref: str, path: str = "") -> tuple[TreeEntry, ...]:
        _ = company_id
        self.seen_refs.append(ref)
        prefix = f"{path.rstrip('/')}/" if path else ""
        return tuple(
            TreeEntry(path=p, mode=0o100644, blob_sha="a" * 40, size_bytes=len(data))
            for p, data in self._files_for_ref(ref).items()
            if not prefix or p.startswith(prefix)
        )

    def read_file(
        self,
        company_id: str,
        ref: str,
        path: str,
        *,
        now_utc_iso: str | None = None,
    ) -> bytes:
        _ = (company_id, now_utc_iso)
        self.seen_refs.append(ref)
        files = self._files_for_ref(ref)
        if path not in files:
            raise NotFoundError("git_path_not_found", f"Missing: {path}")
        return files[path]

    def read_prefix_summaries(
        self,
        company_id: str,
        ref: str,
        path_prefix: str,
        *,
        suffix: str = ".md",
        max_files: int = 200,
        max_bytes_per_file: int = 4096,
        include_last_commit_at: bool = False,
        max_commit_scan: int = 200,
    ) -> GitPrefixReadResult:
        _ = (company_id, max_commit_scan)
        self.seen_refs.append(ref)
        prefix = f"{path_prefix.rstrip('/')}/" if path_prefix else ""
        files = self._files_for_ref(ref)
        matching = sorted(
            p for p in files if (not prefix or p.startswith(prefix)) and p.endswith(suffix)
        )
        selected = matching[:max_files]
        return GitPrefixReadResult(
            commit_sha=ref,
            items=tuple(
                GitTreeFileSummary(
                    path=p,
                    content_excerpt=files[p][:max_bytes_per_file],
                    last_commit_at=self.commit_times.get(p) if include_last_commit_at else None,
                    truncated=len(files[p]) > max_bytes_per_file,
                )
                for p in selected
            ),
            coverage_complete=len(matching) <= max_files,
        )


def _make_session(
    *,
    scope: IsolationScope = "standard",
    fresh_context: bool = False,
    limits_json: str = "{}",
) -> SessionRecord:
    return SessionRecord(
        session_id="ses_01test",
        task_id="tsk_01test",
        agent_id="agt_01test",
        parent_session_id=None,
        priority_lane=2,
        depth=0,
        isolation_scope=scope,
        fresh_context=fresh_context,
        model_override=None,
        limits_json=limits_json,
        status="running",
        wait_spec_json=None,
        wait_expires_at=None,
        not_before_at=None,
        sandbox_id=None,
        sandbox_created_at=None,
        lease_holder="worker-1",
        lease_epoch=1,
        lease_expires_at=None,
        last_event_seq=2,
        turn_count=3,
        active_duration_ms=4500,
        input_tokens=100,
        output_tokens=50,
        cost_micros=250,
        active_reservation_micros=0,
        active_reservation_window_date=None,
        active_reservation_call_id=None,
        created_at="2026-12-01T00:00:00.000000Z",
        updated_at="2026-12-01T00:00:00.000000Z",
        ended_at=None,
    )


def _make_proposal(
    *,
    pid: str,
    status: str,
    stop_kind: str = "financial_threshold",
    note: str | None = "Keep costs low",
    resolved_at: str = "2026-12-01T10:00:00.000000Z",
) -> ProposalRecord:
    return ProposalRecord(
        proposal_id=pid,
        task_id="tsk_01",
        session_id="ses_01",
        stop_kind=stop_kind,  # type: ignore[arg-type]
        action_kind="external_action",
        required_role="operator",
        summary=f"Summary {pid}",
        proposed_action_json="{}",
        payload_sha256="a" * 64,
        status=status,  # type: ignore[arg-type]
        fulfillment_status="not_applicable",
        fulfillment_lease_holder=None,
        fulfillment_lease_epoch=0,
        fulfillment_lease_expires_at=None,
        fulfillment_error=None,
        resolution_note=note,
        resolved_by_member_id="mem_01",
        resolved_by_device_id="dev_01",
        resolution_signed_envelope_json=None,
        resolution_signature_ed25519=None,
        expires_at="2026-12-02T00:00:00.000000Z",
        consumed_at=None,
        created_at="2026-12-01T09:00:00.000000Z",
        resolved_at=resolved_at,
    )


def test_memory_index_skills_taste_priority_and_byte_caps() -> None:
    """Verify memory ordering with timezone-aware expiry, fresh_context skills, and taste filter."""
    git = _StubGit(
        files={
            "memory/z-old.md": (b"---\nsummary: Old active\nupdated_at: 2026-11-01\n---\nBody\n"),
            "memory/a-new.md": (
                b"---\nsummary: New active\nupdated_at: 2026-12-01T08:00:00+02:00\n---\nBody\n"
            ),
            "memory/exp.md": (
                b"---\nsummary: Stale note\nupdated_at: 2026-12-01T09:00:00Z\n"
                b"expires_at: 2026-12-01T13:00:00+02:00\n---\nBody\n"
            ),
            "skills/deploy/SKILL.md": b"---\nname: deploy\ndescription: Ship code\n---\n",
            "skills/verification/SKILL.md": (
                b"---\nname: verification\ndescription: Clean-room QA\n---\n"
            ),
        }
    )
    # 13:00+02:00 == 11:00Z < 12:00Z -> memory/exp.md MUST be marked [EXPIRED] at tail!
    idx = build_memory_topic_index(
        company_id="cmp_1",
        git=git,  # type: ignore[arg-type]
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        max_bytes=2048,
    )
    assert idx.index("memory/a-new.md") < idx.index("memory/z-old.md") < idx.index("memory/exp.md")
    assert "[EXPIRED as of 2026-12-01" in idx

    # Strict byte cap respected even for tiny max_bytes.
    tiny = build_memory_topic_index(
        company_id="cmp_1",
        git=git,  # type: ignore[arg-type]
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        max_bytes=24,
    )
    assert len(tiny.encode("utf-8")) <= 24

    # fresh_context=True keeps ONLY skills/verification/SKILL.md.
    fresh_skills = build_skills_prompt_index(
        company_id="cmp_1",
        git=git,  # type: ignore[arg-type]
        fresh_context=True,
    )
    assert "skills/verification/SKILL.md" in fresh_skills
    assert "skills/deploy/SKILL.md" not in fresh_skills

    # Taste proposals ignore empty notes/pending status and prioritize steered/rejected/authority.
    proposals = [
        _make_proposal(pid="prp_pending", status="pending", note="ignore me"),
        _make_proposal(pid="prp_empty", status="approved", note="   "),
        _make_proposal(
            pid="prp_routine",
            status="approved",
            stop_kind="financial_threshold",
            note="Routine spend OK",
            resolved_at="2026-12-01T11:59:00.000000Z",
        ),
        _make_proposal(
            pid="prp_steered",
            status="steered",
            stop_kind="financial_threshold",
            note="Prefer terse replies",
            resolved_at="2026-12-01T08:00:00.000000Z",
        ),
    ]
    taste = build_taste_proposals_section(proposals, max_proposals=1)
    assert "Prefer terse replies" in taste
    assert "Routine spend OK" not in taste
    assert "ignore me" not in taste


def test_workspace_blind_isolation_fresh_context_and_cross_provider_opaque_stripping() -> None:
    """Verify blind isolation leaks zero workspace data and opaque state strips across providers."""
    git = _StubGit(
        files={
            "COMPANY.md": b"TOP SECRET CHARTER",
            "agents/ops/memory.md": b"PRIVATE AGENT MEMORY",
            "memory/topic.md": b"---\nsummary: Internal metric\n---\n",
            "skills/verification/SKILL.md": b"---\nname: verification\ndescription: Verify\n---\n",
            "skills/deploy/SKILL.md": b"---\nname: deploy\ndescription: Deploy\n---\n",
        }
    )
    conn = ConnectorRecord(
        connector_id="con_1",
        slug="stripe",
        kind="http",
        config={},
        status="active",
        version=1,
        created_at="2026-12-01T00:00:00.000000Z",
        updated_at="2026-12-01T00:00:00.000000Z",
    )
    prop = _make_proposal(pid="prp_1", status="rejected", note="Never expose keys")
    events = [
        SessionEventRecord(
            session_id="ses_01test",
            event_seq=1,
            event_type="turn_input",
            provenance="human_judgment",
            payload_json='{"text":"Research topic"}',
            provider_opaque_json=None,
            blob_ref=None,
            cost_micros=0,
            created_at="2026-12-01T00:00:01.000000Z",
        ),
        SessionEventRecord(
            session_id="ses_01test",
            event_seq=2,
            event_type="llm_output",
            provenance="internal_workspace",
            payload_json=json.dumps(
                {
                    "text": "Checking",
                    "adapter_kind": "openai-native",
                    "tool_calls": [],
                    "company_ref": "b" * 40,
                }
            ),
            provider_opaque_json='{"items":[{"type":"reasoning"}]}',
            blob_ref=None,
            cost_micros=0,
            created_at="2026-12-01T00:00:02.000000Z",
        ),
    ]
    cfg = RuntimeConfig(env="development")

    # 1. workspace_blind MUST exclude charter, agent memory, memory/, skills, connectors, proposals.
    blind_msgs = assemble_session_messages(
        company_id="cmp_1",
        session=_make_session(
            scope="workspace_blind",
            limits_json='{"output_schema":{"type":"object"}}',
        ),
        agent_slug="ops",
        agent_role_summary="Ops",
        events=events,
        git=git,  # type: ignore[arg-type]
        connectors=[conn],
        recent_proposals=[prop],
        config=cfg,
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        active_adapter_kind="anthropic-native",
        pinned_main_sha=git.head_commit,
    )
    joined_blind = "\n".join(m.content for m in blind_msgs)
    for forbidden in (
        git.head_commit,
        "b" * 40,
        "workspace_diff",
        "TOP SECRET CHARTER",
        "PRIVATE AGENT MEMORY",
        "Internal metric",
        "stripe",
        "Never expose keys",
    ):
        assert forbidden not in joined_blind
    assert not git.seen_refs
    assert git.head_reads == 0
    assert "output_schema" in blind_msgs[0].content
    # Cross-provider switch (openai-native -> anthropic-native) MUST strip provider_opaque_json!
    assistant_blind = next(m for m in blind_msgs if m.role == "assistant")
    assert assistant_blind.provider_opaque_json is None

    # 2. Same provider keeps opaque state; fresh_context strips agent/topic memory & connectors.
    fresh_msgs = assemble_session_messages(
        company_id="cmp_1",
        session=_make_session(scope="read_only", fresh_context=True),
        agent_slug="ops",
        agent_role_summary="Ops",
        events=events,
        git=git,  # type: ignore[arg-type]
        connectors=[conn],
        recent_proposals=[prop],
        config=cfg,
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        active_adapter_kind="openai-native",
    )
    sys_fresh = fresh_msgs[0].content
    assert "TOP SECRET CHARTER" in sys_fresh
    assert "Never expose keys" in sys_fresh
    assert "skills/verification/SKILL.md" in sys_fresh
    assert "PRIVATE AGENT MEMORY" not in sys_fresh
    assert "Internal metric" not in sys_fresh
    assert "skills/deploy/SKILL.md" not in sys_fresh
    assert "stripe" not in sys_fresh
    assistant_same = next(m for m in fresh_msgs if m.role == "assistant")
    assert assistant_same.provider_opaque_json == '{"items":[{"type":"reasoning"}]}'
    assert fresh_msgs[-1].content.startswith("[Resource Meter]")
    assert f"ref={git.head_commit}" in fresh_msgs[-1].content
    assert git.head_reads == 1

    # 3. Unknown active_adapter_kind=None MUST drop opaque provider state (portable replay).
    unknown_msgs = assemble_session_messages(
        company_id="cmp_1",
        session=_make_session(scope="standard"),
        agent_slug="ops",
        agent_role_summary="Ops",
        events=events,
        git=git,  # type: ignore[arg-type]
        connectors=[conn],
        recent_proposals=[prop],
        config=cfg,
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        active_adapter_kind=None,
    )
    assistant_unknown = next(m for m in unknown_msgs if m.role == "assistant")
    assert assistant_unknown.provider_opaque_json is None
    # Every Git read during assembly MUST use the single pinned commit SHA, never mutable "main".
    assert git.seen_refs
    assert set(git.seen_refs) == {"a" * 40}
    assert f"ref={git.head_commit}" in unknown_msgs[-1].content


def test_company_context_ref_survives_new_commits_without_changing_prefix() -> None:
    """A later update to main must not redirect reads from a previous index."""
    path = "memory/stock.md"
    v1, v2, v3 = ("1" * 40, "2" * 40, "3" * 40)
    git = _StubGit(
        files={},
        head_commit=v1,
        snapshots={
            v1: {path: b"Current stock"},
            v2: {path: b"Current stock", "workspace/other.md": b"Unrelated"},
            v3: {path: b"New stock"},
        },
    )

    def turn(pinned: str | None, *events: SessionEventRecord) -> tuple[LlmMessage, ...]:
        return assemble_session_messages(
            company_id="cmp_1",
            session=_make_session(scope="standard"),
            agent_slug="ops",
            agent_role_summary="Ops",
            events=events,
            git=git,  # type: ignore[arg-type]
            connectors=[],
            recent_proposals=[],
            config=RuntimeConfig(),
            now_utc_iso="2026-12-01T12:00:00.000000Z",
            pinned_main_sha=pinned,
        )

    output = SessionEventRecord(
        session_id="ses_01test",
        event_seq=1,
        event_type="llm_output",
        provenance="internal_workspace",
        payload_json=json.dumps({"company_ref": v1, "text": "Checking"}),
        provider_opaque_json=None,
        blob_ref=None,
        cost_micros=0,
        created_at="2026-12-01T00:00:01.000000Z",
    )
    notice = replace(output, event_seq=2, event_type="system_notice", payload_json='{"text":"OK"}')
    git.head_commit = v3
    turns = (turn(v1), turn(v2, output, notice))
    assert turns[0][0].content == turns[1][0].content
    assert "Current stock" in turns[1][0].content
    assert "workspace_diff" not in turns[0][-1].content
    assert "workspace/other.md" in turns[1][-1].content
    assert "Unrelated" not in turns[1][-1].content
    assert f"workspace_diff base_ref={v1} head_ref={v2}" in turns[1][-1].content
    for messages, expected in zip(turns, (v1, v2), strict=True):
        ref = messages[-1].content.partition("ref=")[2].partition(" ")[0]
        assert ref == expected
        assert git.read_file("cmp_1", ref, path) == b"Current stock"

    assert "workspace_diff" not in turn(v1, output)[-1].content
    assert "Company snapshot" not in turn(None, output)[-1].content
    for payload in ('{"company_ref":"main"}', '{"text":"Legacy turn"}'):
        latest = replace(output, event_seq=2, payload_json=payload)
        assert "workspace_diff" not in turn(v2, output, latest)[-1].content
    assert git.head_reads == 0
    assert set(git.seen_refs) == {v1, v2}


def test_context_pinned_snapshot_invalid_yaml_date_partial_scan_and_dulwich_mtime(
    tmp_path: Path,
) -> None:
    """Verify invalid YAML dates survive, partial scan reports honestly, & undated uses Git time."""
    stub = _StubGit(
        files={
            "memory/bad-date.md": (
                b"---\nsummary: Malformed date\nupdated_at: 2026-02-30\n---\nFallback headline\n"
            ),
            "memory/ok-1.md": b"---\nsummary: First\nupdated_at: 2026-12-01\n---\nBody\n",
            "memory/ok-2.md": b"---\nsummary: Second\nupdated_at: 2026-12-02\n---\nBody\n",
        },
        commit_times={"memory/bad-date.md": "2026-12-03T10:00:00.000000Z"},
    )
    # Malformed YAML date (2026-02-30 raises ValueError in PyYAML) does not crash & uses Git mtime.
    idx = build_memory_topic_index(
        company_id="cmp_1",
        git=stub,  # type: ignore[arg-type]
        now_utc_iso="2026-12-05T00:00:00.000000Z",
        max_files=2,
    )
    assert "memory/bad-date.md (updated 2026-12-03)" in idx
    assert "partial memory scan" in idx

    # Real DulwichGitProvider populates Git last-commit timestamp for undated memory topics.
    real_git = DulwichGitProvider(tmp_path / "git")
    cid = "cmp_01realmtime"
    sha0 = real_git.init_company_repo(cid)
    assert sha0 is not None
    sha1 = real_git.commit_tree(
        cid,
        "main",
        sha0,
        (
            FileChange(
                path="memory/undated.md",
                content=b"# Real Git Timestamp Topic\nNo frontmatter updated_at.\n",
            ),
            FileChange(
                path="memory/dated-old.md",
                content=b"---\nsummary: Dated older\nupdated_at: 2020-01-01\n---\nBody\n",
            ),
        ),
        author_name="Ops",
        author_email="ops@acme.test",
        message="Add undated and dated memory topics",
    )
    assert real_git.changed_paths(cid, sha0, sha1, limit=1) == ("memory/dated-old.md",)
    assert real_git.changed_paths(cid, sha1, sha0, limit=2) == (
        "memory/dated-old.md",
        "memory/undated.md",
    )
    real_idx = build_memory_topic_index(
        company_id=cid,
        git=real_git,
        ref=sha1,
        now_utc_iso="2026-12-12T00:00:00.000000Z",
    )
    assert "1970-01-01" not in real_idx
    assert real_idx.index("memory/undated.md") < real_idx.index("memory/dated-old.md")


def test_events_to_messages_orders_resumed_tool_result_before_proposal_resolution() -> None:
    """Resumed tool_result MUST serialize before intervening proposal_resolution for Anthropic."""
    from sourdough.adapters.llm_gateway import _build_anthropic_payload
    from sourdough.foundation.ports import LlmRequest

    git = _StubGit(files={})
    ses = _make_session()
    events = (
        SessionEventRecord(
            session_id="ses_01",
            event_seq=1,
            event_type="turn_input",
            provenance="human_judgment",
            payload_json='{"text": "Send invoice"}',
            provider_opaque_json=None,
            blob_ref=None,
            cost_micros=0,
            created_at="2026-12-01T00:00:00.000000Z",
        ),
        SessionEventRecord(
            session_id="ses_01",
            event_seq=2,
            event_type="llm_output",
            provenance="internal_workspace",
            payload_json=(
                '{"text": "Calling external invoice tool.", '
                '"tool_calls": [{"tool_call_id": "tc_hold_1", "name": "external_write", '
                '"arguments": {"amount": 500}}]}'
            ),
            provider_opaque_json=None,
            blob_ref=None,
            cost_micros=10,
            created_at="2026-12-01T00:00:01.000000Z",
        ),
        SessionEventRecord(
            session_id="ses_01",
            event_seq=3,
            event_type="proposal_resolution",
            provenance="human_judgment",
            payload_json=(
                '{"proposal_id": "prp_1", "decision": "approved", '
                '"resolution_note": "Approved, include receipt number."}'
            ),
            provider_opaque_json=None,
            blob_ref=None,
            cost_micros=0,
            created_at="2026-12-01T00:00:02.000000Z",
        ),
        SessionEventRecord(
            session_id="ses_01",
            event_seq=4,
            event_type="tool_result",
            provenance="untrusted_external",
            payload_json='{"tool_call_id": "tc_hold_1", "status": "confirmed"}',
            provider_opaque_json=None,
            blob_ref=None,
            cost_micros=0,
            created_at="2026-12-01T00:00:03.000000Z",
        ),
    )
    msgs = assemble_session_messages(
        company_id="cmp_1",
        session=ses,
        agent_slug="ops",
        agent_role_summary="Ops",
        events=events,
        git=git,  # type: ignore[arg-type]
        connectors=(),
        recent_proposals=(),
        config=RuntimeConfig(),
        now_utc_iso="2026-12-01T00:01:00.000000Z",
    )
    roles = [m.role for m in msgs]
    assert roles == ["system", "user", "assistant", "tool", "user", "user"]
    assert msgs[3].tool_call_id == "tc_hold_1"
    assert "Approved, include receipt number." in msgs[4].content

    payload = _build_anthropic_payload(
        LlmRequest(
            adapter_kind="anthropic-native",
            model="claude-sonnet-4",
            messages=msgs,
            tools=(),
            max_output_tokens=256,
            api_key="test-key",
        )
    )
    conv = payload["messages"]
    assert isinstance(conv, list)
    # Final user turn after assistant(tool_use) MUST start with tool_result BEFORE text blocks!
    last_turn = conv[-1]
    assert isinstance(last_turn, dict)
    assert last_turn["role"] == "user"
    blocks = last_turn["content"]
    assert isinstance(blocks, list)
    block_types = [b["type"] for b in blocks if isinstance(b, dict)]
    assert block_types[0] == "tool_result"
    assert block_types[1:] == ["text", "text"]


def test_context_turn1_base_diff_and_universal_turns_remaining_meter() -> None:
    """Turn 1 surfaces `main` diffs since task start and meter always reports `turns_remaining`."""
    from sourdough.runtime.context import WorkSnapshot

    v1, v2 = "1" * 40, "2" * 40
    git = _StubGit(
        files={},
        head_commit=v2,
        snapshots={
            v1: {"workspace/bulletins/B1.md": b"batch 1"},
            v2: {"workspace/bulletins/B1.md": b"batch 1", "workspace/bulletins/B2.md": b"batch 2"},
        },
    )
    work = WorkSnapshot(base_commit_sha=v1, other_work=False, recent_open_findings=False)
    # 1. Ordinary top-level Turn 1 sees changed paths since task start + universal turns_remaining.
    top_turn1 = assemble_session_messages(
        company_id="cmp_1",
        session=replace(_make_session(scope="standard"), turn_count=0),
        agent_slug="ops",
        agent_role_summary="Ops",
        events=(),
        git=git,  # type: ignore[arg-type]
        connectors=(),
        recent_proposals=(),
        config=RuntimeConfig(),
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        pinned_main_sha=v2,
        work=work,
        max_turns=10,
    )
    assert "Batch independent read-only tool calls in parallel" in top_turn1[0].content
    assert "turns_remaining=10/10" in top_turn1[-1].content
    assert "Low turn budget" not in top_turn1[-1].content
    assert "(changed since task start)" in top_turn1[-1].content
    assert "workspace/bulletins/B2.md" in top_turn1[-1].content
    assert f"workspace_diff base_ref={v1} head_ref={v2}" in top_turn1[-1].content

    # 2. Low-budget warning fires strictly on top-level sessions with <= 2 turns left.
    top_low = assemble_session_messages(
        company_id="cmp_1",
        session=replace(_make_session(scope="standard"), turn_count=8),
        agent_slug="ops",
        agent_role_summary="Ops",
        events=(),
        git=git,  # type: ignore[arg-type]
        connectors=(),
        recent_proposals=(),
        config=RuntimeConfig(),
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        pinned_main_sha=v2,
        work=work,
        max_turns=10,
    )
    assert top_turn1[0].content == top_low[0].content  # Static KV-cache prefix stays identical.
    assert "turns_remaining=2/10" in top_low[-1].content
    assert "Low turn budget (2 left including this reply)" in top_low[-1].content

    # 3. Grace turn (turn_count >= eff_max) must NOT emit contradictory `0 left` finalize nudge.
    top_grace = assemble_session_messages(
        company_id="cmp_1",
        session=replace(_make_session(scope="standard"), turn_count=10),
        agent_slug="ops",
        agent_role_summary="Ops",
        events=(),
        git=git,  # type: ignore[arg-type]
        connectors=(),
        recent_proposals=(),
        config=RuntimeConfig(),
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        pinned_main_sha=v2,
        work=work,
        max_turns=10,
    )
    assert "turns_remaining=0/10" in top_grace[-1].content
    assert "Low turn budget" not in top_grace[-1].content

    # 4. Identical trees (e.g., commit + revert) suppress empty `Changed paths []` noise.
    v3 = "3" * 40
    git_reverted = _StubGit(
        files={},
        head_commit=v3,
        snapshots={
            v1: {"workspace/bulletins/B1.md": b"batch 1"},
            v3: {"workspace/bulletins/B1.md": b"batch 1"},
        },
    )
    top_reverted = assemble_session_messages(
        company_id="cmp_1",
        session=replace(_make_session(scope="standard"), turn_count=0),
        agent_slug="ops",
        agent_role_summary="Ops",
        events=(),
        git=git_reverted,  # type: ignore[arg-type]
        connectors=(),
        recent_proposals=(),
        config=RuntimeConfig(),
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        pinned_main_sha=v3,
        work=work,
        max_turns=10,
    )
    assert "Changed paths" not in top_reverted[-1].content
    assert "workspace_diff" not in top_reverted[-1].content

    # 5. fresh_context child omits Turn-1 diff, WorkSnapshot notice, & honors limits_json max_turns.
    fresh_child = assemble_session_messages(
        company_id="cmp_1",
        session=replace(
            _make_session(scope="read_only", fresh_context=True, limits_json='{"max_turns": 4}'),
            parent_session_id="ses_parent",
            turn_count=3,
        ),
        agent_slug="ops",
        agent_role_summary="Ops",
        events=(),
        git=git,  # type: ignore[arg-type]
        connectors=(),
        recent_proposals=(),
        config=RuntimeConfig(),
        now_utc_iso="2026-12-01T12:00:00.000000Z",
        pinned_main_sha=v2,
        work=work,
        max_turns=10,
    )
    assert "workspace_diff" not in fresh_child[-1].content
    assert "workspace_sync_main" not in fresh_child[-1].content
    assert "turns_remaining=1/4" in fresh_child[-1].content
    assert "Child turns left including this reply: 1." in fresh_child[-1].content
    assert "Low turn budget" not in fresh_child[-1].content

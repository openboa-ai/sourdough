"""Exercise finding discovery across independent leased task owners and isolation scopes."""

from __future__ import annotations

import contextlib
import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from sourdough.company.agents import create_agent
from sourdough.company.findings import record_finding, resolve_finding
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.tasks import create_task, prepare_task_creation_git_context
from sourdough.company.tools.base import CompanyToolDependencies
from sourdough.company.tools.registry import build_company_tool_registry
from sourdough.foundation.errors import AuthorizationError, ConflictError, ValidationError
from sourdough.foundation.ports import ToolContext
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import CancellationToken
from sourdough.runtime.sessions import claim_next_runnable_session
from sourdough.security.gateway import OutboundTrafficGuard
from tests.unit.test_company_use_cases_monitor import _bootstrap

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sourdough.foundation.types import JsonObject

type Desk = tuple[CompanyToolDependencies, ToolContext, ToolContext, str]


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    """Create a clean reader and an independent worker carrying external inputs."""
    cid, clock, cfg, db, git, blobs, _, _, sandbox, owner, _, reader = _bootstrap(tmp_path)
    with contextlib.closing(db):
        gate = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            clock=clock,
            config=cfg,
            blob_store=blobs,
        )
        deps = CompanyToolDependencies(
            cid, db, git, blobs, sandbox, gate, cfg, clock, SecretScrubber(), OutboundTrafficGuard()
        )
        base = prepare_task_creation_git_context(git, company_id=cid)
        member = owner.member.member_id
        contexts = []
        with db.write_tx() as tx:
            peer, _ = create_agent(
                tx,
                slug="peer",
                name="Peer",
                role_summary="Check",
                model_preference="gpt-5",
                actor_id=member,
                device_id=owner.device.device_id,
                trace_id="trc_create",
                clock=clock,
            )
            for agent, slug in [(reader, "eng"), (peer.agent_id, peer.slug)]:
                task, _ = create_task(
                    tx,
                    title=slug,
                    description="Private source task description",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=member,
                    git_context=base,
                    owner_agent_id=agent,
                    trace_id="trc_job",
                    initial_prompt_provenance="untrusted_external" if agent != reader else None,
                )
                held = claim_next_runnable_session(
                    tx,
                    worker_id=slug,
                    lease_ttl_seconds=120,
                    max_concurrent_sessions=2,
                    clock=clock,
                )
                assert held is not None
                assert held.task_id == task.task_id
                contexts.append(
                    ToolContext(
                        company_id=cid,
                        task_id=task.task_id,
                        session_id=held.session_id,
                        agent_id=agent,
                        agent_slug=slug,
                        lease_epoch=held.lease_epoch,
                        isolation_scope="standard",
                        priority_lane=1,
                        llm_output_event_seq=1,
                        trace_id="trc_work",
                        tool_call_id="tc_observe",
                        cancel_token=CancellationToken(),
                    )
                )
        yield deps, contexts[0], contexts[1], member


async def test_observation_is_shared_without_creating_work(desk: Desk) -> None:
    """Finding queries keep peer provenance separate from task list queries."""
    deps, reader, peer, member = desk
    tools = build_company_tool_registry(deps).tools
    task_query = tools["task_query"]
    finding_query = tools["finding_query"]
    clean = await task_query.execute(reader, {"owner_agent_id": reader.agent_id})
    assert "open_findings" not in clean.payload
    assert clean.provenance == "internal_workspace"
    marker = "registered-marker-for-scrubbing"
    args: JsonObject = {
        "kind": "opportunity",
        "title": "Cycle time " + marker,
        "summary": marker + "-" * 520,
        "evidence_refs": [marker, "file", "extra"],
    }
    record = tools["finding_record"]
    receipt = await record.execute(peer, args)
    assert receipt.payload["task_created"] is False
    assert (await record.execute(peer, args)).payload == receipt.payload
    deps.scrubber.register(marker)
    snapshot = await finding_query.execute(reader, {})
    assert snapshot.provenance == "untrusted_external"
    findings = snapshot.payload["open_findings"]
    assert isinstance(findings, list)
    assert len(findings) == 1
    item = findings[0]
    assert isinstance(item, dict)
    assert item["finding_id"] == receipt.payload["finding_id"]
    assert item["source_agent_id"] == peer.agent_id
    assert item["source_task_id"] == peer.task_id
    assert item["truncated"] is True
    assert len(str(item["summary"])) == 500
    assert marker not in json.dumps(snapshot.payload)
    assert "Private source" not in json.dumps(snapshot.payload)
    with deps.db.write_tx() as tx:
        assert tx.fetchone("SELECT count(*) AS n FROM tasks;") == {"n": 2}
        resolve_finding(
            tx,
            finding_id=str(item["finding_id"]),
            status="dismissed",
            member_id=member,
            device_id=None,
            trace_id="trc_dismiss",
            clock=deps.clock,
        )
    closed = await finding_query.execute(reader, {})
    assert closed.payload["open_findings"] == []
    assert closed.provenance == "internal_workspace"
    all_tasks = await task_query.execute(reader, {})
    assert all_tasks.provenance == "untrusted_external"


async def test_independent_finding_and_task_cursors(desk: Desk) -> None:
    """Same-time observations round-trip in bounded pages, including system observations."""
    deps, reader, _, _ = desk
    tools = build_company_tool_registry(deps).tools
    finding_query = tools["finding_query"]
    task_query = tools["task_query"]
    with deps.db.write_tx() as tx:
        ids = [
            record_finding(
                tx,
                kind="anomaly",
                title=str(i),
                summary="Issue",
                evidence_refs=["ref"],
                clock=deps.clock,
            ).finding_id
            for i in range(11)
        ]
    first = (await finding_query.execute(reader, {})).payload
    assert first["coverage_complete"] is False
    cursor = first["next_cursor"]
    assert isinstance(cursor, str)
    second = (await finding_query.execute(reader, {"cursor": cursor})).payload
    assert second["next_cursor"] is None
    assert second["coverage_complete"] is True
    page, rest = first["open_findings"], second["open_findings"]
    assert isinstance(page, list)
    assert isinstance(rest, list)
    assert len(page) == 10
    assert len(rest) == 1
    assert [item["finding_id"] for item in page + rest] == sorted(ids, reverse=True)
    assert all(item["source_agent_id"] is None for item in page + rest)
    with pytest.raises(ValidationError):
        await task_query.execute(reader, {"cursor": cursor})
    with pytest.raises(ValidationError):
        await finding_query.execute(reader, {"cursor": "bad"})


async def test_only_live_ordinary_owners_can_read_open_findings(desk: Desk) -> None:
    """Enforce the stored session and review boundary even on an empty page."""
    deps, reader, peer, _ = desk
    query = build_company_tool_registry(deps).tools["finding_query"]
    for ctx in (
        replace(reader, isolation_scope="workspace_blind"),
        replace(reader, isolation_scope="read_only"),
        replace(reader, task_id=peer.task_id),
        replace(reader, agent_id=peer.agent_id),
        replace(reader, company_id="other"),
    ):
        with pytest.raises(AuthorizationError):
            await query.execute(ctx, {})
    with pytest.raises(ConflictError, match="lease"):
        await query.execute(replace(reader, lease_epoch=0), {})
    with deps.db.write_tx() as tx:
        tx.execute("UPDATE sessions SET fresh_context=1 WHERE session_id=?;", (reader.session_id,))
        tx.execute("UPDATE tasks SET review_branch=? WHERE task_id=?;", ("task/a", peer.task_id))
    for ctx in (reader, peer):
        with pytest.raises(AuthorizationError):
            await query.execute(ctx, {})

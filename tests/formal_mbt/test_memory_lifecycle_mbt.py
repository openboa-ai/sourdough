"""Live ephemeral ITF Model-Based Conformance Tests for `memory_lifecycle.qnt`."""

from __future__ import annotations

import pathlib
from typing import TYPE_CHECKING, cast

import pytest
from scripts.verify_formal import get_target, trace_slot_names

from sourdough.company.company import create_agent, init_company, update_agent
from sourdough.company.memory import (
    EXPIRED_MARKER,
    FOUNDER_DECISIONS_PATH,
    mirror_founder_resolution_note,
    run_sleep_time_memory_gc,
)
from sourdough.company.verification_gate import submit_work
from sourdough.company.work import create_work
from sourdough.company.workspaces import get_workspace_by_slug, write_protected_file
from sourdough.domain.errors import ConflictError, ForbiddenError, ValidationError
from sourdough.domain.types import AgentRecord, CompanyPolicy, WorkspaceRecord
from sourdough.platform.git_cli import list_files_at_ref, read_file_at_ref, resolve_ref_sha
from tests.formal_mbt.itf_loader import (
    as_str_map,
    bind_running_run_ctx,
    load_trace_states,
    make_mbt_runtime,
    verify_target_slots_present,
)

if TYPE_CHECKING:
    from sourdough.company.runtime import CompanyRuntime

TARGET = get_target("memory_lifecycle")
_ENTRY_BODY = "X" * 90 + "\n"


class _MemoryHarness:
    """Replays `memory_lifecycle.qnt` steps against real `company.git` and Sleep-Time GC."""

    def __init__(self, rt: CompanyRuntime) -> None:
        self.rt = rt
        self.company_ws: WorkspaceRecord | None = None
        self.company_repo = pathlib.Path()
        self.agents: dict[str, AgentRecord] = {}
        self.promoted_files: list[str] = []
        self.gc_snapshot_sha: str | None = None
        self.gc_dirty = False

    async def setup(self) -> None:
        await init_company(
            self.rt,
            name="Memory MBT",
            policy=CompanyPolicy(max_company_memory_bytes=300),
        )
        self.company_ws = get_workspace_by_slug(self.rt, "company")
        self.company_repo = pathlib.Path(self.company_ws.root_path)
        for slug in ("a1", "a2"):
            self.agents[slug] = create_agent(
                self.rt,
                slug=slug,
                name=slug.upper(),
                mandate="Learn",
                harness="scripted",
                model="scripted-v1",
                writable_paths=("company:memory/**",),
            )

    async def _write_agent_or_company(
        self, *, ag: AgentRecord, title: str, rel_path: str, content: str
    ) -> dict[str, object]:
        assert self.company_ws is not None
        w = create_work(
            self.rt,
            title=title,
            instructions="Write memory",
            origin="founder",
            trust_level="founder",
            agent_id=ag.agent_id,
            workspace_id=self.company_ws.workspace_id,
        )
        ctx = await bind_running_run_ctx(
            self.rt, work_id=w.work_id, agent_id=ag.agent_id, agent_slug=ag.slug
        )
        fp = ctx.work_clone_dir / rel_path
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
        return await submit_work(self.rt, ctx=ctx, action="complete", expected_update_seq=0)

    async def _step_retire(self, target: str, st: dict[str, object]) -> None:
        retired = update_agent(self.rt, self.agents[target].agent_id, status="retired")
        assert retired.status == "retired"
        other = self.agents["a2" if target == "a1" else "a1"]
        if as_str_map(st["agentState"])[other.slug] == "AActive":
            with pytest.raises(ForbiddenError):
                await self._write_agent_or_company(
                    ag=other,
                    title=f"Probe frozen {target}",
                    rel_path=f"memory/agents/{target}/tamper.md",
                    content="no\n",
                )

    async def _step_gc(self, kind: str) -> None:
        if kind == "gc_start":
            if self.promoted_files:
                victim = self.promoted_files[0]
                await write_protected_file(
                    self.rt,
                    workspace_slug="company",
                    rel_path=victim,
                    content=f"{EXPIRED_MARKER} {_ENTRY_BODY}",
                    reason=f"Mark {victim} expired for GC",
                )
            self.gc_snapshot_sha = await resolve_ref_sha(self.company_repo, "refs/heads/main")
            self.gc_dirty = False
        elif kind == "gc_commit":
            assert self.gc_snapshot_sha is not None
            reclaimed, _ = await run_sleep_time_memory_gc(
                self.rt, expected_head_sha=self.gc_snapshot_sha
            )
            assert reclaimed >= 1
            if self.promoted_files:
                self.promoted_files.pop(0)
            self.gc_snapshot_sha = None
            self.gc_dirty = False
        elif kind == "gc_cas_abort":
            assert self.gc_snapshot_sha is not None
            with pytest.raises(ConflictError) as exc_cas:
                await run_sleep_time_memory_gc(self.rt, expected_head_sha=self.gc_snapshot_sha)
            assert exc_cas.value.code == "memory_gc_cas_conflict"
            self.gc_snapshot_sha = None
            self.gc_dirty = False

    async def apply_step(self, seq: int, st: dict[str, object]) -> None:
        op = cast("dict[str, str]", st["lastOp"])
        kind, actor, target = op["kind"], op["actor"], op["target"]
        if kind == "write_agent_mem":
            res = await self._write_agent_or_company(
                ag=self.agents[actor],
                title=f"Agent mem {seq}",
                rel_path=f"memory/agents/{actor}/n{seq}.md",
                content=f"Note {seq}\n",
            )
            assert res["status"] == "merged"
            # Agent-private memory edits do not advance Company Memory rev; refresh GC CAS base
            if self.gc_snapshot_sha is not None and not self.gc_dirty:
                self.gc_snapshot_sha = await resolve_ref_sha(self.company_repo, "refs/heads/main")
        elif kind == "retire_agent":
            await self._step_retire(target, st)
        elif kind == "promote_company_mem":
            rel = f"memory/company/rule_{seq}.md"
            res = await self._write_agent_or_company(
                ag=self.agents[actor], title=f"Promote {seq}", rel_path=rel, content=_ENTRY_BODY
            )
            assert res["status"] == "merged"
            self.promoted_files.append(rel)
            if self.gc_snapshot_sha is not None:
                self.gc_dirty = True
        elif kind == "deny_company_cap":
            with pytest.raises(ValidationError) as exc_cap:
                await self._write_agent_or_company(
                    ag=self.agents[actor],
                    title=f"Over cap {seq}",
                    rel_path=f"memory/company/too_big_{seq}.md",
                    content="Z" * 500 + "\n",
                )
            assert exc_cap.value.code == "company_memory_cap_exceeded"
        elif kind == "mirror_founder_anchor":
            await mirror_founder_resolution_note(
                self.rt,
                proposal_id=f"prp_mbt_{seq}",
                title=f"Anchor {seq}",
                action="approve",
                resolution_note=f"Founder Anchor #{seq}",
            )
            if self.gc_snapshot_sha is not None:
                self.gc_dirty = True
        elif kind in {"gc_start", "gc_commit", "gc_cas_abort"}:
            await self._step_gc(kind)

    async def assert_parity(self, st: dict[str, object]) -> None:
        anchors_md = await read_file_at_ref(self.company_repo, FOUNDER_DECISIONS_PATH)
        assert anchors_md.count("Founder Anchor #") == int(str(st["activeFounderAnchors"]))
        for a_key, exp_st in as_str_map(st["agentState"]).items():
            row = self.rt.db.fetchone(
                "SELECT status FROM agents WHERE agent_id = ?", (self.agents[a_key].agent_id,)
            )
            assert row is not None
            assert str(row["status"]) == ("active" if exp_st == "AActive" else "retired")
        assert len(await list_files_at_ref(self.company_repo, prefix="memory/company")) >= 1


@pytest.mark.formal_mbt
def test_memory_lifecycle_all_trace_slots_exported() -> None:
    """Confirm every random + milestone ITF trace was freshly exported by Quint."""
    verify_target_slots_present(TARGET.name)


@pytest.mark.formal_mbt
@pytest.mark.asyncio
@pytest.mark.parametrize("slot", trace_slot_names(TARGET))
async def test_memory_lifecycle_itf_conformance(slot: str, tmp_path: pathlib.Path) -> None:
    """Replay Quint `memory_lifecycle.qnt` trace against real `company.git` + Memory Gate + GC."""
    states = load_trace_states(TARGET.name, slot)
    rt, _ = make_mbt_runtime(tmp_path)
    try:
        harness = _MemoryHarness(rt)
        await harness.setup()
        for idx, st in enumerate(states[1:], start=1):
            await harness.apply_step(idx, st)
            await harness.assert_parity(st)
    finally:
        rt.db.close()

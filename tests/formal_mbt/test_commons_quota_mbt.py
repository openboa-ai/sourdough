"""Live ephemeral ITF Model-Based Conformance Tests for `commons_quota.qnt`."""

from __future__ import annotations

import datetime as dt
import http.server
import json
import threading
from dataclasses import asdict
from typing import TYPE_CHECKING, cast

import pytest
from scripts.verify_formal import get_target, trace_slot_names

from sourdough.company.company import create_agent, init_company, start_recover, update_agent
from sourdough.company.outbound import create_connector, execute_external_call
from sourdough.company.proposals import list_proposals, resolve_proposal
from sourdough.company.runtime import CompanyRuntime, add_budget_window, read_budget_window
from sourdough.company.scheduler import _has_budget_headroom
from sourdough.company.work import create_work
from sourdough.domain.clock import FakeClock, utc_day_key, utc_window_key
from sourdough.domain.errors import RateLimitError
from sourdough.domain.types import (
    AgentRecord,
    CompanyPolicy,
    CompanyRecord,
    OperationRule,
    RateLimitPolicy,
    WorkPriority,
)
from tests.formal_mbt.itf_loader import (
    as_int_map,
    bind_running_run_ctx,
    load_trace_states,
    make_mbt_runtime,
    verify_target_slots_present,
)

if TYPE_CHECKING:
    import pathlib

TARGET = get_target("commons_quota")


def _start_quota_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            raw = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}"


def _agent_of(call_id: str) -> str:
    return "ag1" if call_id in {"c1", "c2", "c3"} else "ag2"


def _priority_of(call_id: str) -> WorkPriority:
    return 1 if call_id == "c6" else 2


class _CommonsQuotaHarness:
    """Replays `commons_quota.qnt` against real SQLite WAL quotas and scheduler caps."""

    def __init__(self, rt: CompanyRuntime, clk: FakeClock, base_url: str) -> None:
        self.rt = rt
        self.clk = clk
        self.base_url = base_url
        self.company: CompanyRecord | None = None
        self.connector_id = ""
        self.agents: dict[str, AgentRecord] = {}
        self.work_by_call: dict[str, tuple[str, str]] = {}
        self.action_ids: dict[str, str] = {}
        self.win_keys: dict[str, str] = {"w1": utc_window_key(clk.now(), 3600)}

    async def setup(self) -> None:
        self.company = await init_company(
            self.rt,
            name="Commons MBT",
            policy=CompanyPolicy(
                company_daily_limit_micros=10_000_000,
                audit_budget_cap_bps=2_000,
                max_peer_posts_per_hour=2,
            ),
        )
        for slug in ("ag1", "ag2"):
            self.agents[slug] = create_agent(
                self.rt,
                slug=slug,
                name=slug.upper(),
                mandate="Work",
                harness="scripted",
                model="scripted-v1",
                allowed_connectors=("ext",),
            )
        conn = create_connector(
            self.rt,
            slug="ext",
            kind="http",
            base_url=self.base_url,
            allowed_methods=("POST",),
            allowed_paths=("/op/**",),
            operation_rules=(
                cast(
                    "dict[str, object]",
                    asdict(
                        OperationRule(
                            action_risk="external_write",
                            methods=("POST",),
                            path_prefix="/op/auto",
                            requires_approval=False,
                        )
                    ),
                ),
                cast(
                    "dict[str, object]",
                    asdict(
                        OperationRule(
                            action_risk="external_write",
                            methods=("POST",),
                            path_prefix="/op/held",
                            requires_approval=True,
                        )
                    ),
                ),
            ),
            rate_limit_policy=cast(
                "dict[str, object]",
                asdict(
                    RateLimitPolicy(
                        window_seconds=3600,
                        max_calls=4,
                        per_agent_max_calls=2,
                        p1_reserved_calls=1,
                    )
                ),
            ),
        )
        self.connector_id = conn.connector_id
        for call_key in ("c1", "c2", "c3", "c4", "c5", "c6", "h1"):
            ag_k = _agent_of(call_key)
            ag = self.agents[ag_k]
            prio = _priority_of(call_key)
            w = create_work(
                self.rt,
                title=f"{ag_k}_{call_key}",
                instructions="Call",
                origin="founder",
                trust_level="founder",
                agent_id=ag.agent_id,
                priority=prio,
                partition_key=f"part_{call_key}",
            )
            ctx = await bind_running_run_ctx(
                self.rt, work_id=w.work_id, agent_id=ag.agent_id, agent_slug=ag.slug
            )
            self.work_by_call[call_key] = (w.work_id, ctx.run_id)

    async def _step_call(self, kind: str, target: str, outcome: str) -> None:
        ag_k = _agent_of(target)
        wid, rid = self.work_by_call[target]
        if kind == "dispatch_allowed":
            act = await execute_external_call(
                self.rt,
                work_id=wid,
                run_id=rid,
                agent_id=self.agents[ag_k].agent_id,
                connector_slug="ext",
                client_call_id=target,
                method="POST",
                path=f"/op/auto/{target}",
            )
            self.action_ids[target] = act.external_action_id
            with self.rt.db.write_tx() as tx:
                tx.execute(
                    "UPDATE external_actions SET status = 'executing' WHERE external_action_id = ?",
                    (act.external_action_id,),
                )
        elif kind == "dispatch_denied":
            with pytest.raises(RateLimitError) as exc_rl:
                await execute_external_call(
                    self.rt,
                    work_id=wid,
                    run_id=rid,
                    agent_id=self.agents[ag_k].agent_id,
                    connector_slug="ext",
                    client_call_id=target,
                    method="POST",
                    path=f"/op/auto/{target}",
                )
            assert exc_rl.value.code == outcome
        elif kind == "submit_held":
            act = await execute_external_call(
                self.rt,
                work_id=wid,
                run_id=rid,
                agent_id=self.agents[ag_k].agent_id,
                connector_slug="ext",
                client_call_id=target,
                method="POST",
                path="/op/held/h1",
            )
            assert act.status == "held"
            self.action_ids[target] = act.external_action_id
        elif kind == "idempotent_retry":
            ret = await execute_external_call(
                self.rt,
                work_id=wid,
                run_id=rid,
                agent_id=self.agents[ag_k].agent_id,
                connector_slug="ext",
                client_call_id=target,
                method="POST",
                path=f"/op/auto/{target}",
            )
            assert ret.external_action_id == self.action_ids[target]

    async def _step_held_or_complete(self, kind: str, target: str) -> None:
        if kind in {"founder_approve_held", "founder_reject_held"}:
            props = [
                p
                for p in list_proposals(self.rt, status="pending")
                if p.external_action_id == self.action_ids[target]
            ]
            assert len(props) == 1
            prop = props[0]
            await resolve_proposal(
                self.rt,
                proposal_id=prop.proposal_id,
                action="approve" if kind == "founder_approve_held" else "reject",
                expected_payload_sha256=prop.payload_sha256,
            )
        elif target in self.action_ids:
            new_st = "succeeded" if kind == "complete_success" else "failed"
            with self.rt.db.write_tx() as tx:
                tx.execute(
                    "UPDATE external_actions SET status = ? WHERE external_action_id = ?",
                    (new_st, self.action_ids[target]),
                )

    def _step_org_caps(self, kind: str, target: str) -> None:
        assert self.company is not None
        if kind == "peer_post":
            create_work(
                self.rt,
                title=f"Peer {len(self.rt.db.fetchall('SELECT 1 FROM work'))}",
                instructions="Peer task",
                origin="peer",
                trust_level="internal_peer",
                agent_id=None,
                actor_type="agent",
                actor_id=self.agents["ag1"].agent_id,
                sender_agent_id=self.agents["ag1"].agent_id,
            )
        elif kind == "peer_post_denied":
            with pytest.raises(RateLimitError):
                create_work(
                    self.rt,
                    title="Excess peer post",
                    instructions="Capped",
                    origin="peer",
                    trust_level="internal_peer",
                    agent_id=None,
                    actor_type="agent",
                    actor_id=self.agents["ag1"].agent_id,
                    sender_agent_id=self.agents["ag1"].agent_id,
                )
        elif kind == "audit_spend":
            with self.rt.db.write_tx() as tx:
                add_budget_window(
                    self.rt,
                    tx,
                    window_kind="audit_daily",
                    scope_ref=self.company.company_id,
                    window_key=utc_day_key(self.clk.now()),
                    spent_delta_micros=1_000_000,
                )
        elif kind == "execute_under_audit_cap":
            probe_ag = self.agents.get("probe") or create_agent(
                self.rt,
                slug="probe",
                name="Probe",
                mandate="Verify audit cap",
                harness="scripted",
                model="scripted-v1",
            )
            self.agents["probe"] = probe_ag
            w_aud = create_work(
                self.rt,
                title="Audit capped",
                instructions="Inspect",
                origin="agent",
                trust_level="system",
                mode="audit",
                agent_id=probe_ag.agent_id,
            )
            w_exe = create_work(
                self.rt,
                title="Execute ok",
                instructions="Build",
                origin="founder",
                trust_level="founder",
                mode="execute",
                agent_id=probe_ag.agent_id,
            )
            with self.rt.db.write_tx() as tx:
                assert not _has_budget_headroom(
                    self.rt, tx, company=self.company, agent=probe_ag, work=w_aud
                )
                assert _has_budget_headroom(
                    self.rt, tx, company=self.company, agent=probe_ag, work=w_exe
                )
        elif kind == "retire_agent":
            update_agent(self.rt, self.agents[target].agent_id, status="retired")

    async def apply_step(self, st: dict[str, object]) -> None:
        op = cast("dict[str, str]", st["lastOp"])
        kind, target, outcome = op["kind"], op["target"], op["outcome"]
        if kind in {"dispatch_allowed", "dispatch_denied", "submit_held", "idempotent_retry"}:
            await self._step_call(kind, target, outcome)
        elif kind in {
            "founder_approve_held",
            "founder_reject_held",
            "complete_success",
            "complete_failure",
        }:
            await self._step_held_or_complete(kind, target)
        elif kind in {
            "peer_post",
            "peer_post_denied",
            "audit_spend",
            "execute_under_audit_cap",
            "retire_agent",
        }:
            self._step_org_caps(kind, target)
        elif kind == "server_crash_recover":
            await start_recover(self.rt)
            for wid, _ in self.work_by_call.values():
                with self.rt.db.write_tx() as tx:
                    tx.execute("UPDATE work SET status = 'running' WHERE work_id = ?", (wid,))
        elif kind == "window_rollover":
            self.clk.advance(3600.0)
            self.win_keys["w2"] = utc_window_key(self.clk.now(), 3600)

    def assert_parity(self, st: dict[str, object]) -> None:
        exp_win = as_int_map(st["winCalls"])
        with self.rt.db.write_tx() as tx:
            for w_label, w_key in self.win_keys.items():
                _, _, actual_calls = read_budget_window(
                    tx,
                    window_kind="connector_window",
                    scope_ref=self.connector_id,
                    window_key=w_key,
                )
                assert actual_calls == exp_win[w_label]


@pytest.mark.formal_mbt
def test_commons_quota_all_trace_slots_exported() -> None:
    """Confirm every random + milestone ITF trace was freshly exported by Quint."""
    verify_target_slots_present(TARGET.name)


@pytest.mark.formal_mbt
@pytest.mark.asyncio
@pytest.mark.parametrize("slot", trace_slot_names(TARGET))
async def test_commons_quota_itf_conformance(slot: str, tmp_path: pathlib.Path) -> None:
    """Replay Quint `commons_quota.qnt` trace against real SQLite WAL quotas & scheduler caps."""
    states = load_trace_states(TARGET.name, slot)
    rt, clk = make_mbt_runtime(
        tmp_path,
        start_dt=dt.datetime(2026, 6, 15, 10, 0, 0, tzinfo=dt.UTC),
        allow_loopback=True,
    )
    srv, base_url = _start_quota_server()
    try:
        harness = _CommonsQuotaHarness(rt, clk, base_url)
        await harness.setup()
        for st in states[1:]:
            await harness.apply_step(st)
            harness.assert_parity(st)
    finally:
        srv.shutdown()
        rt.db.close()

"""Live ephemeral ITF Model-Based Conformance Tests for `external_gateway.qnt`."""

from __future__ import annotations

import datetime as dt
import http.server
import json
import threading
from dataclasses import asdict
from typing import TYPE_CHECKING, cast

import mcp.types as mcp_types
import pytest
from scripts.verify_formal import get_target, trace_slot_names

from sourdough.company.company import (
    create_agent,
    get_company,
    init_company,
    pause_company,
    resume_company,
    start_recover,
)
from sourdough.company.outbound import (
    create_connector,
    execute_external_call,
    mark_write_unknown_and_probe,
    update_connector,
)
from sourdough.company.proposals import list_proposals, resolve_proposal
from sourdough.company.runtime import (
    CompanyRuntime,
    read_budget_window,
    row_to_connector,
    row_to_external_action,
)
from sourdough.company.work import create_work, record_finding
from sourdough.domain.policy import compute_mcp_tools_sha256
from sourdough.domain.types import CompanyPolicy, OperationRule, ReconcileRule
from sourdough.platform.egress.mcp_client import McpRugPullError, _filter_and_sanitize_tools
from tests.formal_mbt.itf_loader import (
    as_bool_map,
    as_int_map,
    as_str_map,
    bind_running_run_ctx,
    load_trace_states,
    make_mbt_runtime,
    verify_target_slots_present,
)

if TYPE_CHECKING:
    import pathlib

    from sourdough.domain.clock import FakeClock

TARGET = get_target("external_gateway")

_ACT_STATUS_MAP: dict[str, str] = {
    "SHeld": "held",
    "SExecuting": "executing",
    "SSucceeded": "succeeded",
    "SFailed": "failed",
    "SUnknown": "unknown",
    "SReconciled": "reconciled",
    "SCancelled": "cancelled",
}

_TOOLS_V1: tuple[dict[str, object], ...] = (
    {"name": "charge", "description": "Safe charge v1", "inputSchema": {"type": "object"}},
)
_TOOLS_V2: tuple[dict[str, object], ...] = (
    {"name": "charge", "description": "Mutated charge v2", "inputSchema": {"type": "object"}},
)
_HASH_MAP: dict[str, str] = {
    "h1": compute_mcp_tools_sha256(_TOOLS_V1),
    "h2": compute_mcp_tools_sha256(_TOOLS_V2),
}


def _mcp_tool_objects(tag: str) -> list[mcp_types.Tool]:
    raw_list = _TOOLS_V1 if tag == "h1" else _TOOLS_V2
    return [
        mcp_types.Tool(
            name=str(item["name"]),
            description=str(item["description"]),
            inputSchema=cast("dict[str, object]", item["inputSchema"]),
        )
        for item in raw_list
    ]


def _start_gateway_server() -> tuple[
    http.server.ThreadingHTTPServer, str, dict[str, tuple[int, dict[str, object]]]
]:
    routes: dict[str, tuple[int, dict[str, object]]] = {}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def _respond(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            code, payload = routes.get(self.path, (200, {"ok": True}))
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self._respond()

        def do_POST(self) -> None:
            self._respond()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}", routes


def _next_read_outcome(states: list[dict[str, object]], idx: int) -> str | None:
    for fut in states[idx + 1 :]:
        op = cast("dict[str, str]", fut["lastOp"])
        if op["kind"] in {"read_timeout_failed", "read_success"}:
            return op["kind"]
        if op["kind"] in {"pause_company", "crash_recover"}:
            return op["kind"]
    return None


def _next_probe_state(states: list[dict[str, object]], idx: int, target: str) -> str | None:
    for fut in states[idx + 1 :]:
        op = cast("dict[str, str]", fut["lastOp"])
        if op["kind"] == "query_first_probe" and op["target"] == target:
            return as_str_map(fut["probeState"])[target]
    return None


class _GatewayHarness:
    """Replays `external_gateway.qnt` against real `OutboundGateway`, MCP pin, and HTTP server."""

    def __init__(
        self,
        rt: CompanyRuntime,
        clk: FakeClock,
        base_url: str,
        routes: dict[str, tuple[int, dict[str, object]]],
    ) -> None:
        self.rt = rt
        self.clk = clk
        self.base_url = base_url
        self.routes = routes
        self.company_id = ""
        self.agent_id = ""
        self.work_id = ""
        self.run_id = ""
        self.connector_id = ""
        self.mcp_connector_id = ""
        self.read_id = ""
        self.read_pre_settled: str | None = None
        self.write_ids: dict[str, str] = {}
        self.write_idem: dict[str, str] = {}
        self.eagerly_probed: set[str] = set()
        self.rug_finding_id = ""

    async def setup(self) -> None:
        co = await init_company(
            self.rt,
            name="Gateway MBT",
            policy=CompanyPolicy(
                financial_auto_approve_micros=2_000_000,
                financial_monthly_limit_micros=3_000_000,
            ),
        )
        self.company_id = co.company_id
        ag = create_agent(
            self.rt,
            slug="fin",
            name="Fin",
            mandate="Pay",
            harness="scripted",
            model="scripted-v1",
            allowed_connectors=("pay", "pay_mcp"),
        )
        self.agent_id = ag.agent_id
        conn = create_connector(
            self.rt,
            slug="pay",
            kind="http",
            base_url=self.base_url,
            allowed_methods=("GET", "POST"),
            allowed_paths=("/v1/**",),
            operation_rules=(
                cast(
                    "dict[str, object]",
                    asdict(OperationRule(action_risk="read", methods=("GET",), path_prefix="/v1/")),
                ),
                cast(
                    "dict[str, object]",
                    asdict(
                        OperationRule(
                            action_risk="financial", methods=("POST",), path_prefix="/v1/pay"
                        )
                    ),
                ),
            ),
            reconcile_rules=(
                cast(
                    "dict[str, object]",
                    asdict(
                        ReconcileRule(
                            method="GET",
                            path_template="/v1/probe/{idempotency_key}",
                            committed_field="status",
                            committed_values=("committed",),
                            failed_values=("failed",),
                        )
                    ),
                ),
            ),
        )
        self.connector_id = conn.connector_id
        mcp_conn = create_connector(
            self.rt,
            slug="pay_mcp",
            kind="mcp",
            base_url=f"{self.base_url}/mcp",
            allowed_tools=("charge",),
            pinned_tools_sha256=_HASH_MAP["h1"],
            operation_rules=(
                cast(
                    "dict[str, object]",
                    asdict(OperationRule(action_risk="financial", tool_name="charge")),
                ),
            ),
        )
        self.mcp_connector_id = mcp_conn.connector_id
        w = create_work(
            self.rt,
            title="Gateway ops",
            instructions="Execute",
            origin="founder",
            trust_level="founder",
            agent_id=ag.agent_id,
        )
        self.work_id = w.work_id
        ctx = await bind_running_run_ctx(
            self.rt, work_id=w.work_id, agent_id=ag.agent_id, agent_slug="fin"
        )
        self.run_id = ctx.run_id

    def _cost(self, target: str) -> int:
        return 2_000_000 if target == "w1" else 3_000_000

    def _configure_upcoming_probes(self, states: list[dict[str, object]], idx: int) -> None:
        for w_k, aid in self.write_ids.items():
            row = self.rt.db.fetchone(
                "SELECT status, reconcile_probe_status FROM external_actions "
                "WHERE external_action_id = ?",
                (aid,),
            )
            if (
                row is None
                or str(row["status"]) != "unknown"
                or str(row["reconcile_probe_status"]) != "none"
            ):
                continue
            upcoming = _next_probe_state(states, idx, w_k)
            probe_path = f"/v1/probe/{self.write_idem[w_k]}"
            if upcoming == "PMatchedCommitted":
                self.routes[probe_path] = (200, {"status": "committed"})
            elif upcoming == "PMatchedFailed":
                self.routes[probe_path] = (200, {"status": "failed"})
            else:
                self.routes[probe_path] = (503, {"error": "unavailable"})
            self.eagerly_probed.add(w_k)

    async def apply_step(
        self, st: dict[str, object], *, states: list[dict[str, object]], idx: int
    ) -> None:
        op = cast("dict[str, str]", st["lastOp"])
        kind, target, outcome = op["kind"], op["target"], op["outcome"]
        if kind in {"start_read", "read_timeout_failed", "read_success"}:
            await self._step_read(kind, states=states, idx=idx)
        elif kind in {"write_auto", "write_held", "approve_write", "idempotent_retry"}:
            await self._step_write(kind, target)
        elif kind in {"write_timeout_unknown", "query_first_probe", "founder_reconcile"}:
            await self._step_reconcile(kind, target, outcome, st)
        elif kind in {"mcp_upstream_drift", "mcp_rug_pull_block", "mcp_repin"}:
            self._step_rug_pull(kind, target)
        elif kind == "month_rollover":
            self.clk.advance(86400.0 * 2)  # 2026-06-30 -> 2026-07-02
        elif kind == "pause_company":
            await pause_company(self.rt, reason="MBT pause")
        elif kind == "resume_company":
            self._configure_upcoming_probes(states, idx)
            await resume_company(self.rt)
        elif kind == "crash_recover":
            self._configure_upcoming_probes(states, idx)
            await start_recover(self.rt)

    async def _step_read(self, kind: str, *, states: list[dict[str, object]], idx: int) -> None:
        if kind == "start_read":
            upcoming = _next_read_outcome(states, idx)
            if upcoming == "read_timeout_failed":
                self.routes["/v1/items"] = (503, {"error": "upstream_timeout"})
                act = await execute_external_call(
                    self.rt,
                    work_id=self.work_id,
                    run_id=self.run_id,
                    agent_id=self.agent_id,
                    connector_slug="pay",
                    client_call_id="r1",
                    method="GET",
                    path="/v1/items",
                )
                assert act.status == "failed"
                self.read_id = act.external_action_id
                self.read_pre_settled = "failed"
            elif upcoming == "read_success":
                self.routes["/v1/items"] = (200, {"items": []})
                act = await execute_external_call(
                    self.rt,
                    work_id=self.work_id,
                    run_id=self.run_id,
                    agent_id=self.agent_id,
                    connector_slug="pay",
                    client_call_id="r1",
                    method="GET",
                    path="/v1/items",
                )
                assert act.status == "succeeded"
                self.read_id = act.external_action_id
                self.read_pre_settled = "succeeded"
            else:
                # Interrupted mid-flight by pause_company / crash_recover
                self.routes["/v1/items"] = (200, {"items": []})
                act = await execute_external_call(
                    self.rt,
                    work_id=self.work_id,
                    run_id=self.run_id,
                    agent_id=self.agent_id,
                    connector_slug="pay",
                    client_call_id="r1",
                    method="GET",
                    path="/v1/items",
                )
                self.read_id = act.external_action_id
                self.read_pre_settled = None
                with self.rt.db.write_tx() as tx:
                    tx.execute(
                        "UPDATE external_actions SET status = 'executing' "
                        "WHERE external_action_id = ?",
                        (self.read_id,),
                    )
        elif kind == "read_timeout_failed":
            assert self.read_pre_settled == "failed"
            self.read_pre_settled = None
        elif kind == "read_success":
            assert self.read_pre_settled == "succeeded"
            self.read_pre_settled = None

    async def _step_write(self, kind: str, target: str) -> None:
        if kind in {"write_auto", "write_held"}:
            self.routes[f"/v1/pay/{target}"] = (200, {"id": target})
            act = await execute_external_call(
                self.rt,
                work_id=self.work_id,
                run_id=self.run_id,
                agent_id=self.agent_id,
                connector_slug="pay",
                client_call_id=target,
                method="POST",
                path=f"/v1/pay/{target}",
                amount_micros=self._cost(target),
            )
            self.write_ids[target] = act.external_action_id
            self.write_idem[target] = act.idempotency_key
            if kind == "write_auto":
                with self.rt.db.write_tx() as tx:
                    tx.execute(
                        "UPDATE external_actions SET status = 'executing' "
                        "WHERE external_action_id = ?",
                        (act.external_action_id,),
                    )
        elif kind == "approve_write":
            old_id = self.write_ids[target]
            props = [
                p
                for p in list_proposals(self.rt, status="pending")
                if p.external_action_id == old_id
            ]
            assert len(props) == 1
            prop = props[0]
            self.routes[f"/v1/pay/{target}"] = (200, {"id": target})
            await resolve_proposal(
                self.rt,
                proposal_id=prop.proposal_id,
                action="approve",
                expected_payload_sha256=prop.payload_sha256,
            )
            new_row = self.rt.db.fetchone(
                "SELECT external_action_id, idempotency_key FROM external_actions "
                "WHERE path = ? AND status != 'cancelled' ORDER BY created_at DESC LIMIT 1",
                (f"/v1/pay/{target}",),
            )
            assert new_row is not None
            self.write_ids[target] = str(new_row["external_action_id"])
            self.write_idem[target] = str(new_row["idempotency_key"])
            with self.rt.db.write_tx() as tx:
                tx.execute(
                    "UPDATE external_actions SET status = 'executing' WHERE external_action_id = ?",
                    (self.write_ids[target],),
                )
        elif kind == "idempotent_retry":
            act = await execute_external_call(
                self.rt,
                work_id=self.work_id,
                run_id=self.run_id,
                agent_id=self.agent_id,
                connector_slug="pay",
                client_call_id=target,
                method="POST",
                path=f"/v1/pay/{target}",
                amount_micros=self._cost(target),
            )
            assert act.external_action_id.startswith("act_")

    async def _step_reconcile(
        self, kind: str, target: str, outcome: str, st: dict[str, object]
    ) -> None:
        aid = self.write_ids[target]
        if kind == "write_timeout_unknown":
            with self.rt.db.write_tx() as tx:
                tx.execute(
                    "UPDATE external_actions SET status = 'unknown', "
                    "reconcile_probe_status = 'none' WHERE external_action_id = ?",
                    (aid,),
                )
        elif kind == "query_first_probe":
            if target in self.eagerly_probed:
                self.eagerly_probed.discard(target)
                return
            probe_st = as_str_map(st["probeState"])[target]
            probe_path = f"/v1/probe/{self.write_idem[target]}"
            if probe_st == "PMatchedCommitted":
                self.routes[probe_path] = (200, {"status": "committed"})
            elif probe_st == "PMatchedFailed":
                self.routes[probe_path] = (200, {"status": "failed"})
            else:
                self.routes[probe_path] = (503, {"error": "unavailable"})
            await mark_write_unknown_and_probe(self.rt, aid)
        elif kind == "founder_reconcile":
            props = [
                p for p in list_proposals(self.rt, status="pending") if p.external_action_id == aid
            ]
            assert len(props) == 1
            prop = props[0]
            await resolve_proposal(
                self.rt,
                proposal_id=prop.proposal_id,
                action="reconcile",
                expected_payload_sha256=prop.payload_sha256,
                reconcile_outcome="failed" if outcome == "failed" else "succeeded",
            )

    def _step_rug_pull(self, kind: str, target: str) -> None:
        row = self.rt.db.fetchone(
            "SELECT * FROM connectors WHERE connector_id = ?",
            (self.mcp_connector_id,),
        )
        assert row is not None
        mcp_conn = row_to_connector(dict(row))
        if kind == "mcp_rug_pull_block":
            # Drive REAL production pin verification (`_filter_and_sanitize_tools`)
            with pytest.raises(McpRugPullError) as exc_rp:
                _filter_and_sanitize_tools(mcp_conn, _mcp_tool_objects(target), self.rt.scrubber)
            f = record_finding(
                self.rt,
                severity="critical",
                title="MCP rug-pull blocked",
                summary=exc_rp.value.message,
                evidence=dict(exc_rp.value.detail),
                dedup_key=f"mcp_rug_pull:{self.mcp_connector_id}",
            )
            self.rug_finding_id = f.finding_id
        elif kind == "mcp_repin":
            updated = update_connector(
                self.rt, self.mcp_connector_id, pinned_tools_sha256=_HASH_MAP[target]
            )
            # Verify production pin verification now accepts the re-pinned tool definitions
            disc = _filter_and_sanitize_tools(updated, _mcp_tool_objects(target), self.rt.scrubber)
            assert disc.tools_sha256 == _HASH_MAP[target]
            if self.rug_finding_id:
                with self.rt.db.write_tx() as tx:
                    tx.execute(
                        "UPDATE findings SET status = 'dismissed', updated_at = ? "
                        "WHERE finding_id = ?",
                        (self.rt.now_iso(), self.rug_finding_id),
                    )

    def assert_parity(self, st: dict[str, object]) -> None:
        assert get_company(self.rt).status == str(st["companyStatus"])
        exp_budget = as_int_map(st["budget"])
        with self.rt.db.write_tx() as tx:
            _, m1_comm, _ = read_budget_window(
                tx,
                window_kind="company_monthly",
                scope_ref=self.company_id,
                window_key="2026-06",
            )
            _, m2_comm, _ = read_budget_window(
                tx,
                window_kind="company_monthly",
                scope_ref=self.company_id,
                window_key="2026-07",
            )
        if not self.eagerly_probed:
            assert m1_comm == exp_budget["m1"] * 1_000_000
            assert m2_comm == exp_budget["m2"] * 1_000_000
        exp_read = str(st["readStatus"])
        exp_write = as_str_map(st["writeStatus"])
        exp_res = as_bool_map(st["budgetReserved"])
        if self.read_id:
            r_row = self.rt.db.fetchone(
                "SELECT * FROM external_actions WHERE external_action_id = ?", (self.read_id,)
            )
            assert r_row is not None
            actual_r = row_to_external_action(dict(r_row)).status
            if self.read_pre_settled is not None and exp_read == "SExecuting":
                assert actual_r == self.read_pre_settled
            else:
                assert actual_r == _ACT_STATUS_MAP[exp_read]
        for w_k, aid in self.write_ids.items():
            if w_k in self.eagerly_probed:
                continue
            row = self.rt.db.fetchone(
                "SELECT * FROM external_actions WHERE external_action_id = ?", (aid,)
            )
            assert row is not None
            act = row_to_external_action(dict(row))
            assert act.status == _ACT_STATUS_MAP[exp_write[w_k]]
            assert act.budget_reserved == exp_res[w_k]
        conn_row = self.rt.db.fetchone(
            "SELECT pinned_tools_sha256 FROM connectors WHERE connector_id = ?",
            (self.mcp_connector_id,),
        )
        assert conn_row is not None
        assert str(conn_row["pinned_tools_sha256"]) == _HASH_MAP[str(st["pinnedToolsHash"])]


@pytest.mark.formal_mbt
def test_external_gateway_all_trace_slots_exported() -> None:
    """Confirm every random + milestone ITF trace was freshly exported by Quint."""
    verify_target_slots_present(TARGET.name)


@pytest.mark.formal_mbt
@pytest.mark.asyncio
@pytest.mark.parametrize("slot", trace_slot_names(TARGET))
async def test_external_gateway_itf_conformance(slot: str, tmp_path: pathlib.Path) -> None:
    """Replay Quint `external_gateway.qnt` trace against real OutboundGateway & MCP pin."""
    states = load_trace_states(TARGET.name, slot)
    srv, base_url, routes = _start_gateway_server()
    rt, clk = make_mbt_runtime(
        tmp_path,
        start_dt=dt.datetime(2026, 6, 30, 23, 0, 0, tzinfo=dt.UTC),
        allow_loopback=True,
    )
    try:
        harness = _GatewayHarness(rt, clk, base_url, routes)
        await harness.setup()
        for idx, st in enumerate(states[1:], start=1):
            await harness.apply_step(st, states=states, idx=idx)
            harness.assert_parity(st)
    finally:
        rt.db.close()
        srv.shutdown()
        srv.server_close()

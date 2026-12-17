"""Live ephemeral ITF Model-Based Conformance Tests for `runtime_containment.qnt`."""

from __future__ import annotations

import http.server
import json
import threading
from typing import TYPE_CHECKING, cast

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
from sourdough.company.outbound import _load_connector_secret, create_connector, upsert_secret
from sourdough.company.runtime import ActiveRunContext, CompanyRuntime
from sourdough.company.scheduler import (
    _claim_next_work_for_run,
    _finalize_run,
    _resolve_llm_secret,
)
from sourdough.company.work import create_work
from sourdough.domain.errors import ForbiddenError, UnauthorizedError
from sourdough.domain.ids import new_ephemeral_token
from sourdough.domain.types import (
    GuestPaths,
    TokenUsage,
    WorkerRunResult,
    WorkerRunSpec,
)
from sourdough.platform.egress.llm_proxy import LlmBudgetProxy, RegisteredProxyGrant
from sourdough.platform.egress.pricing import calculate_cost_micros
from sourdough.platform.harnesses.codex import CodexHarnessDriver
from sourdough.platform.sandbox.oci import OciSandboxProvider
from tests.formal_mbt.itf_loader import (
    as_int_map,
    as_int_set,
    as_str_map,
    as_str_set,
    load_trace_states,
    make_mbt_runtime,
    verify_target_slots_present,
)

if TYPE_CHECKING:
    import pathlib

TARGET = get_target("runtime_containment")
_BASIS_MAP: dict[str, str] = {
    "CExactProxy": "exact_proxy",
    "CUnpricedTokens": "unpriced_tokens",
    "CUnknownKilled": "unknown_killed",
}


def _start_llm_stub_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            body = json.dumps(
                {
                    "id": "resp_mbt",
                    "usage": {"input_tokens": 1000, "output_tokens": 200},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}"


class _ContainmentHarness:
    """Replays `runtime_containment.qnt` against real proxy, scrubber, OCI argv, and scheduler."""

    def __init__(self, rt: CompanyRuntime, tmp_path: pathlib.Path, llm_url: str) -> None:
        self.rt = rt
        self.tmp_path = tmp_path
        self.rt.llm_proxy = LlmBudgetProxy(
            ssrf_policy=rt.ssrf_policy,
            scrubber=rt.scrubber,
            base_url_overrides={"openai": llm_url},
        )
        self.agent_id = ""
        self.secret_vals = {
            1: "sk-llm-version-one-secret-0001",
            2: "sk-llm-version-two-secret-0002",
        }
        self.run_ids: dict[str, str] = {}
        self.work_recs: dict[str, object] = {}
        self.agent_rec: object | None = None
        self.mcp_tokens: dict[str, str] = {}
        self.llm_tokens: dict[str, str] = {}
        self.active_ver = 1

    async def setup(self) -> None:
        await init_company(self.rt, name="Containment MBT")
        agent = create_agent(
            self.rt,
            slug="eng",
            name="Eng",
            mandate="Run",
            harness="codex",
            model="gpt-4o-mini",
            max_concurrent_runs=4,
        )
        self.agent_id = agent.agent_id
        self.agent_rec = agent
        upsert_secret(self.rt, slug="openai", scope="llm_provider", plaintext=self.secret_vals[1])
        # Verify strict scope separation between connector and llm_provider secrets
        upsert_secret(
            self.rt, slug="conn_only_sec", scope="connector", plaintext="conn-secret-value-999"
        )
        assert _resolve_llm_secret(self.rt, "conn_only_sec") is None
        bad_conn = create_connector(
            self.rt,
            slug="scope_check",
            kind="http",
            base_url="https://api.scope.example",
            allowed_methods=("GET",),
            allowed_paths=("/v1/**",),
        )
        # Binding an llm_provider secret to a connector must fail closed
        llm_row = self.rt.db.fetchone(
            "SELECT secret_id FROM secrets WHERE slug = 'openai' AND scope = 'llm_provider'"
        )
        assert llm_row is not None
        with self.rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE connectors SET secret_id = ? WHERE connector_id = ?",
                (str(llm_row["secret_id"]), bad_conn.connector_id),
            )
        from sourdough.company.runtime import row_to_connector

        c_row = self.rt.db.fetchone(
            "SELECT * FROM connectors WHERE connector_id = ?", (bad_conn.connector_id,)
        )
        assert c_row is not None
        with pytest.raises(ForbiddenError) as exc_scope:
            _load_connector_secret(self.rt, row_to_connector(dict(c_row)))
        assert exc_scope.value.code == "connector_secret_invalid"

    def _verify_oci_containment_argv(
        self, *, run_id: str, work_id: str, mcp_token: str, llm_token: str
    ) -> None:
        spec = WorkerRunSpec(
            run_id=run_id,
            work_id=work_id,
            agent_id=self.agent_id,
            agent_slug="eng",
            harness="codex",
            harness_options=(),
            model="gpt-4o-mini",
            mode="execute",
            prompt="check",
            work_dir=self.tmp_path,
            company_clone_dir=None,
            worker_plane_url="http://127.0.0.1:4311",
            mcp_token=mcp_token,
            llm_proxy_token=llm_token,
            llm_provider="openai",
            log_path=self.tmp_path / f"{run_id}.jsonl",
            timeout_seconds=60,
            trace_id="0" * 32,
            writable=True,
            internal_network="none",
        )
        inv = CodexHarnessDriver().prepare_invocation(
            spec, GuestPaths(work_dir="/workspace", config_dir="/run/sourdough", tmp_dir="/tmp")
        )
        oci = OciSandboxProvider(company_id="mbt", docker_bin="python3", user="65532:65532")
        argv = oci.build_run_argv(
            container_name=f"sd-mbt-{run_id[-8:]}",
            work_dir=self.tmp_path,
            command=inv.command,
            writable=True,
            network="none",
            env=dict(inv.env),
        )
        assert "--read-only" in argv
        assert "--cap-drop=ALL" in argv
        assert "--security-opt=no-new-privileges" in argv
        assert mcp_token not in " ".join(argv)
        assert llm_token not in " ".join(argv)
        assert self.secret_vals[self.active_ver] not in " ".join(argv)

    def _spawn_run(self, target: str) -> None:
        create_work(
            self.rt,
            title=f"Run {target}",
            instructions="Execute",
            origin="founder",
            trust_level="founder",
            agent_id=self.agent_id,
            partition_key=f"p_{target}",
        )
        claimed = _claim_next_work_for_run(self.rt)
        assert claimed is not None
        work, agent, rid, _ = claimed
        mtok, ltok = new_ephemeral_token(), new_ephemeral_token()
        self._verify_oci_containment_argv(
            run_id=rid, work_id=work.work_id, mcp_token=mtok, llm_token=ltok
        )
        self.rt.scrubber.register_run(rid)
        self.rt.mcp_tokens.register(
            ActiveRunContext(
                token=mtok,
                run_id=rid,
                work_id=work.work_id,
                agent_id=agent.agent_id,
                agent_slug=agent.slug,
                workspace_id=work.workspace_id,
                workspace_slug="company",
                mode="execute",
                base_sha="a" * 40,
                work_clone_dir=self.tmp_path,
                company_clone_dir=None,
                trace_id="0" * 32,
            )
        )
        self.rt.llm_proxy.register_run(
            RegisteredProxyGrant(
                token=ltok,
                run_id=rid,
                work_id=work.work_id,
                agent_id=agent.agent_id,
                provider="openai",
                model="gpt-4o-mini",
                secret_plaintext=self.secret_vals[self.active_ver],
                budget_remaining_micros=5_000_000,
            )
        )
        self.run_ids[target] = rid
        self.work_recs[target] = work
        self.mcp_tokens[target] = mtok
        self.llm_tokens[target] = ltok

    async def _complete_or_kill(self, kind: str, target: str, outcome: str) -> None:
        from sourdough.domain.types import AgentRecord, WorkRecord

        rid = self.run_ids[target]
        work = cast("WorkRecord", self.work_recs[target])
        agent = cast("AgentRecord", self.agent_rec)
        if kind == "complete_run":
            if outcome == "exact_proxy":
                resp = await self.rt.llm_proxy.forward(
                    bearer_token=self.llm_tokens[target],
                    provider="openai",
                    inference_path="v1/responses",
                    body_bytes=json.dumps({"model": "gpt-4o-mini", "input": "hi"}).encode("utf-8"),
                )
                assert resp.status_code == 200
                assert resp.cost_basis == "exact_proxy"
                assert resp.cost_micros is not None
                assert resp.cost_micros >= 0
                res = WorkerRunResult(
                    exit_code=0,
                    usage=resp.usage,
                    cost_micros=resp.cost_micros,
                    cost_basis=resp.cost_basis,
                )
            else:
                usage = TokenUsage(input_tokens=1000, cached_input_tokens=0, output_tokens=200)
                cost_micros, cost_basis = calculate_cost_micros(
                    model="unknown-frontier-99", provider="openai", usage=usage, exact_source=True
                )
                assert cost_basis == "unpriced_tokens"
                assert cost_micros is None
                res = WorkerRunResult(
                    exit_code=0,
                    usage=usage,
                    cost_micros=cost_micros,
                    cost_basis=cost_basis,
                )
            _finalize_run(self.rt, work=work, agent=agent, run_id=rid, trace_id="0" * 32, res=res)
        else:
            res = WorkerRunResult(
                exit_code=-9,
                usage=TokenUsage(),
                cost_micros=None,
                cost_basis="unknown_killed",
                killed=True,
            )
            _finalize_run(self.rt, work=work, agent=agent, run_id=rid, trace_id="0" * 32, res=res)
        self.rt.mcp_tokens.revoke_run(rid)
        self.rt.llm_proxy.revoke_run(rid)
        self.rt.scrubber.finish_run(rid)

    async def _step_node_lifecycle(self, kind: str) -> None:
        if kind == "pause_0ms":
            await pause_company(self.rt, reason="MBT 0ms pause")
            for rid in self.run_ids.values():
                self.rt.scrubber.finish_run(rid)
        elif kind == "resume_company":
            await resume_company(self.rt)
        elif kind == "host_crash":
            self.rt.mcp_tokens.revoke_all()
            self.rt.llm_proxy.revoke_all()
        elif kind == "startup_reap":
            await start_recover(self.rt)
            for rid in self.run_ids.values():
                self.rt.scrubber.finish_run(rid)

    async def apply_step(self, st: dict[str, object]) -> None:
        op = cast("dict[str, str]", st["lastOp"])
        kind, target, outcome = op["kind"], op["target"], op["outcome"]
        if kind == "spawn_run":
            self._spawn_run(target)
        elif kind in {"complete_run", "kill_run"}:
            await self._complete_or_kill(kind, target, outcome)
        elif kind == "reject_stale_token":
            with pytest.raises(UnauthorizedError):
                self.rt.mcp_tokens.authenticate(self.mcp_tokens[target])
            with pytest.raises(UnauthorizedError):
                await self.rt.llm_proxy.forward(
                    bearer_token=self.llm_tokens[target],
                    provider="openai",
                    inference_path="v1/responses",
                    body_bytes=b'{"model":"gpt-4o-mini"}',
                )
        elif kind == "rotate_secret":
            self.active_ver += 1
            upsert_secret(
                self.rt,
                slug="openai",
                scope="llm_provider",
                plaintext=self.secret_vals[self.active_ver],
            )
        elif kind == "drain_scrubber":
            assert self.rt.scrubber.contains_secret(self.secret_vals[self.active_ver])
            if self.active_ver > 1:
                # Zero in-flight runs hold v1 -> pre-rotation value must be drained from scrubber!
                assert not self.rt.scrubber.contains_secret(self.secret_vals[1])
        else:
            await self._step_node_lifecycle(kind)

    def assert_parity(self, st: dict[str, object]) -> None:
        assert get_company(self.rt).status == str(st["companyStatus"])
        live_mcp = as_str_set(st["liveMcpTokens"])
        for r_key, tok in self.mcp_tokens.items():
            if r_key in live_mcp:
                assert self.rt.mcp_tokens.authenticate(tok).run_id == self.run_ids[r_key]
            else:
                with pytest.raises(UnauthorizedError):
                    self.rt.mcp_tokens.authenticate(tok)
        assert self.rt.scrubber.contains_secret(self.secret_vals[self.active_ver])
        run_states = as_str_map(st["runState"])
        run_start_vers = as_int_map(st["runStartSecretVer"])
        for r_key, r_state in run_states.items():
            if r_state == "RRunning":
                assert self.rt.scrubber.contains_secret(self.secret_vals[run_start_vers[r_key]])
        held_vers = as_int_set(st["scrubberHeldVers"])
        assert self.active_ver in held_vers
        run_bases = as_str_map(st["runCostBasis"])
        run_costs = as_int_map(st["runCostMicros"])
        for r_key, rid in self.run_ids.items():
            row = self.rt.db.fetchone(
                "SELECT cost_micros, cost_basis, input_tokens, output_tokens "
                "FROM runs WHERE run_id = ?",
                (rid,),
            )
            assert row is not None
            if run_states[r_key] == "RKilled":
                assert str(row["cost_basis"]) == "unknown_killed"
                assert row["cost_micros"] is None
            elif run_states[r_key] == "RCompleted":
                assert str(row["cost_basis"]) == _BASIS_MAP[run_bases[r_key]]
                if run_costs[r_key] == -1:
                    assert row["cost_micros"] is None
                    assert int(row["input_tokens"]) + int(row["output_tokens"]) > 0


@pytest.mark.formal_mbt
def test_runtime_containment_all_trace_slots_exported() -> None:
    """Confirm every random + milestone ITF trace was freshly exported by Quint."""
    verify_target_slots_present(TARGET.name)


@pytest.mark.formal_mbt
@pytest.mark.asyncio
@pytest.mark.parametrize("slot", trace_slot_names(TARGET))
async def test_runtime_containment_itf_conformance(slot: str, tmp_path: pathlib.Path) -> None:
    """Replay Quint `runtime_containment.qnt` trace against real proxy, scrubber, OCI, scheduler."""
    states = load_trace_states(TARGET.name, slot)
    srv, llm_url = _start_llm_stub_server()
    rt, _ = make_mbt_runtime(tmp_path, allow_loopback=True)
    try:
        harness = _ContainmentHarness(rt, tmp_path, llm_url)
        await harness.setup()
        for st in states[1:]:
            await harness.apply_step(st)
            harness.assert_parity(st)
    finally:
        rt.db.close()
        srv.shutdown()
        srv.server_close()

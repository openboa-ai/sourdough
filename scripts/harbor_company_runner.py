"""Headless Sourdough Company OS runner bridging one Harbor container trial.

Runs a genuine Sourdough Company (`CompanyService`, `MergeGate`, `Scheduler`,
`McpToolServer`, SQLite WAL, bare `workspace.git`, and Worker Plane `/mcp`)
against an authenticated loopback bridge exposed by `adapters/harbor/sourdough_harbor.py`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import datetime
import json
import os
import pathlib
import shlex
import signal
import socket
import sys
import tempfile
import time
from typing import TYPE_CHECKING, Final, Literal

import httpx
import uvicorn
from pydantic import BaseModel, ConfigDict, Field

from sourdough.api.worker import build_worker_plane_app
from sourdough.company.company import CompanyService
from sourdough.company.mcp_tools import McpToolServer
from sourdough.company.merge_gate import MergeGate, MergeGateResult
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.company.scheduler import Scheduler
from sourdough.company.tasks import create_task
from sourdough.domain.clock import SystemClock
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.domain.types import WorkerSessionRequest, WorkerSessionResult
from sourdough.platform.containment import HostOsSandboxProvider
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.harness_cli import UsageAccumulator
from sourdough.platform.llm_codec import DEFAULT_MODEL_RATES
from sourdough.platform.secrets import LocalAesGcmSecretStore, PemStreamScrubber, SecretScrubber

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.domain.types import CostBasis

AuthEnvKey = Literal["CODEX_API_KEY", "OPENAI_API_KEY"]

_DELIVERABLE_REMOTE_PATH: Final[str] = "/tmp/sourdough-deliverable/deliverable.md"
_REVIEW_REMOTE_PATH: Final[str] = "/tmp/sourdough-review/deliverable.md"
_TERMINAL_STATUSES: Final[frozenset[str]] = frozenset({"done", "failed", "cancelled"})
_STALL_STATUSES: Final[frozenset[str]] = frozenset({"blocked_proposal", "waiting_children"})
_COMPANY_CHARTER: Final[str] = (
    "# Harbor Sovereign Company Charter\n\n"
    "## Core Operating Law — Reality Decides\n"
    "- Verify every output, file, calculation, edge case, and external state against reality.\n"
    "- Never fabricate results, claim unverified checks, or approve invalid records.\n"
    "- Operate autonomously from direct evidence; do not open founder decision proposals.\n"
)


class HarborRunnerConfig(BaseModel):
    """Validated JSON configuration passed from `SourdoughHarborAgent` (zero raw secrets)."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    instruction: str = Field(min_length=1)
    model: str = Field(min_length=1)
    bridge_url: str = Field(min_length=1)
    worker_bind_host: str = "0.0.0.0"
    worker_advertise_host: str = "host.docker.internal"
    remote_codex_home: str = "/installed-agent/_codex_home"
    logs_dir: str = Field(min_length=1)
    summary_path: str = Field(min_length=1)
    base_codex_config: dict[str, object] = Field(default_factory=dict)
    clear_auth_env_vars: tuple[AuthEnvKey, ...] = ()
    reasoning_effort: str | None = None
    reasoning_summary: str | None = None
    dangerously_bypass_hook_trust: bool = False
    max_review_rounds: int = Field(default=2, ge=0, le=5)
    session_timeout_seconds: int = Field(default=480, ge=30, le=3600)
    max_wall_seconds: int = Field(default=1500, ge=30, le=14400)


class _NoSignalServer(uvicorn.Server):
    """Uvicorn server that delegates signal handling to the runner event loop."""

    def install_signal_handlers(self) -> None:
        return


def _as_opt_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


class HarborBridgeClient:
    """Authenticated async client for Harbor's loopback container execution bridge."""

    def __init__(self, *, bridge_url: str, bridge_token: str) -> None:
        """Bind bridge base URL and CSPRNG Bearer token."""
        self._base = bridge_url.rstrip("/")
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {bridge_token}"},
            timeout=httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0),
        )

    async def aclose(self) -> None:
        """Close underlying HTTP connection pool."""
        await self._client.aclose()

    async def exec_command(
        self, *, command: str, env: Mapping[str, str] | None = None, timeout_sec: int | None = None
    ) -> tuple[int, str, str]:
        """Execute a command inside the Harbor container without raising HTTP exceptions."""
        read_to = float(timeout_sec + 30) if timeout_sec is not None else 600.0
        try:
            resp = await self._client.post(
                f"{self._base}/exec",
                json={"command": command, "env": dict(env or {}), "timeout_sec": timeout_sec},
                timeout=httpx.Timeout(connect=10.0, read=read_to, write=30.0, pool=10.0),
            )
        except httpx.TimeoutException as exc:
            return 124, "", f"Bridge /exec timed out: {exc}"
        except httpx.HTTPError as exc:
            return 1, "", f"Bridge /exec transport error: {exc}"
        if resp.status_code != 200:
            return 1, "", f"Bridge /exec returned HTTP {resp.status_code}: {resp.text[:500]}"
        try:
            body = resp.json()
        except ValueError as exc:
            return 1, "", f"Invalid bridge /exec JSON response: {exc}"
        if not isinstance(body, dict):
            return 1, "", "Invalid bridge /exec JSON payload."
        rc = _as_opt_int(body.get("return_code"))
        return (1 if rc is None else rc), _as_str(body.get("stdout")), _as_str(body.get("stderr"))

    async def _post_ok(self, endpoint: str, payload: Mapping[str, object], label: str) -> None:
        try:
            (
                await self._client.post(f"{self._base}{endpoint}", json=dict(payload))
            ).raise_for_status()
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Bridge {endpoint} failed for {label}: {exc}") from exc

    async def upload_text(self, *, content: str, remote_path: str, filename: str) -> None:
        """Upload UTF-8 text into the container with private ownership/permissions."""
        pl = {"content": content, "remote_path": remote_path, "filename": filename}
        await self._post_ok("/upload_text", pl, remote_path)

    async def upload_toml(self, *, config: Mapping[str, object], remote_path: str) -> None:
        """Serialize and upload a TOML config dict via Harbor's native TOML encoder."""
        await self._post_ok(
            "/upload_toml", {"config": dict(config), "remote_path": remote_path}, remote_path
        )

    async def download_text(self, *, remote_path: str) -> str | None:
        """Download UTF-8 text from the container, returning None when absent."""
        try:
            resp = await self._client.post(
                f"{self._base}/download_text", json={"remote_path": remote_path}
            )
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPError, ValueError:
            return None
        raw = body.get("content") if isinstance(body, dict) and body.get("exists") is True else None
        return raw if isinstance(raw, str) else None


def _load_review_findings(company: CompanyService, parent_task_id: str) -> list[dict[str, object]]:
    sql = (
        "SELECT f.severity, f.title, f.summary, f.evidence_json FROM findings f JOIN tasks rt "
        "ON rt.task_id = f.task_id WHERE rt.parent_task_id = ? AND rt.mode = 'review' "
        "AND f.status != 'dismissed' ORDER BY f.created_at ASC, f.finding_id ASC"
    )
    with company.db.read_tx() as tx:
        rows, _ = tx.fetch_bounded(sql, (parent_task_id,), limit=20)
    return rows


class HarborDeliverableMergeGate(MergeGate):
    """Real `MergeGate` syncing container deliverable summaries into `clone_dir/deliverable.md`."""

    def __init__(
        self,
        *,
        company: CompanyService,
        sandbox: HostOsSandboxProvider,
        bridge: HarborBridgeClient,
        max_review_rounds: int,
    ) -> None:
        """Bind real `MergeGate` with container bridge and review-round ceiling."""
        super().__init__(company=company, sandbox=sandbox)
        self._svc, self._bridge, self._max_review_rounds = company, bridge, max_review_rounds
        self._submit_seq = 0

    def has_peer_approval(self, task_id: str, author_agent_id: str, checked_sha: str) -> bool:
        """Return whether a distinct active reviewer approved `checked_sha`."""
        return bool(checked_sha) and self._has_peer_approval(task_id, author_agent_id, checked_sha)

    def _escalate_if_review_cap_reached(self, task_id: str) -> None:
        if self._max_review_rounds <= 0:
            return
        with self._svc.db.read_tx() as tx:
            done = tx.fetch_int(
                "SELECT COUNT(*) FROM tasks WHERE parent_task_id = ? "
                "AND mode = 'review' AND status IN ('done', 'failed')",
                (task_id,),
            )
        policy_obj = self._svc.get_company().get("policy")
        if (
            done >= self._max_review_rounds
            and isinstance(policy_obj, dict)
            and policy_obj.get("require_non_author_review_paths")
        ):
            raw_own = policy_obj.get("require_owner_approval_paths")
            own = list(raw_own) if isinstance(raw_own, list) else []
            if "deliverable.md" not in own:
                own.append("deliverable.md")
                self._svc.update_policy({**policy_obj, "require_owner_approval_paths": own})

    async def submit_from_worker(
        self,
        *,
        session_id: str,
        task_id: str,
        clone_dir: pathlib.Path,
        summary: str,
        expected_update_seq: int,
    ) -> MergeGateResult:
        """Sync container deliverable into `clone_dir` unless finalizing a peer-approved SHA."""
        with self._svc.db.read_tx() as tx:
            row = tx.fetchone(
                "SELECT agent_id, base_sha, latest_update_seq FROM tasks WHERE task_id = ?",
                (task_id,),
            )
        agent_id, base_sha = (str(row["agent_id"]), str(row["base_sha"] or "")) if row else ("", "")
        live_seq = _as_opt_int(row["latest_update_seq"]) if row else None
        if (
            not self.has_peer_approval(task_id, agent_id, base_sha)
            and live_seq == expected_update_seq
            and not self._svc.scrubber.contains_secret(summary)
        ):
            self._submit_seq += 1
            extra = await self._bridge.download_text(remote_path=_DELIVERABLE_REMOTE_PATH)
            body = (
                f"<!-- revision: {self._submit_seq} -->\n## Builder Summary\n\n{summary.strip()}\n"
            )
            if extra and extra.strip():
                body += f"\n## Builder Evidence Note\n\n{extra.strip()}\n"
            (clone_dir / "deliverable.md").write_text(body, encoding="utf-8")
            self._escalate_if_review_cap_reached(task_id)
        return await super().submit_from_worker(
            session_id=session_id,
            task_id=task_id,
            clone_dir=clone_dir,
            summary=summary,
            expected_update_seq=expected_update_seq,
        )


def _build_session_codex_config(
    cfg: HarborRunnerConfig, request: WorkerSessionRequest
) -> dict[str, object]:
    base = cfg.base_codex_config
    if request.mode == "review":
        keep = (
            "model_provider",
            "model_providers",
            "model_reasoning_effort",
            "model_reasoning_summary",
        )
        merged: dict[str, object] = {k: copy.deepcopy(base[k]) for k in keep if k in base}
        raw_f = base.get("features")
        feats = {
            k: raw_f[k]
            for k in ("code_mode", "code_mode_only", "code_mode_host")
            if isinstance(raw_f, dict) and k in raw_f
        }
        feats["use_legacy_landlock"] = True
        merged.update({"features": feats, "sandbox_mode": "read-only", "approval_policy": "never"})
        servers: dict[str, object] = {}
    else:
        merged = copy.deepcopy(base)
        raw_s = merged.get("mcp_servers")
        servers = dict(raw_s) if isinstance(raw_s, dict) else {}
    if cfg.reasoning_effort:
        merged["model_reasoning_effort"] = cfg.reasoning_effort
    if cfg.reasoning_summary:
        merged["model_reasoning_summary"] = cfg.reasoning_summary
    servers["sourdough"] = {
        "url": request.mcp_url,
        "bearer_token_env_var": "SOURDOUGH_MCP_TOKEN",
        "tools": {t: {"approval_mode": "approve"} for t in request.allowed_mcp_tools},
    }
    merged["mcp_servers"] = servers
    return merged


def _write_summary_atomic(summary_path: pathlib.Path, payload: Mapping[str, object]) -> None:
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".sd-summary-", dir=str(summary_path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        tmp_path.replace(summary_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _compose_container_prompt(
    *,
    cfg: HarborRunnerConfig,
    request: WorkerSessionRequest,
    company: CompanyService,
    review_findings: Sequence[Mapping[str, object]],
) -> str:
    if request.mode == "review":
        with company.db.read_tx() as tx:
            row = tx.fetchone("SELECT target_sha FROM tasks WHERE task_id = ?", (request.task_id,))
        sha = str(row["target_sha"] or "") if row else ""
        return (
            f"{request.prompt.strip()}\n\n## Original Task Specification\n\n"
            f"{cfg.instruction.strip()}\n\n## Clean-Room Verifier Protocol\n"
            f"- Read builder summary at `{_REVIEW_REMOTE_PATH}`; ignore internal task metadata.\n"
            "- Audit every spec requirement read-only vs live container files, tests, service/MCP "
            "state, and required submission commands; never edit files or call write tools.\n"
            "- Missing/defective -> `sourdough_record_finding(severity='critical', "
            f"reviewed_sha='{sha}', outcome='changes_requested')` with concrete reproduction.\n"
            f"- Verified -> `sourdough_record_finding(severity='info', reviewed_sha='{sha}', "
            "outcome='approved')` with verbatim evidence.\n"
        )
    flines = [
        f"### [{it.get('severity')}] {it.get('title')}\n{str(it.get('summary') or '').strip()}"
        for it in review_findings
    ]
    fblock = (
        "\n\n## Independent Clean-Room Review Findings (Fix Before Resubmitting)\n"
        + "\n".join(flines)
        + "\n"
        if flines
        else ""
    )
    return (
        f"{request.prompt.strip()}{fblock}\n## Container Execution & Submission Protocol\n"
        "- Complete every requirement in the container, including all files, sub-tasks, and any "
        "task-specific submission CLI/API calls (`sourdough_submit` does NOT replace them).\n"
        f"- Optionally write a verification manifest to `{_DELIVERABLE_REMOTE_PATH}`.\n"
        "- When verified complete, call `sourdough_submit` (`summary`, `expected_update_seq`).\n"
    )


def _aggregate_usage(
    sessions: Sequence[Mapping[str, object]],
    observed: Mapping[str, tuple[int, int, int, int | None]],
) -> tuple[int, int, int, int | None]:
    in_tok = cache_tok = out_tok = cost_sum = 0
    cost_unknown = False
    for row in sessions:
        obs = observed.get(str(row.get("session_id") or ""))
        vals = [
            _as_opt_int(row.get(k))
            for k in ("input_tokens", "cached_input_tokens", "output_tokens", "cost_micros")
        ]
        if obs is not None:
            vals = [obs[i] if vals[i] is None else vals[i] for i in range(4)]
        in_tok, cache_tok, out_tok = (
            in_tok + (vals[0] or 0),
            cache_tok + (vals[1] or 0),
            out_tok + (vals[2] or 0),
        )
        if vals[3] is None:
            cost_unknown = True
        else:
            cost_sum += vals[3]
    return in_tok, cache_tok, out_tok, (None if cost_unknown else cost_sum)


def _collect_company_summary(
    company: CompanyService,
    root_task_id: str,
    model: str,
    started_mono: float,
    observed: Mapping[str, tuple[int, int, int, int | None]],
) -> dict[str, object]:
    with company.db.read_tx() as tx:
        root = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (root_task_id,))
        sessions, _ = tx.fetch_bounded(
            "SELECT session_id, task_id, agent_id, mode, status, exit_code, input_tokens, "
            "cached_input_tokens, output_tokens, cost_micros, cost_basis, summary "
            "FROM sessions ORDER BY started_at ASC, session_id ASC",
            limit=200,
        )
        findings, _ = tx.fetch_bounded(
            "SELECT finding_id, task_id, severity, title, summary, evidence_json "
            "FROM findings ORDER BY created_at ASC, finding_id ASC",
            limit=100,
        )
    in_tok, cache_tok, out_tok, cost_m = _aggregate_usage(sessions, observed)
    return {
        "model": model,
        "root_task_id": root_task_id,
        "root_task_status": str(root["status"]) if root else "unknown",
        "rollback_sha": root.get("rollback_sha") if root else None,
        "elapsed_seconds": round(max(0.0, time.monotonic() - started_mono), 3),
        "input_tokens": in_tok,
        "cached_input_tokens": cache_tok,
        "output_tokens": out_tok,
        "cost_micros": cost_m,
        "cost_usd": round(cost_m / 1_000_000, 6) if cost_m is not None else None,
        "session_count": len(sessions),
        "completed_sessions": sum(1 for s in sessions if s.get("status") != "running"),
        "builder_sessions": sum(1 for s in sessions if s.get("mode") == "standard"),
        "review_sessions": sum(1 for s in sessions if s.get("mode") == "review"),
        "sessions": sessions,
        "findings": findings,
    }


def _verify_mcp_merge_response(payload: object) -> tuple[bool, str]:
    if not isinstance(payload, dict):
        return False, "Non-object JSON-RPC response from /mcp."
    if payload.get("error") is not None:
        return False, f"JSON-RPC error: {payload['error']}"
    res = payload.get("result")
    if not isinstance(res, dict) or res.get("isError") is True:
        return False, f"sourdough_submit error: {res!r}"
    st = res.get("structuredContent")
    if not isinstance(st, dict) or st.get("status") != "merged":
        return False, f"Expected merged status, got {st!r}"
    return True, "Finalized peer-approved deliverable into main."


class HarborBridgeWorker:
    """`WorkerPort` executing real Sourdough worker sessions inside the Harbor container."""

    def __init__(
        self,
        cfg: HarborRunnerConfig,
        company: CompanyService,
        merge_gate: HarborDeliverableMergeGate,
        bridge: HarborBridgeClient,
        scrubber: SecretScrubber,
        local_mcp_url: str,
        started_mono: float,
    ) -> None:
        """Bind runner config, real `CompanyService`, `MergeGate`, bridge, and `/mcp` URL."""
        self._cfg, self._company, self._mg, self._bridge = cfg, company, merge_gate, bridge
        self._scrubber, self._local_mcp_url, self._started_mono = (
            scrubber,
            local_mcp_url,
            started_mono,
        )
        self._killed: set[str] = set()
        self._active_execs: dict[str, asyncio.Task[tuple[int, str, str]]] = {}
        self._exec_done: dict[str, asyncio.Event] = {}
        self._codex_bin, self._codex_dir, self._codex_sha = "codex", "", ""
        self._node_bin, self._node_sha = "", ""
        self.observed_tokens: dict[str, tuple[int, int, int, int | None]] = {}

    async def snapshot_codex_runtime(self) -> None:
        """Resolve and hash container Codex/Node binaries once before any builder runs."""
        probe = (
            "if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; "
            "cb=$(command -v codex 2>/dev/null || true); "
            "nb=$(command -v node 2>/dev/null || true); "
            'cs=""; ns=""; '
            '[ -n "$cb" ] && cs=$(sha256sum "$cb" 2>/dev/null | cut -d" " -f1 || true); '
            '[ -n "$nb" ] && ns=$(sha256sum "$nb" 2>/dev/null | cut -d" " -f1 || true); '
            'printf \'%s\\t%s\\t%s\\t%s\\n\' "$cb" "$cs" "$nb" "$ns"'
        )
        rc, out, _ = await self._bridge.exec_command(command=probe, timeout_sec=15)
        if rc != 0 or "\t" not in out:
            return
        parts = [p.strip() for p in out.strip().splitlines()[-1].split("\t")]
        if len(parts) != 4:
            return
        cb, cs, nb, ns = parts
        if cb.startswith("/"):
            self._codex_bin, self._codex_dir = cb, pathlib.PurePosixPath(cb).parent.as_posix()
        if len(cs) == 64:
            self._codex_sha = cs
        if nb.startswith("/") and len(ns) == 64:
            self._node_bin, self._node_sha = nb, ns

    async def _verify_review_runtime_integrity(self) -> str | None:
        pairs = ((self._codex_sha, self._codex_bin), (self._node_sha, self._node_bin))
        checks = [
            f'printf "%s  %s\\n" {shlex.quote(sha)} {shlex.quote(path)}'
            for sha, path in pairs
            if sha and path.startswith("/")
        ]
        if not checks:
            return None
        rc, _, err = await self._bridge.exec_command(
            command=f"({'; '.join(checks)}) | sha256sum -c --status -", timeout_sec=15
        )
        return None if rc == 0 else f"Reviewer binary integrity mismatch (rc={rc}): {err[:200]}"

    def _check_approved_fast_path(self, request: WorkerSessionRequest) -> int | None:
        if request.mode != "standard":
            return None
        with self._company.db.read_tx() as tx:
            row = tx.fetchone(
                "SELECT base_sha, latest_update_seq FROM tasks WHERE task_id = ?",
                (request.task_id,),
            )
        if row is None or not self._mg.has_peer_approval(
            request.task_id, request.agent_id, str(row["base_sha"] or "")
        ):
            return None
        return _as_opt_int(row["latest_update_seq"]) or 0

    async def _finalize_peer_approved(
        self, request: WorkerSessionRequest, expected_seq: int
    ) -> WorkerSessionResult:
        args = {
            "summary": "Finalizing peer-approved deliverable.",
            "expected_update_seq": expected_seq,
        }
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "sourdough_submit", "arguments": args},
        }
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                hdrs = {"Authorization": f"Bearer {request.mcp_token}"}
                resp = await client.post(self._local_mcp_url, headers=hdrs, json=rpc)
                resp.raise_for_status()
                parsed = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            return WorkerSessionResult(
                1, self._scrubber.scrub_text(f"Peer-approved finalize failed: {exc}")[:2000]
            )
        ok, detail = _verify_mcp_merge_response(parsed)
        safe = self._scrubber.scrub_text(detail)[:2000]
        lp = pathlib.Path(request.log_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(
            json.dumps({"event": "peer_approved_finalize", "ok": ok, "detail": safe}) + "\n"
        )
        self.observed_tokens[request.session_id] = (0, 0, 0, 0)
        return WorkerSessionResult(0 if ok else 1, safe, 0, 0, 0, 0, "harness_reported")

    async def _stage_session_files(
        self, request: WorkerSessionRequest, prompt: str
    ) -> tuple[str, dict[str, str]]:
        is_rev = request.mode == "review"
        rev_home = f"/tmp/sourdough-home-{request.session_id}"
        codex_home = f"{rev_home}/codex" if is_rev else self._cfg.remote_codex_home.rstrip("/")
        if is_rev:
            src_auth = shlex.quote(f"{self._cfg.remote_codex_home.rstrip('/')}/auth.json")
            q_rh, q_ch = shlex.quote(rev_home), shlex.quote(codex_home)
            await self._bridge.exec_command(
                command=(
                    f"mkdir -p -m 700 {q_rh} {q_ch}; "
                    f"if [ ! -L {src_auth} ] && [ -f {src_auth} ]; then "
                    f"cp -P {src_auth} {q_ch}/auth.json && chmod 600 {q_ch}/auth.json; fi"
                ),
                timeout_sec=15,
            )
            deliv = pathlib.Path(request.clone_dir) / "deliverable.md"
            text = deliv.read_text(encoding="utf-8") if deliv.is_file() else "(empty)\n"
            await self._bridge.upload_text(
                content=text, remote_path=_REVIEW_REMOTE_PATH, filename="deliverable.md"
            )
        else:
            await self._bridge.exec_command(
                command=f"rm -f {shlex.quote(_DELIVERABLE_REMOTE_PATH)}", timeout_sec=15
            )
        await self._bridge.upload_toml(
            config=_build_session_codex_config(self._cfg, request),
            remote_path=f"{codex_home}/config.toml",
        )
        prompt_remote = f"/tmp/sourdough-prompt-{request.session_id}.txt"
        await self._bridge.upload_text(
            content=prompt, remote_path=prompt_remote, filename="prompt.txt"
        )
        env = {"CODEX_HOME": codex_home, "SOURDOUGH_MCP_TOKEN": request.mcp_token}
        if self._codex_dir or is_rev:
            base_p = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            env["PATH"] = f"{self._codex_dir}:{base_p}" if self._codex_dir else base_p
        if is_rev:
            env["HOME"], env["NODE_OPTIONS"], env["NODE_PATH"] = rev_home, "", ""
        return prompt_remote, env

    def _parse_and_log_output(
        self, request: WorkerSessionRequest, *, rc: int, stdout: str, stderr: str
    ) -> WorkerSessionResult:
        ephemeral = SecretScrubber([request.mcp_token])

        def _scrub(text: str) -> str:
            return self._scrubber.scrub_text(ephemeral.scrub_text(text))

        stream_scrub = PemStreamScrubber(ephemeral, self._scrubber).scrub_line
        acc = UsageAccumulator(
            request.harness,
            model=request.model,
            rate_cards=DEFAULT_MODEL_RATES,
            summary_scrub=_scrub,
        )
        log_path = pathlib.Path(request.log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8") as fh:
            for line in stdout.splitlines():
                acc.ingest_line(line)
                fh.write(stream_scrub(line) + "\n")
            for line in stderr.splitlines():
                fh.write(stream_scrub(line) + "\n")
        cost = acc.reported_cost_micros
        if cost is None and acc.saw_usage and not acc.cost_unknown:
            cost = acc.cost_micros
        basis: CostBasis = "harness_reported" if cost is not None else "unknown_killed"
        in_t: int | None = acc.input_tokens if acc.saw_usage else None
        ca_t: int | None = acc.cached_tokens if acc.saw_usage else None
        ou_t: int | None = acc.output_tokens if acc.saw_usage else None
        if in_t is not None and ca_t is not None and ou_t is not None:
            self.observed_tokens[request.session_id] = (in_t, ca_t, ou_t, cost)
        raw_sum = _scrub(acc.last_summary) or _scrub(stderr)[-400:] or f"codex exited ({rc})"
        killed = request.session_id in self._killed
        return WorkerSessionResult(
            rc, raw_sum[:2000], in_t, ca_t, ou_t, cost, basis, rc == 124, killed
        )

    def _build_exec_cmd(
        self, request: WorkerSessionRequest, prompt_remote: str, env: Mapping[str, str]
    ) -> str:
        auth_part = "".join(f"{v}= " for v in self._cfg.clear_auth_env_vars)
        is_rev = request.mode == "review"
        q_pf = shlex.quote(f"/tmp/sourdough-pid-{request.session_id}.pid")
        q_pr = shlex.quote(prompt_remote)
        hook = "--dangerously-bypass-hook-trust " if self._cfg.dangerously_bypass_hook_trust else ""
        rev_flags = (
            "--sandbox read-only --ephemeral --enable use_legacy_landlock "
            '-c approval_policy="never" '
        )
        mode_flags = rev_flags if is_rev else f"--dangerously-bypass-approvals-and-sandbox {hook}"
        c_args = (
            f"{shlex.quote(self._codex_bin)} exec {mode_flags}"
            f"--skip-git-repo-check --model {shlex.quote(request.model)} --json "
            f"--enable unified_exec -- - < {q_pr}"
        )
        q_home = shlex.quote(env["HOME"]) if is_rev else ""
        prep = (
            f"mkdir -p -m 700 {q_home}; "
            if is_rev
            else ("" if self._codex_dir else "if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; ")
        )
        cleanup = f" {q_home}" if is_rev else ""
        return (
            f"pidfile={q_pf}; {prep}"
            f"if command -v setsid >/dev/null 2>&1; then {auth_part}setsid {c_args} & "
            f"else {auth_part}{c_args} & fi; "
            'child=$!; printf \'%s\\n\' "$child" > "$pidfile"; '
            f'wait "$child"; rc=$?; rm -rf "$pidfile" {q_pr}{cleanup}; exit "$rc"'
        )

    async def run_session(self, request: WorkerSessionRequest) -> WorkerSessionResult:
        """Execute one Sourdough session inside the Harbor container (or `$0` finalize)."""
        if request.session_id in self._killed:
            return WorkerSessionResult(exit_code=-9, summary="Killed before launch.", killed=True)
        if (approved_seq := self._check_approved_fast_path(request)) is not None:
            return await self._finalize_peer_approved(request, approved_seq)
        if request.mode == "review" and (
            tamper_err := await self._verify_review_runtime_integrity()
        ):
            return WorkerSessionResult(126, self._scrubber.scrub_text(tamper_err)[:2000])
        tid = request.task_id
        findings = _load_review_findings(self._company, tid) if request.mode == "standard" else []
        prompt = _compose_container_prompt(
            cfg=self._cfg, request=request, company=self._company, review_findings=findings
        )
        prompt_remote, env = await self._stage_session_files(request, prompt)
        cmd = self._build_exec_cmd(request, prompt_remote, env)
        rem = int(self._cfg.max_wall_seconds - (time.monotonic() - self._started_mono))
        to_sec = max(10, min(request.timeout_seconds, rem))
        exec_task = asyncio.create_task(
            self._bridge.exec_command(command=cmd, env=env, timeout_sec=to_sec)
        )
        done_ev = asyncio.Event()
        self._active_execs[request.session_id] = exec_task
        self._exec_done[request.session_id] = done_ev
        try:
            rc, stdout, stderr = await exec_task
        except asyncio.CancelledError:
            exec_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, OSError, RuntimeError):
                await exec_task
            raise
        finally:
            self._active_execs.pop(request.session_id, None)
            self._exec_done.pop(request.session_id, None)
            done_ev.set()
        return self._parse_and_log_output(request, rc=rc, stdout=stdout, stderr=stderr)

    async def kill_session(self, session_id: str) -> None:
        """Terminate remote container session process group and await termination."""
        self._killed.add(session_id)
        q_pidfile = shlex.quote(f"/tmp/sourdough-pid-{session_id}.pid")
        kill_cmd = (
            f"pf={q_pidfile}; i=0; "
            'while [ ! -s "$pf" ] && [ "$i" -lt 10 ]; do sleep 0.05; i=$((i+1)); done; '
            'if [ -s "$pf" ]; then p=$(cat "$pf"); '
            "for sig in TERM KILL; do "
            'kill -"$sig" -"$p" 2>/dev/null || true; kill -"$sig" "$p" 2>/dev/null || true; '
            'j=0; while kill -0 "$p" 2>/dev/null && [ "$j" -lt 20 ]; do '
            "sleep 0.1; j=$((j+1)); done; "
            'kill -0 "$p" 2>/dev/null || break; done; rm -f "$pf"; fi'
        )
        with contextlib.suppress(OSError, RuntimeError, TimeoutError):
            await self._bridge.exec_command(command=kill_cmd, timeout_sec=15)
        done_ev, exec_task = self._exec_done.get(session_id), self._active_execs.get(session_id)
        if done_ev is not None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(done_ev.wait(), timeout=3.0)
        if exec_task is not None and not exec_task.done():
            exec_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, OSError, RuntimeError):
                await exec_task


def _bind_ephemeral_socket(host: str) -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, 0))
        sock.settimeout(0.0)
        sock.listen(64)
        return sock, int(sock.getsockname()[1])
    except BaseException:
        sock.close()
        raise


def _is_terminal_or_stalled(company: CompanyService, root_task_id: str) -> bool:
    with company.db.read_tx() as tx:
        row = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (root_task_id,))
        if row is None or str(row["status"]) in _TERMINAL_STATUSES:
            return True
        active = tx.fetch_int("SELECT COUNT(*) FROM sessions WHERE status = 'running'")
        queued = tx.fetch_int("SELECT COUNT(*) FROM tasks WHERE status = 'queued'")
    return str(row["status"]) in _STALL_STATUSES and active == 0 and queued == 0


async def _wait_for_uvicorn_ready(server: uvicorn.Server, srv_task: asyncio.Task[None]) -> None:
    deadline = time.monotonic() + 10.0
    while not server.started:
        if srv_task.done():
            exc = srv_task.exception()
            raise RuntimeError(f"Worker Plane server failed: {exc or 'exited early'}") from exc
        if time.monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for Worker Plane server startup.")
        await asyncio.sleep(0.02)


async def _wait_for_root_task(
    company: CompanyService,
    scheduler: Scheduler,
    worker: HarborBridgeWorker,
    root_task_id: str,
    cfg: HarborRunnerConfig,
    summary_path: pathlib.Path,
    started_mono: float,
    stop_event: asyncio.Event,
) -> dict[str, object]:
    def _snap() -> dict[str, object]:
        return _collect_company_summary(
            company, root_task_id, cfg.model, started_mono, worker.observed_tokens
        )

    deadline, last_fp = started_mono + cfg.max_wall_seconds, None
    keys = (
        "session_count",
        "completed_sessions",
        "input_tokens",
        "output_tokens",
        "cost_micros",
        "root_task_status",
    )
    while True:
        summary = _snap()
        f = summary.get("findings")
        fp: tuple[object, ...] = (
            *(summary.get(k) for k in keys),
            len(f) if isinstance(f, list) else 0,
        )
        if fp != last_fp:
            _write_summary_atomic(summary_path, summary)
            last_fp = fp
        if _is_terminal_or_stalled(company, root_task_id):
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await scheduler.wait_idle(timeout_seconds=30.0)
            final = _snap()
            _write_summary_atomic(summary_path, final)
            return final
        if stop_event.is_set() or time.monotonic() >= deadline:
            with contextlib.suppress(OSError, RuntimeError, TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(scheduler.stop(), timeout=15.0)
            final = _snap()
            final["timed_out"] = True
            _write_summary_atomic(summary_path, final)
            return final
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=0.25)


async def _shutdown_resources(
    scheduler: Scheduler | None,
    worker_srv: _NoSignalServer | None,
    srv_task: asyncio.Task[None] | None,
    sync_handles: Sequence[socket.socket | CompanyDatabase | None],
    async_handles: Sequence[OutboundGateway | HarborBridgeClient | None],
) -> None:
    if scheduler is not None:
        with contextlib.suppress(OSError, RuntimeError, TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(scheduler.stop(), timeout=5.0)
    if worker_srv is not None:
        worker_srv.should_exit = True
    if srv_task is not None:
        try:
            await asyncio.wait_for(srv_task, timeout=5.0)
        except TimeoutError:
            srv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, OSError, RuntimeError):
                await srv_task
        except asyncio.CancelledError, OSError, RuntimeError:
            pass
    for h in sync_handles:
        with contextlib.suppress(OSError, RuntimeError):
            if h is not None:
                h.close()
    for ah in async_handles:
        with contextlib.suppress(OSError, RuntimeError):
            if ah is not None:
                await ah.aclose()


async def _bootstrap_company_and_task(company: CompanyService, cfg: HarborRunnerConfig) -> str:
    pol: dict[str, object] = {
        "daily_budget_micros": 500_000_000,
        "monthly_budget_micros": 5_000_000_000,
        "max_concurrent_sessions": 1,
        "session_timeout_seconds": cfg.session_timeout_seconds,
        "max_submit_attempts_per_session": 6,
        "max_failure_retries": 1,
        "require_non_author_review_paths": ["deliverable.md"] if cfg.max_review_rounds else [],
    }
    await company.init_company(name="Harbor Trial Company", charter_md=_COMPANY_CHARTER, policy=pol)
    for slug, name, role, globs in (
        ("builder", "Builder", "Solves the task and submits verified deliverables.", ("**",)),
        ("reviewer", "Clean-Room Reviewer", "Audits deliverables read-only vs reality.", ()),
    ):
        company.create_agent(
            slug=slug,
            name=name,
            harness="codex",
            model=cfg.model,
            role_summary=role,
            writable_path_globs=globs,
            daily_budget_micros=500_000_000,
        )
    root = await create_task(
        company,
        agent_id=None,
        agent_slug="builder",
        mode="standard",
        target_sha=None,
        priority=1,
        title="Solve Harbor Benchmark Task",
        instructions=cfg.instruction,
    )
    return str(root["task_id"])


async def run_company_trial(cfg: HarborRunnerConfig, *, bridge_token: str) -> dict[str, object]:
    """Boot a real Sourdough Company, execute the Harbor task end-to-end, and persist summary."""
    started_mono = time.monotonic()
    company_dir = pathlib.Path(cfg.logs_dir).resolve() / "company"
    company_dir.mkdir(parents=True, exist_ok=True)
    summary_path = pathlib.Path(cfg.summary_path).resolve()
    sync_h: list[socket.socket | CompanyDatabase] = []
    async_h: list[OutboundGateway | HarborBridgeClient] = []
    scheduler: Scheduler | None = None
    worker_srv: _NoSignalServer | None = None
    srv_task: asyncio.Task[None] | None = None
    stop_event, loop, sigs = asyncio.Event(), asyncio.get_running_loop(), []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop_event.set)
            sigs.append(sig)
    try:
        sock, port = _bind_ephemeral_socket(cfg.worker_bind_host)
        sync_h.append(sock)
        bh = cfg.worker_bind_host.strip()
        local_host = "127.0.0.1" if bh in {"", "0.0.0.0"} else cfg.worker_bind_host
        bridge = HarborBridgeClient(bridge_url=cfg.bridge_url, bridge_token=bridge_token)
        async_h.append(bridge)
        scrubber = SecretScrubber([bridge_token])
        db = CompanyDatabase(company_dir)
        sync_h.append(db)
        egress = OutboundGateway(scrubber=scrubber, is_production=False)
        async_h.append(egress)
        sandbox = HostOsSandboxProvider(company_dir=company_dir, is_production=False)
        company = CompanyService(
            db=db,
            git_ws=GitWorkspace(company_dir),
            secret_store=LocalAesGcmSecretStore(company_dir),
            scrubber=scrubber,
            clock=SystemClock(),
            ids=Uuid7IdGenerator(),
        )
        outbound = OutboundExecutor(company=company, egress=egress)
        mg = HarborDeliverableMergeGate(
            company=company, sandbox=sandbox, bridge=bridge, max_review_rounds=cfg.max_review_rounds
        )
        proposals = ProposalService(company=company, merge_gate=mg, outbound=outbound)
        mcp = McpToolServer(company=company, merge_gate=mg, proposals=proposals, outbound=outbound)
        worker = HarborBridgeWorker(
            cfg, company, mg, bridge, scrubber, f"http://{local_host}:{port}/mcp", started_mono
        )
        scheduler = Scheduler(
            company=company,
            merge_gate=mg,
            proposals=proposals,
            sandbox=sandbox,
            worker_factory=lambda _h: worker,
            mcp_registry=mcp,
            mcp_url=f"http://{cfg.worker_advertise_host}:{port}/mcp",
            tick_interval_seconds=0.2,
        )
        wapp = build_worker_plane_app(mcp_server=mcp, scrubber=scrubber)
        uv_cfg = uvicorn.Config(
            wapp,
            host=cfg.worker_bind_host,
            port=port,
            log_level="warning",
            lifespan="off",
            proxy_headers=False,
            server_header=False,
            timeout_graceful_shutdown=2,
        )
        worker_srv = _NoSignalServer(uv_cfg)
        srv_task = asyncio.create_task(worker_srv.serve(sockets=[sock]))
        await _wait_for_uvicorn_ready(worker_srv, srv_task)
        await worker.snapshot_codex_runtime()
        root_tid = await _bootstrap_company_and_task(company, cfg)
        await scheduler.recover_on_startup()
        scheduler.start()
        return await _wait_for_root_task(
            company, scheduler, worker, root_tid, cfg, summary_path, started_mono, stop_event
        )
    finally:
        for sig in sigs:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
        await _shutdown_resources(scheduler, worker_srv, srv_task, sync_h, async_h)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint invoked by `adapters/harbor/sourdough_harbor.py`."""
    parser = argparse.ArgumentParser(prog="harbor_company_runner")
    parser.add_argument("--config-json", type=pathlib.Path, required=True)
    ns = parser.parse_args(list(argv) if argv is not None else None)
    token = os.environ.get("SOURDOUGH_HARBOR_BRIDGE_TOKEN", "").strip()
    if not token:
        sys.stderr.write("SOURDOUGH_HARBOR_BRIDGE_TOKEN is required.\n")
        return 2
    cfg = HarborRunnerConfig.model_validate_json(ns.config_json.read_text(encoding="utf-8"))
    summary = asyncio.run(run_company_trial(cfg, bridge_token=token))
    ts = datetime.datetime.now(tz=datetime.UTC).isoformat()
    sys.stdout.write(
        f"[{ts}] sourdough_harbor status={summary.get('root_task_status')} "
        f"sessions={summary.get('session_count')} cost_usd={summary.get('cost_usd')}\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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


def _as_int(value: object, *, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _as_opt_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_str(value: object, *, default: str = "") -> str:
    return value if isinstance(value, str) else default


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
        self,
        *,
        command: str,
        env: Mapping[str, str] | None = None,
        timeout_sec: int | None = None,
    ) -> tuple[int, str, str]:
        """Execute a command inside the Harbor container without raising HTTP exceptions."""
        payload = {"command": command, "env": dict(env or {}), "timeout_sec": timeout_sec}
        read_to = float(timeout_sec + 30) if timeout_sec is not None else 600.0
        try:
            resp = await self._client.post(
                f"{self._base}/exec",
                json=payload,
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
        return (
            _as_int(body.get("return_code"), default=1),
            _as_str(body.get("stdout")),
            _as_str(body.get("stderr")),
        )

    async def _post_ok(self, endpoint: str, payload: Mapping[str, object], label: str) -> None:
        try:
            resp = await self._client.post(f"{self._base}{endpoint}", json=dict(payload))
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Bridge {endpoint} failed for {label}: {exc}") from exc

    async def upload_text(self, *, content: str, remote_path: str, filename: str) -> None:
        """Upload UTF-8 text into the container with private ownership/permissions."""
        await self._post_ok(
            "/upload_text",
            {"content": content, "remote_path": remote_path, "filename": filename},
            remote_path,
        )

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
        if not isinstance(body, dict) or body.get("exists") is not True:
            return None
        raw = body.get("content")
        return raw if isinstance(raw, str) else None


def _has_peer_approval_for_sha(
    company: CompanyService, *, task_id: str, author_agent_id: str, checked_sha: str
) -> bool:
    if not checked_sha:
        return False
    sql = (
        "WITH ranked AS (SELECT json_extract(f.evidence_json, '$.outcome') AS outcome, "
        "ROW_NUMBER() OVER (PARTITION BY f.agent_id ORDER BY f.updated_at DESC, f.finding_id DESC) "
        "AS rn FROM findings f JOIN tasks rt ON rt.task_id = f.task_id JOIN agents a ON a.agent_id "
        "= f.agent_id WHERE rt.parent_task_id = ? AND rt.mode = 'review' AND rt.target_sha = ? "
        "AND f.agent_id = rt.agent_id AND f.agent_id != ? AND a.status = 'active' "
        "AND f.status != 'dismissed' AND json_type(f.evidence_json) = 'object' "
        "AND json_extract(f.evidence_json, '$.reviewed_sha') = ? "
        "AND json_extract(f.evidence_json, '$.outcome') IN ('approved', 'changes_requested')) "
        "SELECT 1 FROM ranked WHERE rn = 1 AND outcome = 'approved' LIMIT 1"
    )
    with company.db.read_tx() as tx:
        return tx.fetchone(sql, (task_id, checked_sha, author_agent_id, checked_sha)) is not None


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

    def _relax_peer_review_if_capped(self, task_id: str) -> None:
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
            self._svc.update_policy({**policy_obj, "require_non_author_review_paths": []})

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
        agent_id = str(row["agent_id"]) if row else ""
        base_sha = str(row["base_sha"] or "") if row else ""
        live_seq = _as_opt_int(row["latest_update_seq"]) if row else None
        already_approved = _has_peer_approval_for_sha(
            self._svc, task_id=task_id, author_agent_id=agent_id, checked_sha=base_sha
        )
        if (
            not already_approved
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
            self._relax_peer_review_if_capped(task_id)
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
    merged: dict[str, object] = copy.deepcopy(cfg.base_codex_config)
    if cfg.reasoning_effort:
        merged["model_reasoning_effort"] = cfg.reasoning_effort
    if cfg.reasoning_summary:
        merged["model_reasoning_summary"] = cfg.reasoning_summary
    raw_servers = merged.get("mcp_servers")
    servers: dict[str, object] = dict(raw_servers) if isinstance(raw_servers, dict) else {}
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
        target_sha = str(row["target_sha"] or "") if row else ""
        return (
            f"{request.prompt.strip()}\n\n"
            "## Original Task Specification (Audit Against Every Requirement)\n\n"
            f"{cfg.instruction.strip()}\n\n"
            "## Clean-Room Verifier Protocol\n"
            f"- Read builder's submitted summary at `{_REVIEW_REMOTE_PATH}`.\n"
            "- Audit ONLY the Original Task Specification against live container reality: inspect "
            "generated files, run read-only checks/tests, verify read-only service/MCP state, AND "
            "confirm every task-required hand-in/submission command or multi-step completion "
            "criterion was actually executed.\n"
            "- Never critique internal Sourdough task IDs or review metadata.\n"
            "- STRICTLY READ-ONLY: Do NOT edit target deliverable files or call mutating external "
            "write tools.\n"
            "- If ANY requirement is missing, unsubmitted, unverified, or defective, call "
            "`sourdough_record_finding` with `severity='critical'`, concrete reproduction/fix "
            f"evidence in `summary`, `reviewed_sha='{target_sha}'`, and "
            "`outcome='changes_requested'`.\n"
            "- If and ONLY if every requirement is independently verified passing, call "
            "`sourdough_record_finding` with `severity='info'`, verbatim verification evidence in "
            f"`summary`, `reviewed_sha='{target_sha}'`, and `outcome='approved'`.\n"
        )
    findings_lines: list[str] = []
    if review_findings:
        findings_lines.append("## Independent Clean-Room Review Findings (Fix Before Resubmitting)")
        for item in review_findings:
            findings_lines.append(f"### [{item.get('severity')}] {item.get('title')}")
            findings_lines.append(str(item.get("summary") or "").strip())
    findings_block = ("\n\n" + "\n".join(findings_lines) + "\n") if findings_lines else ""
    return (
        f"{request.prompt.strip()}{findings_block}\n"
        "## Container Execution & Submission Protocol\n"
        "- Complete EVERY requirement of the task specification inside the container, including "
        "all required files, all sub-tasks/days, and any task-specific submission/hand-in CLI or "
        "API calls (`sourdough_submit` triggers peer review and does NOT replace task-specific "
        "submissions).\n"
        f"- Optionally write a concise verification manifest to `{_DELIVERABLE_REMOTE_PATH}`.\n"
        "- Once verified complete, call MCP tool `sourdough_submit` with a concise factual "
        "`summary` and the exact `expected_update_seq` shown above.\n"
    )


def _aggregate_usage(
    sessions: Sequence[Mapping[str, object]],
    observed: Mapping[str, tuple[int, int, int, int | None]],
) -> tuple[int, int, int, int | None]:
    in_tok = cache_tok = out_tok = cost_sum = 0
    cost_unknown = False
    for row in sessions:
        obs = observed.get(str(row.get("session_id") or ""))
        s_in = _as_opt_int(row.get("input_tokens"))
        s_cache = _as_opt_int(row.get("cached_input_tokens"))
        s_out = _as_opt_int(row.get("output_tokens"))
        s_cost = _as_opt_int(row.get("cost_micros"))
        if obs is not None:
            s_in = obs[0] if s_in is None else s_in
            s_cache = obs[1] if s_cache is None else s_cache
            s_out = obs[2] if s_out is None else s_out
            s_cost = obs[3] if s_cost is None else s_cost
        in_tok += s_in or 0
        cache_tok += s_cache or 0
        out_tok += s_out or 0
        if s_cost is None:
            cost_unknown = True
        else:
            cost_sum += s_cost
    return in_tok, cache_tok, out_tok, (None if cost_unknown else cost_sum)


def _collect_company_summary(
    company: CompanyService,
    *,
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
    in_tok, cache_tok, out_tok, cost_micros = _aggregate_usage(sessions, observed)
    return {
        "model": model,
        "root_task_id": root_task_id,
        "root_task_status": str(root["status"]) if root else "unknown",
        "rollback_sha": root.get("rollback_sha") if root else None,
        "elapsed_seconds": round(max(0.0, time.monotonic() - started_mono), 3),
        "input_tokens": in_tok,
        "cached_input_tokens": cache_tok,
        "output_tokens": out_tok,
        "cost_micros": cost_micros,
        "cost_usd": round(cost_micros / 1_000_000, 6) if cost_micros is not None else None,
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
    result = payload.get("result")
    if not isinstance(result, dict):
        return False, "Missing result object in /mcp response."
    if result.get("isError") is True:
        return False, f"sourdough_submit tool error: {result.get('structuredContent') or result}"
    structured = result.get("structuredContent")
    if not isinstance(structured, dict) or structured.get("status") != "merged":
        return False, f"Expected merged status, got {structured!r}"
    return True, "Finalized peer-approved deliverable into main."


class HarborBridgeWorker:
    """`WorkerPort` executing real Sourdough worker sessions inside the Harbor container."""

    def __init__(
        self,
        *,
        cfg: HarborRunnerConfig,
        company: CompanyService,
        bridge: HarborBridgeClient,
        scrubber: SecretScrubber,
        local_mcp_url: str,
        started_mono: float,
    ) -> None:
        """Bind runner config, real `CompanyService`, container bridge, and local `/mcp` URL."""
        self._cfg, self._company, self._bridge = cfg, company, bridge
        self._scrubber, self._local_mcp_url, self._started_mono = (
            scrubber,
            local_mcp_url,
            started_mono,
        )
        self._killed: set[str] = set()
        self._active_execs: dict[str, asyncio.Task[tuple[int, str, str]]] = {}
        self._exec_done: dict[str, asyncio.Event] = {}
        self.observed_tokens: dict[str, tuple[int, int, int, int | None]] = {}

    def _check_approved_fast_path(self, request: WorkerSessionRequest) -> int | None:
        if request.mode != "standard":
            return None
        with self._company.db.read_tx() as tx:
            row = tx.fetchone(
                "SELECT base_sha, latest_update_seq FROM tasks WHERE task_id = ?",
                (request.task_id,),
            )
        if row is None or not _has_peer_approval_for_sha(
            self._company,
            task_id=request.task_id,
            author_agent_id=request.agent_id,
            checked_sha=str(row["base_sha"] or ""),
        ):
            return None
        return _as_int(row["latest_update_seq"])

    async def _finalize_peer_approved(
        self, request: WorkerSessionRequest, expected_seq: int
    ) -> WorkerSessionResult:
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "sourdough_submit",
                "arguments": {
                    "summary": "Finalizing peer-approved deliverable.",
                    "expected_update_seq": expected_seq,
                },
            },
        }
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    self._local_mcp_url,
                    headers={"Authorization": f"Bearer {request.mcp_token}"},
                    json=rpc,
                )
                resp.raise_for_status()
                parsed = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            return WorkerSessionResult(
                exit_code=1,
                summary=self._scrubber.scrub_text(f"Peer-approved finalize failed: {exc}")[:2000],
            )
        ok, detail = _verify_mcp_merge_response(parsed)
        safe = self._scrubber.scrub_text(detail)[:2000]
        log_path = pathlib.Path(request.log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            json.dumps({"event": "peer_approved_finalize", "ok": ok, "detail": safe}) + "\n",
            encoding="utf-8",
        )
        self.observed_tokens[request.session_id] = (0, 0, 0, 0)
        return WorkerSessionResult(0 if ok else 1, safe, 0, 0, 0, 0, "harness_reported")

    async def _stage_session_files(
        self, request: WorkerSessionRequest, prompt: str
    ) -> tuple[str, dict[str, str]]:
        await self._bridge.upload_toml(
            config=_build_session_codex_config(self._cfg, request),
            remote_path=f"{self._cfg.remote_codex_home.rstrip('/')}/config.toml",
        )
        if request.mode == "review":
            deliv = pathlib.Path(request.clone_dir) / "deliverable.md"
            text = deliv.read_text(encoding="utf-8") if deliv.is_file() else "(empty)\n"
            await self._bridge.upload_text(
                content=text, remote_path=_REVIEW_REMOTE_PATH, filename="deliverable.md"
            )
        else:
            await self._bridge.exec_command(
                command=f"rm -f {shlex.quote(_DELIVERABLE_REMOTE_PATH)}", timeout_sec=15
            )
        prompt_remote = f"/tmp/sourdough-prompt-{request.session_id}.txt"
        await self._bridge.upload_text(
            content=prompt, remote_path=prompt_remote, filename="prompt.txt"
        )
        return prompt_remote, {
            "CODEX_HOME": self._cfg.remote_codex_home,
            "SOURDOUGH_MCP_TOKEN": request.mcp_token,
        }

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
        cost: int | None = None
        basis: CostBasis = "unknown_killed"
        if acc.reported_cost_micros is not None:
            cost, basis = acc.reported_cost_micros, "harness_reported"
        elif acc.saw_usage and not acc.cost_unknown:
            cost, basis = acc.cost_micros, "harness_reported"
        if acc.saw_usage:
            self.observed_tokens[request.session_id] = (
                acc.input_tokens,
                acc.cached_tokens,
                acc.output_tokens,
                cost,
            )
        summary = (_scrub(acc.last_summary) or _scrub(stderr)[-400:] or f"codex exited ({rc})")[
            :2000
        ]
        return WorkerSessionResult(
            rc,
            summary,
            acc.input_tokens if acc.saw_usage else None,
            acc.cached_tokens if acc.saw_usage else None,
            acc.output_tokens if acc.saw_usage else None,
            cost,
            basis,
            timed_out=(rc == 124),
            killed=(request.session_id in self._killed),
        )

    async def run_session(self, request: WorkerSessionRequest) -> WorkerSessionResult:
        """Execute one Sourdough session inside the Harbor container (or `$0` finalize)."""
        if request.session_id in self._killed:
            return WorkerSessionResult(exit_code=-9, summary="Killed before launch.", killed=True)
        approved_seq = self._check_approved_fast_path(request)
        if approved_seq is not None:
            return await self._finalize_peer_approved(request, approved_seq)
        findings = (
            _load_review_findings(self._company, request.task_id)
            if request.mode == "standard"
            else []
        )
        prompt = _compose_container_prompt(
            cfg=self._cfg, request=request, company=self._company, review_findings=findings
        )
        prompt_remote, env = await self._stage_session_files(request, prompt)
        clear_parts = [f"{var}=" for var in self._cfg.clear_auth_env_vars]
        auth_part = f"{' '.join(clear_parts)} " if clear_parts else ""
        hook_flag = (
            "--dangerously-bypass-hook-trust " if self._cfg.dangerously_bypass_hook_trust else ""
        )
        q_pidfile = shlex.quote(f"/tmp/sourdough-pid-{request.session_id}.pid")
        q_prompt = shlex.quote(prompt_remote)
        q_model = shlex.quote(request.model)
        codex_args = (
            f"codex exec --dangerously-bypass-approvals-and-sandbox {hook_flag}"
            f"--skip-git-repo-check --model {q_model} --json "
            f"--enable unified_exec -- - < {q_prompt}"
        )
        cmd = (
            f"pidfile={q_pidfile}; "
            "if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; "
            f"if command -v setsid >/dev/null 2>&1; then {auth_part}setsid {codex_args} & "
            f"else {auth_part}{codex_args} & fi; "
            'child=$!; printf \'%s\\n\' "$child" > "$pidfile"; '
            f'wait "$child"; rc=$?; rm -f "$pidfile" {q_prompt}; exit "$rc"'
        )
        remaining = int(self._cfg.max_wall_seconds - (time.monotonic() - self._started_mono))
        exec_task = asyncio.create_task(
            self._bridge.exec_command(
                command=cmd, env=env, timeout_sec=max(10, min(request.timeout_seconds, remaining))
            )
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
            'kill -"$sig" -- -"$p" "$p" 2>/dev/null || kill -"$sig" "$p" 2>/dev/null || true; '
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
            msg = f"Worker Plane server failed: {exc}" if exc else "Worker Plane exited early."
            raise RuntimeError(msg) from exc
        if time.monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for Worker Plane server startup.")
        await asyncio.sleep(0.02)


async def _wait_for_root_task(
    *,
    company: CompanyService,
    scheduler: Scheduler,
    worker: HarborBridgeWorker,
    root_task_id: str,
    model: str,
    summary_path: pathlib.Path,
    started_mono: float,
    max_wall_seconds: int,
    stop_event: asyncio.Event,
) -> dict[str, object]:
    def _snap() -> dict[str, object]:
        return _collect_company_summary(
            company,
            root_task_id=root_task_id,
            model=model,
            started_mono=started_mono,
            observed=worker.observed_tokens,
        )

    deadline = started_mono + max_wall_seconds
    last_fp: tuple[object, ...] | None = None
    while True:
        summary = _snap()
        findings = summary.get("findings")
        fp = (
            summary.get("session_count"),
            summary.get("completed_sessions"),
            summary.get("input_tokens"),
            summary.get("output_tokens"),
            summary.get("cost_micros"),
            summary.get("root_task_status"),
            len(findings) if isinstance(findings, list) else 0,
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
    for handle in sync_handles:
        if handle is not None:
            with contextlib.suppress(OSError, RuntimeError):
                handle.close()
    for ahandle in async_handles:
        if ahandle is not None:
            with contextlib.suppress(OSError, RuntimeError):
                await ahandle.aclose()


async def _bootstrap_company_and_task(*, company: CompanyService, cfg: HarborRunnerConfig) -> str:
    await company.init_company(
        name="Harbor Trial Company",
        charter_md=_COMPANY_CHARTER,
        policy={
            "daily_budget_micros": 500_000_000,
            "monthly_budget_micros": 5_000_000_000,
            "max_concurrent_sessions": 1,
            "session_timeout_seconds": cfg.session_timeout_seconds,
            "max_submit_attempts_per_session": 6,
            "max_failure_retries": 1,
            "require_non_author_review_paths": ["deliverable.md"] if cfg.max_review_rounds else [],
        },
    )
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

    sock: socket.socket | None = None
    bridge: HarborBridgeClient | None = None
    db: CompanyDatabase | None = None
    egress: OutboundGateway | None = None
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
        bind_h = cfg.worker_bind_host.strip()
        local_host = "127.0.0.1" if bind_h in {"", "0.0.0.0"} else cfg.worker_bind_host
        bridge = HarborBridgeClient(bridge_url=cfg.bridge_url, bridge_token=bridge_token)
        scrubber = SecretScrubber([bridge_token])
        db, egress = (
            CompanyDatabase(company_dir),
            OutboundGateway(scrubber=scrubber, is_production=False),
        )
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
        merge_gate = HarborDeliverableMergeGate(
            company=company, sandbox=sandbox, bridge=bridge, max_review_rounds=cfg.max_review_rounds
        )
        proposals = ProposalService(company=company, merge_gate=merge_gate, outbound=outbound)
        mcp_server = McpToolServer(
            company=company, merge_gate=merge_gate, proposals=proposals, outbound=outbound
        )
        worker = HarborBridgeWorker(
            cfg=cfg,
            company=company,
            bridge=bridge,
            scrubber=scrubber,
            local_mcp_url=f"http://{local_host}:{port}/mcp",
            started_mono=started_mono,
        )
        scheduler = Scheduler(
            company=company,
            merge_gate=merge_gate,
            proposals=proposals,
            sandbox=sandbox,
            worker_factory=lambda _h: worker,
            mcp_registry=mcp_server,
            mcp_url=f"http://{cfg.worker_advertise_host}:{port}/mcp",
            tick_interval_seconds=0.2,
        )
        worker_srv = _NoSignalServer(
            uvicorn.Config(
                build_worker_plane_app(mcp_server=mcp_server, scrubber=scrubber),
                host=cfg.worker_bind_host,
                port=port,
                log_level="warning",
                lifespan="off",
                proxy_headers=False,
                server_header=False,
                timeout_graceful_shutdown=2,
            )
        )
        srv_task = asyncio.create_task(worker_srv.serve(sockets=[sock]))
        await _wait_for_uvicorn_ready(worker_srv, srv_task)
        root_task_id = await _bootstrap_company_and_task(company=company, cfg=cfg)
        await scheduler.recover_on_startup()
        scheduler.start()
        return await _wait_for_root_task(
            company=company,
            scheduler=scheduler,
            worker=worker,
            root_task_id=root_task_id,
            model=cfg.model,
            summary_path=summary_path,
            started_mono=started_mono,
            max_wall_seconds=cfg.max_wall_seconds,
            stop_event=stop_event,
        )
    finally:
        for sig in sigs:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
        await _shutdown_resources(scheduler, worker_srv, srv_task, (sock, db), (egress, bridge))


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
    stamp = datetime.datetime.now(tz=datetime.UTC).isoformat()
    sys.stdout.write(
        f"[{stamp}] sourdough_harbor status={summary.get('root_task_status')} "
        f"sessions={summary.get('session_count')} cost_usd={summary.get('cost_usd')}\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

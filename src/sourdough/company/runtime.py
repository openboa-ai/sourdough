"""Shared L2 runtime bundle, `0ms` MCP token registry, row hydrators, and budget/audit helpers."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from sourdough.domain.clock import format_utc
from sourdough.domain.errors import NotFoundError, PausedError, UnauthorizedError, ValidationError
from sourdough.domain.ids import new_id
from sourdough.domain.types import (
    ActionRisk,
    ActionStatus,
    ActorType,
    AgentRecord,
    AgentStatus,
    AuditEntryRecord,
    BudgetWindowKind,
    ChangesetRecord,
    ChangesetStatus,
    CompanyPolicy,
    CompanyRecord,
    CompanyStatus,
    ConnectorKind,
    ConnectorRecord,
    CostBasis,
    ExternalActionRecord,
    ExternalSignalRecord,
    FindingOutcome,
    FindingRecord,
    FindingSeverity,
    FindingStatus,
    FulfillmentStatus,
    OperationRule,
    ProposalActionKind,
    ProposalRecord,
    ProposalStatus,
    RateLimitPolicy,
    ReconcileProbeStatus,
    ReconcileRule,
    RunRecord,
    RunStatus,
    SecretRecord,
    SecretScope,
    SecretStatus,
    StopKind,
    TriggerKind,
    TriggerRecord,
    TrustLevel,
    WorkMode,
    WorkOrigin,
    WorkPriority,
    WorkRecord,
    WorkspaceKind,
    WorkspaceRecord,
    WorkStatus,
    WorkUpdate,
)
from sourdough.platform.host_files import rmtree_nofollow_force

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping

    from sourdough.company.events import EventBroker
    from sourdough.domain.clock import Clock
    from sourdough.domain.ports import SandboxProvider, SecretStore, WorkerPort
    from sourdough.platform.db import CompanyDatabase, WriteTransaction
    from sourdough.platform.egress.llm_proxy import LlmBudgetProxy
    from sourdough.platform.egress.mcp_client import DiscoveredMcpTool
    from sourdough.platform.egress.ssrf import SsrfPolicy
    from sourdough.platform.secrets import SecretScrubber


@dataclass(frozen=True, slots=True)
class ActiveRunContext:
    """In-memory ephemeral `/mcp` grant bound to one active `Run` (revoked in `0ms`)."""

    token: str
    run_id: str
    work_id: str
    agent_id: str
    agent_slug: str
    workspace_id: str
    workspace_slug: str
    mode: WorkMode
    base_sha: str
    work_clone_dir: pathlib.Path
    company_clone_dir: pathlib.Path | None
    trace_id: str
    company_base_sha: str | None = None


class McpTokenRegistry:
    """Constant-time per-`Run` MCP bearer registry supporting `0ms` single and global revocation."""

    def __init__(self) -> None:
        """Initialize empty active token map."""
        self._lock = threading.RLock()
        self._by_token: dict[str, ActiveRunContext] = {}
        self._token_by_run: dict[str, str] = {}

    def register(self, ctx: ActiveRunContext) -> None:
        """Register an active run's ephemeral MCP bearer token."""
        with self._lock:
            self._by_token[ctx.token] = ctx
            self._token_by_run[ctx.run_id] = ctx.token

    def authenticate(self, raw_token: str) -> ActiveRunContext:
        """Validate Bearer token in constant time or fail closed with `401`."""
        with self._lock:
            for tok, ctx in self._by_token.items():
                if secrets.compare_digest(tok, raw_token):
                    return ctx
        raise UnauthorizedError("invalid_mcp_token", "Invalid or revoked MCP run token.")

    def revoke_run(self, run_id: str) -> None:
        """Revoke one run's token immediately (`0ms`)."""
        with self._lock:
            tok = self._token_by_run.pop(run_id, None)
            if tok is not None:
                self._by_token.pop(tok, None)

    def revoke_all(self) -> int:
        """Revoke every active MCP token in `0ms` (`Company Pause`)."""
        with self._lock:
            count = len(self._by_token)
            self._by_token.clear()
            self._token_by_run.clear()
            return count

    def get_by_run(self, run_id: str) -> ActiveRunContext | None:
        """Return currently registered `ActiveRunContext` for `run_id`, if active."""
        with self._lock:
            tok = self._token_by_run.get(run_id)
            return self._by_token.get(tok) if tok is not None else None

    def update_base_sha(self, run_id: str, *, workspace_slug: str, new_base_sha: str) -> None:
        """Advance registered base SHA after a Tier-0 checkpoint lands on `workspace_slug`."""
        with self._lock:
            tok = self._token_by_run.get(run_id)
            if tok is None:
                return
            ctx = self._by_token.get(tok)
            if ctx is None:
                return
            if workspace_slug == ctx.workspace_slug:
                updated = ActiveRunContext(
                    token=ctx.token,
                    run_id=ctx.run_id,
                    work_id=ctx.work_id,
                    agent_id=ctx.agent_id,
                    agent_slug=ctx.agent_slug,
                    workspace_id=ctx.workspace_id,
                    workspace_slug=ctx.workspace_slug,
                    mode=ctx.mode,
                    base_sha=new_base_sha,
                    work_clone_dir=ctx.work_clone_dir,
                    company_clone_dir=ctx.company_clone_dir,
                    trace_id=ctx.trace_id,
                    company_base_sha=ctx.company_base_sha,
                )
            elif workspace_slug == "company" and ctx.company_clone_dir is not None:
                updated = ActiveRunContext(
                    token=ctx.token,
                    run_id=ctx.run_id,
                    work_id=ctx.work_id,
                    agent_id=ctx.agent_id,
                    agent_slug=ctx.agent_slug,
                    workspace_id=ctx.workspace_id,
                    workspace_slug=ctx.workspace_slug,
                    mode=ctx.mode,
                    base_sha=ctx.base_sha,
                    work_clone_dir=ctx.work_clone_dir,
                    company_clone_dir=ctx.company_clone_dir,
                    trace_id=ctx.trace_id,
                    company_base_sha=new_base_sha,
                )
            else:
                return
            self._by_token[tok] = updated

    def active_run_ids(self) -> tuple[str, ...]:
        """Return currently registered active `run_id`s."""
        with self._lock:
            return tuple(self._token_by_run.keys())


class CompanyRuntime:
    """Injected Sovereign Node runtime container shared across L2 Company OS modules."""

    def __init__(
        self,
        *,
        company_dir: pathlib.Path,
        db: CompanyDatabase,
        clock: Clock,
        secret_store: SecretStore,
        scrubber: SecretScrubber,
        sandbox: SandboxProvider,
        worker: WorkerPort,
        llm_proxy: LlmBudgetProxy,
        ssrf_policy: SsrfPolicy,
        events: EventBroker,
        worker_plane_url: str = "http://127.0.0.1:4311",
        internal_network: str = "none",
        is_production: bool = False,
        settlement_grace_seconds: float = 10.0,
    ) -> None:
        """Bind all injected ports, locks, wakeup signal, and ephemeral token registry."""
        self.company_dir = company_dir.resolve()
        self.db = db
        self.clock = clock
        self.secret_store = secret_store
        self.scrubber = scrubber
        self.sandbox = sandbox
        self.worker = worker
        self.llm_proxy = llm_proxy
        self.ssrf_policy = ssrf_policy
        self.events = events
        self.worker_plane_url = worker_plane_url
        self.internal_network = internal_network
        self.is_production = is_production
        self.settlement_grace_seconds = max(0.0, settlement_grace_seconds)
        self.workspace_git_lock = asyncio.Lock()
        self.wakeup_event = asyncio.Event()
        self.mcp_tokens = McpTokenRegistry()
        self._mcp_cache_lock = threading.RLock()
        self._mcp_cache_gen = 0
        self._mcp_tool_cache: dict[str, tuple[float, str, tuple[DiscoveredMcpTool, ...]]] = {}
        self._bg_kill_tasks: set[asyncio.Task[object]] = set()
        self._active_work_counts: dict[str, int] = {}

    def mark_work_active(self, work_id: str) -> None:
        """Increment live execution refcount for `work_id` to shield draining sandboxes."""
        with self._mcp_cache_lock:
            self._active_work_counts[work_id] = self._active_work_counts.get(work_id, 0) + 1

    def unmark_work_active(self, work_id: str) -> None:
        """Decrement live execution refcount for `work_id` prior to sandbox settlement."""
        with self._mcp_cache_lock:
            nxt = self._active_work_counts.get(work_id, 0) - 1
            if nxt <= 0:
                self._active_work_counts.pop(work_id, None)
            else:
                self._active_work_counts[work_id] = nxt

    def is_work_active(self, work_id: str) -> bool:
        """Return whether an active `execute_claimed_run` still owns `work_id`'s sandbox."""
        with self._mcp_cache_lock:
            return self._active_work_counts.get(work_id, 0) > 0

    def mcp_tool_cache_generation(self) -> int:
        """Return current monotonic invalidation generation for the MCP discovery cache."""
        with self._mcp_cache_lock:
            return self._mcp_cache_gen

    def get_cached_mcp_tools(
        self, connector_id: str, *, fingerprint: str, now_ts: float, ttl_seconds: float = 60.0
    ) -> tuple[DiscoveredMcpTool, ...] | None:
        """Return cached MCP tools for `connector_id` if fingerprint matches within TTL."""
        with self._mcp_cache_lock:
            cached = self._mcp_tool_cache.get(connector_id)
        if (
            cached is not None
            and cached[1] == fingerprint
            and 0.0 <= (now_ts - cached[0]) < ttl_seconds
        ):
            return cached[2]
        return None

    def set_cached_mcp_tools(
        self,
        connector_id: str,
        *,
        fingerprint: str,
        now_ts: float,
        tools: tuple[DiscoveredMcpTool, ...],
        expected_gen: int | None = None,
    ) -> None:
        """Cache sanitized MCP tool descriptors unless invalidated concurrently."""
        with self._mcp_cache_lock:
            if expected_gen is not None and expected_gen != self._mcp_cache_gen:
                return
            self._mcp_tool_cache[connector_id] = (now_ts, fingerprint, tools)

    def invalidate_mcp_tool_cache(self, connector_id: str | None = None) -> None:
        """Invalidate one connector's cached MCP tools (or all connectors if `None`)."""
        with self._mcp_cache_lock:
            self._mcp_cache_gen += 1
            if connector_id is None:
                self._mcp_tool_cache.clear()
            else:
                self._mcp_tool_cache.pop(connector_id, None)

    def schedule_run_termination(self, run_id: str) -> None:
        """Revoke MCP at `0ms` and allow a bounded single-turn drain before force-kill."""
        self.mcp_tokens.revoke_run(run_id)
        if not self.worker.is_run_active(run_id):
            self.llm_proxy.revoke_run(run_id)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.llm_proxy.revoke_run(run_id)
            return
        self.llm_proxy.set_drain_limit(run_id, remaining_calls=1)

        async def _drain_then_kill() -> None:
            try:
                await self.worker.wait_or_kill_run(
                    run_id, grace_seconds=self.settlement_grace_seconds
                )
            except Exception:
                logging.getLogger(__name__).exception("Failed to drain/terminate run %s", run_id)
            finally:
                self.llm_proxy.revoke_run(run_id)

        task: asyncio.Task[object] = loop.create_task(_drain_then_kill())
        self._bg_kill_tasks.add(task)
        task.add_done_callback(self._bg_kill_tasks.discard)

    @property
    def staging_dir(self) -> pathlib.Path:
        """Return host-only ephemeral staging directory."""
        return self.company_dir / "staging"

    @property
    def checks_dir(self) -> pathlib.Path:
        """Return ephemeral air-gapped check/precheck directory (separate from `staging/`)."""
        return self.company_dir / "checks"

    @property
    def clones_dir(self) -> pathlib.Path:
        """Return untrusted ephemeral per-run clones directory (audits & isolated research)."""
        return self.company_dir / "clones"

    @property
    def sandboxes_dir(self) -> pathlib.Path:
        """Return persistent work-scoped sandbox directory (`<company_dir>/sandboxes/<work_id>`)."""
        return self.company_dir / "sandboxes"

    @property
    def logs_dir(self) -> pathlib.Path:
        """Return scrubbed JSONL run logs directory."""
        return self.company_dir / "logs"

    def now_iso(self) -> str:
        """Return canonical 27-char UTC timestamp string from injected `Clock`."""
        return format_utc(self.clock.now())

    def signal_wakeup(self) -> None:
        """Wake scheduler immediately at `<0.01ms` without polling."""
        self.wakeup_event.set()


TERMINAL_WORK_STATUSES: frozenset[str] = frozenset({"done", "no_op", "failed", "cancelled"})


def _is_safe_sandbox_key(key: str) -> bool:
    return bool(key) and key not in {".", ".."} and "/" not in key and "\\" not in key


async def destroy_work_sandbox(rt: CompanyRuntime, work_id: str) -> None:
    """Destroy compute and persistent disk state for one `work_id` safely."""
    if not _is_safe_sandbox_key(work_id):
        return
    try:
        try:
            await rt.sandbox.destroy_sandbox(work_id)
        except ValidationError, TimeoutError, OSError:
            logging.getLogger(__name__).warning(
                "Sandbox backend destroy_sandbox(%r) failed; purging host dir anyway.", work_id
            )
    finally:
        sandbox_dir = rt.sandboxes_dir / work_id
        if sandbox_dir.parent == rt.sandboxes_dir and sandbox_dir.name == work_id:
            rmtree_nofollow_force(sandbox_dir)


async def sweep_terminal_sandboxes(rt: CompanyRuntime) -> int:
    """Purge persistent sandboxes belonging to terminal or deleted works."""
    if not rt.sandboxes_dir.is_dir():
        return 0
    swept = 0
    for child in list(rt.sandboxes_dir.iterdir()):
        wid = child.name
        if rt.is_work_active(wid):
            continue
        row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (wid,))
        if row is None or str(row["status"]) in TERMINAL_WORK_STATUSES:
            try:
                await rt.sandbox.destroy_sandbox(wid)
            except ValidationError, TimeoutError, OSError:
                logging.getLogger(__name__).warning(
                    "Skipping backend destroy for stray/terminal sandbox entry %r.", wid
                )
            rmtree_nofollow_force(child)
            swept += 1
    return swept


def parse_policy_json(raw: str) -> CompanyPolicy:
    """Decode `company.policy_json` into a frozen `CompanyPolicy`."""
    data = json.loads(raw) if raw else {}
    if not isinstance(data, dict):
        return CompanyPolicy()
    defaults = CompanyPolicy()
    return CompanyPolicy(
        company_daily_limit_micros=int(
            data.get("company_daily_limit_micros", defaults.company_daily_limit_micros)
        ),
        company_monthly_limit_micros=int(
            data.get("company_monthly_limit_micros", defaults.company_monthly_limit_micros)
        ),
        audit_budget_cap_bps=int(data.get("audit_budget_cap_bps", defaults.audit_budget_cap_bps)),
        financial_auto_approve_micros=int(
            data.get("financial_auto_approve_micros", defaults.financial_auto_approve_micros)
        ),
        financial_monthly_limit_micros=int(
            data.get("financial_monthly_limit_micros", defaults.financial_monthly_limit_micros)
        ),
        max_concurrent_runs=int(data.get("max_concurrent_runs", defaults.max_concurrent_runs)),
        p1_reserved_slots=int(data.get("p1_reserved_slots", defaults.p1_reserved_slots)),
        priority_aging_seconds=int(
            data.get("priority_aging_seconds", defaults.priority_aging_seconds)
        ),
        default_lease_seconds=int(
            data.get("default_lease_seconds", defaults.default_lease_seconds)
        ),
        max_submit_attempts_per_run=int(
            data.get("max_submit_attempts_per_run", defaults.max_submit_attempts_per_run)
        ),
        max_audit_rounds_per_work=int(
            data.get("max_audit_rounds_per_work", defaults.max_audit_rounds_per_work)
        ),
        max_tree_cost_micros=int(data.get("max_tree_cost_micros", defaults.max_tree_cost_micros)),
        max_peer_posts_per_hour=int(
            data.get("max_peer_posts_per_hour", defaults.max_peer_posts_per_hour)
        ),
        max_pending_decision_proposals=int(
            data.get("max_pending_decision_proposals", defaults.max_pending_decision_proposals)
        ),
        max_triggers_per_agent=int(
            data.get("max_triggers_per_agent", defaults.max_triggers_per_agent)
        ),
        min_trigger_interval_seconds=int(
            data.get("min_trigger_interval_seconds", defaults.min_trigger_interval_seconds)
        ),
        max_company_memory_bytes=int(
            data.get("max_company_memory_bytes", defaults.max_company_memory_bytes)
        ),
        allow_agent_prechecks=bool(
            data.get("allow_agent_prechecks", defaults.allow_agent_prechecks)
        ),
        audit_external_actions=bool(
            data.get("audit_external_actions", defaults.audit_external_actions)
        ),
        require_owner_approval_paths=tuple(
            str(x) for x in data.get("require_owner_approval_paths", ())
        ),
        audit_required_paths=tuple(str(x) for x in data.get("audit_required_paths", ())),
        audit_allowed_read_connectors=tuple(
            str(x) for x in data.get("audit_allowed_read_connectors", ())
        ),
    )


def row_to_company(row: Mapping[str, object]) -> CompanyRecord:
    """Hydrate a `company` SQLite row into `CompanyRecord`."""
    return CompanyRecord(
        company_id=str(row["company_id"]),
        name=str(row["name"]),
        status=cast("CompanyStatus", str(row["status"])),
        pause_reason=str(row["pause_reason"]) if row["pause_reason"] is not None else None,
        policy=parse_policy_json(str(row["policy_json"])),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_agent(row: Mapping[str, object]) -> AgentRecord:
    """Hydrate an `agents` SQLite row into `AgentRecord`."""
    opts_raw = json.loads(str(row["harness_options_json"] or "{}"))
    opts = tuple(sorted(opts_raw.items())) if isinstance(opts_raw, dict) else ()
    writable = tuple(str(x) for x in json.loads(str(row["writable_paths_json"] or "[]")))
    raw_conn = row["allowed_connectors_json"]
    allowed_conn = (
        tuple(str(x) for x in json.loads(str(raw_conn))) if raw_conn is not None else None
    )
    return AgentRecord(
        agent_id=str(row["agent_id"]),
        slug=str(row["slug"]),
        name=str(row["name"]),
        mandate=str(row["mandate"]),
        harness=str(row["harness"]),
        harness_options=opts,
        model=str(row["model"]),
        writable_paths=writable,
        allowed_connectors=allowed_conn,
        daily_budget_micros=int(cast("int", row["daily_budget_micros"])),
        max_concurrent_runs=int(cast("int", row["max_concurrent_runs"])),
        status=cast("AgentStatus", str(row["status"])),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_workspace(row: Mapping[str, object]) -> WorkspaceRecord:
    """Hydrate a `workspaces` SQLite row into `WorkspaceRecord`."""
    return WorkspaceRecord(
        workspace_id=str(row["workspace_id"]),
        slug=str(row["slug"]),
        kind=cast("WorkspaceKind", str(row["kind"])),
        root_path=str(row["root_path"]),
        default_branch=str(row["default_branch"]),
        check_policy_json=str(row["check_policy_json"]),
        enabled=bool(row["enabled"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_trigger(row: Mapping[str, object]) -> TriggerRecord:
    """Hydrate a `triggers` SQLite row into `TriggerRecord`."""
    raw_pre = row["precheck_cmd_json"]
    precheck = tuple(str(x) for x in json.loads(str(raw_pre))) if raw_pre is not None else None
    return TriggerRecord(
        trigger_id=str(row["trigger_id"]),
        agent_id=str(row["agent_id"]) if row["agent_id"] is not None else None,
        kind=cast("TriggerKind", str(row["kind"])),
        schedule_expr=str(row["schedule_expr"]) if row["schedule_expr"] is not None else None,
        connector_id=str(row["connector_id"]) if row["connector_id"] is not None else None,
        signal_filter_json=(
            str(row["signal_filter_json"]) if row["signal_filter_json"] is not None else None
        ),
        precheck_cmd=precheck,
        work_template_json=str(row["work_template_json"]),
        enabled=bool(row["enabled"]),
        next_fire_at=str(row["next_fire_at"]) if row["next_fire_at"] is not None else None,
        last_fired_at=str(row["last_fired_at"]) if row["last_fired_at"] is not None else None,
        consecutive_failures=int(cast("int", row["consecutive_failures"])),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_work(row: Mapping[str, object]) -> WorkRecord:
    """Hydrate a `work` SQLite row into `WorkRecord`."""
    raw_updates = json.loads(str(row["updates_json"] or "[]"))
    updates = tuple(
        WorkUpdate(
            seq=int(u["seq"]),
            occurred_at=str(u["occurred_at"]),
            actor_type=cast("ActorType", str(u["actor_type"])),
            actor_id=str(u["actor_id"]),
            kind=str(u["kind"]),
            note=str(u["note"]),
        )
        for u in raw_updates
        if isinstance(u, dict)
    )
    return WorkRecord(
        work_id=str(row["work_id"]),
        parent_work_id=str(row["parent_work_id"]) if row["parent_work_id"] is not None else None,
        root_work_id=str(row["root_work_id"]),
        agent_id=str(row["agent_id"]) if row["agent_id"] is not None else None,
        trigger_id=str(row["trigger_id"]) if row["trigger_id"] is not None else None,
        workspace_id=str(row["workspace_id"]),
        title=str(row["title"]),
        instructions=str(row["instructions"]),
        origin=cast("WorkOrigin", str(row["origin"])),
        trust_level=cast("TrustLevel", str(row["trust_level"])),
        mode=cast("WorkMode", str(row["mode"])),
        status=cast("WorkStatus", str(row["status"])),
        partition_key=str(row["partition_key"]),
        priority=cast("WorkPriority", int(cast("int", row["priority"]))),
        available_at=str(row["available_at"]),
        lease_until=str(row["lease_until"]) if row["lease_until"] is not None else None,
        claim_key=str(row["claim_key"]) if row["claim_key"] is not None else None,
        owned_paths=tuple(str(x) for x in json.loads(str(row["owned_paths_json"] or "[]"))),
        depends_on=tuple(str(x) for x in json.loads(str(row["depends_on_json"] or "[]"))),
        wait_connector_id=(
            str(row["wait_connector_id"]) if row["wait_connector_id"] is not None else None
        ),
        wait_correlation_key=(
            str(row["wait_correlation_key"]) if row["wait_correlation_key"] is not None else None
        ),
        wait_since_at=str(row["wait_since_at"]) if row["wait_since_at"] is not None else None,
        target_changeset_id=(
            str(row["target_changeset_id"]) if row["target_changeset_id"] is not None else None
        ),
        updates=updates,
        latest_update_seq=int(cast("int", row["latest_update_seq"])),
        failure_retries=int(cast("int", row["failure_retries"])),
        audit_rounds=int(cast("int", row["audit_rounds"])),
        max_tree_cost_micros=(
            int(cast("int", row["max_tree_cost_micros"]))
            if row["max_tree_cost_micros"] is not None
            else None
        ),
        wip_ref=str(row["wip_ref"]) if row["wip_ref"] is not None else None,
        company_wip_ref=(
            str(row["company_wip_ref"]) if row.get("company_wip_ref") is not None else None
        ),
        harness_session_id=(
            str(row["harness_session_id"]) if row.get("harness_session_id") is not None else None
        ),
        harness_session_harness=(
            str(row["harness_session_harness"])
            if row.get("harness_session_harness") is not None
            else None
        ),
        harness_session_agent_id=(
            str(row["harness_session_agent_id"])
            if row.get("harness_session_agent_id") is not None
            else None
        ),
        harness_session_update_seq=int(cast("int", row.get("harness_session_update_seq") or 0)),
        sandbox_base_sha=(
            str(row["sandbox_base_sha"]) if row.get("sandbox_base_sha") is not None else None
        ),
        sandbox_company_base_sha=(
            str(row["sandbox_company_base_sha"])
            if row.get("sandbox_company_base_sha") is not None
            else None
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        completed_at=str(row["completed_at"]) if row["completed_at"] is not None else None,
    )


def row_to_run(row: Mapping[str, object]) -> RunRecord:
    """Hydrate a `runs` SQLite row into `RunRecord`."""
    return RunRecord(
        run_id=str(row["run_id"]),
        work_id=str(row["work_id"]),
        agent_id=str(row["agent_id"]),
        harness=str(row["harness"]),
        model=str(row["model"]),
        mode=cast("WorkMode", str(row["mode"])),
        status=cast("RunStatus", str(row["status"])),
        sandbox_id=str(row["sandbox_id"]) if row["sandbox_id"] is not None else None,
        trace_id=str(row["trace_id"]),
        submit_attempts=int(cast("int", row["submit_attempts"])),
        started_at=str(row["started_at"]),
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
        input_tokens=int(cast("int", row["input_tokens"])),
        cached_input_tokens=int(cast("int", row["cached_input_tokens"])),
        output_tokens=int(cast("int", row["output_tokens"])),
        cost_micros=int(cast("int", row["cost_micros"]))
        if row["cost_micros"] is not None
        else None,
        cost_basis=cast("CostBasis", str(row["cost_basis"])),
        exit_code=int(cast("int", row["exit_code"])) if row["exit_code"] is not None else None,
        log_path=str(row["log_path"]) if row["log_path"] is not None else None,
        summary=str(row["summary"]) if row["summary"] is not None else None,
    )


def row_to_changeset(row: Mapping[str, object]) -> ChangesetRecord:
    """Hydrate a `changesets` SQLite row into `ChangesetRecord`."""
    return ChangesetRecord(
        changeset_id=str(row["changeset_id"]),
        work_id=str(row["work_id"]),
        run_id=str(row["run_id"]),
        workspace_id=str(row["workspace_id"]),
        agent_id=str(row["agent_id"]),
        base_sha=str(row["base_sha"]),
        checked_sha=str(row["checked_sha"]),
        status=cast("ChangesetStatus", str(row["status"])),
        pending_merge_id=(
            str(row["pending_merge_id"]) if row["pending_merge_id"] is not None else None
        ),
        merge_sha=str(row["merge_sha"]) if row["merge_sha"] is not None else None,
        reverted_sha=str(row["reverted_sha"]) if row["reverted_sha"] is not None else None,
        undone_at=str(row["undone_at"]) if row["undone_at"] is not None else None,
        check_receipt_json=(
            str(row["check_receipt_json"]) if row["check_receipt_json"] is not None else None
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_finding(row: Mapping[str, object]) -> FindingRecord:
    """Hydrate a `findings` SQLite row into `FindingRecord`."""
    return FindingRecord(
        finding_id=str(row["finding_id"]),
        work_id=str(row["work_id"]) if row["work_id"] is not None else None,
        run_id=str(row["run_id"]) if row["run_id"] is not None else None,
        agent_id=str(row["agent_id"]) if row["agent_id"] is not None else None,
        audited_changeset_id=(
            str(row["audited_changeset_id"]) if row["audited_changeset_id"] is not None else None
        ),
        supersedes_finding_id=(
            str(row["supersedes_finding_id"]) if row["supersedes_finding_id"] is not None else None
        ),
        dedup_key=str(row["dedup_key"]) if row["dedup_key"] is not None else None,
        severity=cast("FindingSeverity", str(row["severity"])),
        title=str(row["title"]),
        summary=str(row["summary"]),
        evidence_json=str(row["evidence_json"]),
        outcome=cast("FindingOutcome", str(row["outcome"])) if row["outcome"] is not None else None,
        status=cast("FindingStatus", str(row["status"])),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_proposal(row: Mapping[str, object]) -> ProposalRecord:
    """Hydrate a `proposals` SQLite row into `ProposalRecord`."""
    return ProposalRecord(
        proposal_id=str(row["proposal_id"]),
        work_id=str(row["work_id"]) if row["work_id"] is not None else None,
        run_id=str(row["run_id"]) if row["run_id"] is not None else None,
        agent_id=str(row["agent_id"]) if row["agent_id"] is not None else None,
        changeset_id=str(row["changeset_id"]) if row["changeset_id"] is not None else None,
        external_action_id=(
            str(row["external_action_id"]) if row["external_action_id"] is not None else None
        ),
        dedup_key=str(row["dedup_key"]) if row["dedup_key"] is not None else None,
        stop_kind=cast("StopKind", str(row["stop_kind"])),
        action_kind=cast("ProposalActionKind", str(row["action_kind"])),
        title=str(row["title"]),
        summary=str(row["summary"]),
        base_main_sha=str(row["base_main_sha"]) if row["base_main_sha"] is not None else None,
        payload_sha256=str(row["payload_sha256"]),
        payload_json=str(row["payload_json"]),
        status=cast("ProposalStatus", str(row["status"])),
        resolution_note=(
            str(row["resolution_note"]) if row["resolution_note"] is not None else None
        ),
        fulfillment_status=cast("FulfillmentStatus", str(row["fulfillment_status"])),
        created_at=str(row["created_at"]),
        resolved_at=str(row["resolved_at"]) if row["resolved_at"] is not None else None,
    )


def row_to_connector(row: Mapping[str, object]) -> ConnectorRecord:
    """Hydrate a `connectors` SQLite row into `ConnectorRecord`."""
    raw_ops = json.loads(str(row["operation_rules_json"] or "[]"))
    op_rules = tuple(
        OperationRule(
            action_risk=cast("ActionRisk", str(r["action_risk"])),
            requires_approval=bool(r.get("requires_approval", False)),
            methods=tuple(str(m) for m in r.get("methods", ())),
            path_prefix=str(r["path_prefix"]) if r.get("path_prefix") is not None else None,
            tool_name=str(r["tool_name"]) if r.get("tool_name") is not None else None,
            amount_json_pointer=(
                str(r["amount_json_pointer"]) if r.get("amount_json_pointer") is not None else None
            ),
        )
        for r in raw_ops
        if isinstance(r, dict)
    )
    raw_rec = json.loads(str(row["reconcile_rules_json"] or "[]"))
    rec_rules = tuple(
        ReconcileRule(
            method=str(r.get("method", "GET")),
            path_template=str(r.get("path_template", "")),
            tool_name=str(r["tool_name"]) if r.get("tool_name") is not None else None,
            committed_field=str(r.get("committed_field", "status")),
            committed_values=tuple(str(v) for v in r.get("committed_values", ("committed",))),
            failed_values=tuple(str(v) for v in r.get("failed_values", ("failed", "not_found"))),
        )
        for r in raw_rec
        if isinstance(r, dict)
    )
    rl_raw = row["rate_limit_policy_json"]
    rl_parsed = json.loads(str(rl_raw)) if rl_raw is not None else None
    rate_limit = (
        RateLimitPolicy(
            window_seconds=int(rl_parsed.get("window_seconds", 3600)),
            max_calls=int(rl_parsed.get("max_calls", 100)),
            per_agent_max_calls=int(rl_parsed.get("per_agent_max_calls", 50)),
            p1_reserved_calls=int(rl_parsed.get("p1_reserved_calls", 10)),
        )
        if isinstance(rl_parsed, dict)
        else None
    )
    return ConnectorRecord(
        connector_id=str(row["connector_id"]),
        slug=str(row["slug"]),
        kind=cast("ConnectorKind", str(row["kind"])),
        base_url=str(row["base_url"]),
        allowed_hosts=tuple(str(x) for x in json.loads(str(row["allowed_hosts_json"] or "[]"))),
        allowed_methods=tuple(str(x) for x in json.loads(str(row["allowed_methods_json"] or "[]"))),
        allowed_paths=tuple(str(x) for x in json.loads(str(row["allowed_paths_json"] or "[]"))),
        allowed_tools=tuple(str(x) for x in json.loads(str(row["allowed_tools_json"] or "[]"))),
        pinned_tools_sha256=(
            str(row["pinned_tools_sha256"]) if row["pinned_tools_sha256"] is not None else None
        ),
        operation_rules=op_rules,
        reconcile_rules=rec_rules,
        rate_limit_policy=rate_limit,
        secret_id=str(row["secret_id"]) if row["secret_id"] is not None else None,
        webhook_secret_id=(
            str(row["webhook_secret_id"]) if row["webhook_secret_id"] is not None else None
        ),
        auth_injection_json=(
            str(row["auth_injection_json"]) if row["auth_injection_json"] is not None else None
        ),
        enabled=bool(row["enabled"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_secret(row: Mapping[str, object]) -> SecretRecord:
    """Hydrate a `secrets` SQLite row into `SecretRecord`."""
    return SecretRecord(
        secret_id=str(row["secret_id"]),
        slug=str(row["slug"]),
        scope=cast("SecretScope", str(row["scope"])),
        version=int(cast("int", row["version"])),
        status=cast("SecretStatus", str(row["status"])),
        created_at=str(row["created_at"]),
        rotated_at=str(row["rotated_at"]) if row["rotated_at"] is not None else None,
        revoked_at=str(row["revoked_at"]) if row["revoked_at"] is not None else None,
    )


def row_to_external_action(row: Mapping[str, object]) -> ExternalActionRecord:
    """Hydrate an `external_actions` SQLite row into `ExternalActionRecord`."""
    return ExternalActionRecord(
        external_action_id=str(row["external_action_id"]),
        idempotency_key=str(row["idempotency_key"]),
        work_id=str(row["work_id"]),
        run_id=str(row["run_id"]),
        agent_id=str(row["agent_id"]),
        connector_id=str(row["connector_id"]),
        action_risk=cast("ActionRisk", str(row["action_risk"])),
        amount_micros=(
            int(cast("int", row["amount_micros"])) if row["amount_micros"] is not None else None
        ),
        budget_window_key=(
            str(row["budget_window_key"]) if row["budget_window_key"] is not None else None
        ),
        budget_reserved=bool(row["budget_reserved"]),
        method=str(row["method"]),
        path=str(row["path"]),
        request_sha256=str(row["request_sha256"]),
        request_json=str(row["request_json"]),
        status=cast("ActionStatus", str(row["status"])),
        reconcile_probe_status=cast("ReconcileProbeStatus", str(row["reconcile_probe_status"])),
        response_status=(
            int(cast("int", row["response_status"])) if row["response_status"] is not None else None
        ),
        response_summary_json=(
            str(row["response_summary_json"]) if row["response_summary_json"] is not None else None
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_external_signal(row: Mapping[str, object]) -> ExternalSignalRecord:
    """Hydrate an `external_signals` SQLite row into `ExternalSignalRecord`."""
    return ExternalSignalRecord(
        external_signal_id=str(row["external_signal_id"]),
        connector_id=str(row["connector_id"]),
        external_event_id=str(row["external_event_id"]),
        correlation_key=(
            str(row["correlation_key"]) if row["correlation_key"] is not None else None
        ),
        occurred_at=str(row["occurred_at"]),
        received_at=str(row["received_at"]),
        payload_sha256=str(row["payload_sha256"]),
        payload_json=str(row["payload_json"]),
        routed_work_id=str(row["routed_work_id"]) if row["routed_work_id"] is not None else None,
    )


def row_to_audit(row: Mapping[str, object]) -> AuditEntryRecord:
    """Hydrate an `audit_log` SQLite row into `AuditEntryRecord`."""
    return AuditEntryRecord(
        audit_id=str(row["audit_id"]),
        occurred_at=str(row["occurred_at"]),
        trace_id=str(row["trace_id"]) if row["trace_id"] is not None else None,
        span_id=str(row["span_id"]) if row["span_id"] is not None else None,
        actor_type=cast("ActorType", str(row["actor_type"])),
        actor_id=str(row["actor_id"]),
        event_type=str(row["event_type"]),
        resource_type=str(row["resource_type"]),
        resource_id=str(row["resource_id"]),
        detail_json=str(row["detail_json"]),
    )


def get_company_required(rt: CompanyRuntime, tx: WriteTransaction | None = None) -> CompanyRecord:
    """Fetch singleton company row or raise `404 company_not_initialized`."""
    sql = "SELECT * FROM company WHERE singleton_slot = 1"
    row = tx.fetchone(sql) if tx is not None else rt.db.fetchone(sql)
    if row is None:
        raise NotFoundError("company_not_initialized", "Company has not been initialized yet.")
    return row_to_company(dict(row))


def assert_company_active(rt: CompanyRuntime, tx: WriteTransaction | None = None) -> CompanyRecord:
    """Return company record or fail closed with `409 company_paused`."""
    company = get_company_required(rt, tx=tx)
    if company.status != "active":
        raise PausedError(company.pause_reason or "Company is paused.")
    return company


def write_audit(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    actor_type: ActorType,
    actor_id: str,
    event_type: str,
    resource_type: str,
    resource_id: str,
    detail: Mapping[str, object] | None = None,
    trace_id: str | None = None,
    span_id: str | None = None,
) -> str:
    """Insert a scrubbed append-only `audit_log` row inside an open `BEGIN IMMEDIATE` tx."""
    audit_id = new_id("audit")
    now = rt.now_iso()
    detail_str = rt.scrubber.scrub_text(json.dumps(dict(detail or {}), sort_keys=True))
    tx.execute(
        """
        INSERT INTO audit_log
          (audit_id, occurred_at, trace_id, span_id, actor_type, actor_id,
           event_type, resource_type, resource_id, detail_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            audit_id,
            now,
            trace_id,
            span_id,
            actor_type,
            actor_id,
            event_type,
            resource_type,
            resource_id,
            detail_str,
        ),
    )
    return audit_id


def read_budget_window(
    tx: WriteTransaction,
    *,
    window_kind: BudgetWindowKind,
    scope_ref: str,
    window_key: str,
) -> tuple[int, int, int]:
    """Return `(spent_micros, financial_committed_micros, call_count)` for a window key."""
    row = tx.fetchone(
        """
        SELECT spent_micros, financial_committed_micros, call_count
        FROM budget_windows
        WHERE window_kind = ? AND scope_ref = ? AND window_key = ?
        """,
        (window_kind, scope_ref, window_key),
    )
    if row is None:
        return 0, 0, 0
    return (
        int(row["spent_micros"]),
        int(row["financial_committed_micros"]),
        int(row["call_count"]),
    )


def add_budget_window(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    window_kind: BudgetWindowKind,
    scope_ref: str,
    window_key: str,
    spent_delta_micros: int = 0,
    financial_delta_micros: int = 0,
    call_delta: int = 0,
) -> None:
    """Atomically upsert and adjust exact integer counters in `budget_windows`."""
    now = rt.now_iso()
    tx.execute(
        """
        INSERT INTO budget_windows
          (window_kind, scope_ref, window_key, spent_micros,
           financial_committed_micros, call_count, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(window_kind, scope_ref, window_key) DO UPDATE SET
          spent_micros = MAX(0, spent_micros + excluded.spent_micros),
          financial_committed_micros = MAX(
              0, financial_committed_micros + excluded.financial_committed_micros
          ),
          call_count = MAX(0, call_count + excluded.call_count),
          updated_at = excluded.updated_at
        """,
        (
            window_kind,
            scope_ref,
            window_key,
            spent_delta_micros,
            financial_delta_micros,
            call_delta,
            now,
        ),
    )


def release_financial_window(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    scope_ref: str,
    window_key: str,
    amount_micros: int,
) -> None:
    """Release reserved financial commitment from its exact persisted `YYYY-MM` window."""
    if amount_micros <= 0:
        return
    now = rt.now_iso()
    tx.execute(
        """
        UPDATE budget_windows
        SET financial_committed_micros = MAX(0, financial_committed_micros - ?),
            updated_at = ?
        WHERE window_kind = 'company_monthly' AND scope_ref = ? AND window_key = ?
        """,
        (amount_micros, now, scope_ref, window_key),
    )

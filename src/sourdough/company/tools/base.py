"""Shared base classes, dependency container, and argument helpers for Company OS tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sourdough.company.tasks import get_task
from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import AuthorizationError, ConflictError
from sourdough.foundation.ports import ToolOutcome
from sourdough.foundation.types import (
    ActionRisk,
    IsolationScope,
    JsonObject,
    Provenance,
)
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.sessions import append_session_event, get_session

if TYPE_CHECKING:
    from sourdough.company.merge_gate import MergeGateService
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import (
        BlobStore,
        GitProvider,
        SandboxHandle,
        SandboxProvider,
        ToolContext,
    )
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.platform.db.runtime import CompanyDatabase, SqlReadHandle, SqlWriteHandle
    from sourdough.security.gateway import OutboundTrafficGuard

type ExternalExecutor = Callable[[ToolContext, str, str, JsonObject], Awaitable[JsonObject]]


@dataclass(slots=True)
class CachedSandboxState:
    """Verified post-sync warm sandbox snapshot for incremental delta syncing."""

    handle: SandboxHandle
    synced_sha: str
    baseline: dict[str, str]
    baseline_modes: dict[str, int]
    tree_blob_shas: dict[str, str]


@dataclass(slots=True)
class CompanyToolDependencies:
    """Shared per-company dependencies injected into all built-in agent `Tool` handlers."""

    company_id: str
    db: CompanyDatabase
    git: GitProvider
    blob_store: BlobStore
    sandbox: SandboxProvider
    merge_gate: MergeGateService
    config: RuntimeConfig
    clock: Clock
    scrubber: SecretScrubber
    traffic_guard: OutboundTrafficGuard
    external_executor: ExternalExecutor | None = None
    active_sandboxes: dict[str, CachedSandboxState] | None = None


class BaseCompanyTool:
    """Shared metadata base for built-in Company OS tools."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        input_schema: JsonObject,
        action_risk: ActionRisk,
        provenance_output: Provenance,
        allowed_scopes: frozenset[IsolationScope],
        stateful: bool,
        deps: CompanyToolDependencies,
    ) -> None:
        """Bind immutable tool contract metadata and per-company dependencies."""
        self._name = name
        self._description = description
        self._input_schema = input_schema
        self._action_risk = action_risk
        self._provenance = provenance_output
        self._scopes = allowed_scopes
        self._stateful = stateful
        self.deps = deps

    @property
    def name(self) -> str:
        """Return canonical tool name."""
        return self._name

    @property
    def description(self) -> str:
        """Return concise tool description."""
        return self._description

    @property
    def input_schema(self) -> JsonObject:
        """Return JSON Schema for tool arguments."""
        return self._input_schema

    @property
    def action_risk(self) -> ActionRisk:
        """Return static action risk class."""
        return self._action_risk

    @property
    def provenance_output(self) -> Provenance:
        """Return default provenance tag for tool output."""
        return self._provenance

    @property
    def allowed_isolation_scopes(self) -> frozenset[IsolationScope]:
        """Return isolation scopes permitted to invoke this tool."""
        return self._scopes

    @property
    def is_stateful_or_yielding(self) -> bool:
        """Return True when parallel execution must serialize this tool."""
        return self._stateful


def str_arg(args: JsonObject, key: str, default: str = "") -> str:
    """Extract a string argument with a safe default."""
    val = args.get(key)
    return val if isinstance(val, str) else default


def opt_str_arg(args: JsonObject, key: str) -> str | None:
    """Extract an optional non-blank string argument."""
    val = args.get(key)
    return val.strip() if isinstance(val, str) and val.strip() else None


def int_arg(args: JsonObject, key: str, default: int) -> int:
    """Extract a strict integer argument (excluding booleans)."""
    val = args.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else default


def assert_live_session_lease(
    handle: SqlReadHandle | SqlWriteHandle,
    ctx: ToolContext,
    *,
    clock: Clock,
) -> None:
    """Fail closed if company is paused or the session lost/expired its running lease epoch."""
    company = get_company(handle)
    if company.status != "active" or company.paused:
        raise ConflictError("company_paused", "Company is paused; aborting leased tool mutation.")
    ses = get_session(handle, ctx.session_id)
    expired = ses.lease_expires_at is None or ses.lease_expires_at <= format_utc(clock.now_utc())
    if ses.status != "running" or ses.lease_epoch != ctx.lease_epoch or expired:
        raise ConflictError(
            "session_lease_lost",
            f"Session '{ctx.session_id}' lost or expired its running lease epoch.",
        )


def assert_work_owner(
    handle: SqlReadHandle | SqlWriteHandle,
    ctx: ToolContext,
    *,
    company_id: str,
    clock: Clock,
) -> None:
    """Restrict shared work context and branch integration to the live task owner."""
    assert_live_session_lease(handle, ctx, clock=clock)
    owner = handle.fetchone(
        "SELECT 1 FROM sessions s JOIN tasks t ON t.task_id=s.task_id "
        "WHERE s.session_id=? AND s.task_id=? AND s.agent_id=? AND t.owner_agent_id=s.agent_id "
        "AND t.git_branch=? AND t.review_branch IS NULL AND s.parent_session_id IS NULL "
        "AND s.isolation_scope='standard' AND s.fresh_context=0;",
        (ctx.session_id, ctx.task_id, ctx.agent_id, f"task/{ctx.task_id}"),
    )
    if ctx.company_id != company_id or ctx.isolation_scope != "standard" or owner is None:
        raise AuthorizationError(
            "work_owner_required", "This action requires the owning standard work session."
        )


def persist_tool_result_in_tx(
    tx: SqlWriteHandle,
    deps: CompanyToolDependencies,
    *,
    ctx: ToolContext,
    tool_name: str,
    result_payload: JsonObject,
    pre_built_event: tuple[JsonObject, str | None] | None = None,
) -> ToolOutcome:
    """Pair a successful internal tool call with its mutation under the same session lease."""
    payload, blob_ref = pre_built_event or (
        {
            "tool_call_id": ctx.tool_call_id,
            "tool_name": tool_name,
            "status": "ok",
            "result": dict(result_payload),
        },
        None,
    )
    append_session_event(
        tx,
        session_id=ctx.session_id,
        event_type="tool_result",
        provenance="internal_workspace",
        payload=payload,
        clock=deps.clock,
        expected_lease_epoch=ctx.lease_epoch,
        require_running=True,
        blob_ref=blob_ref,
        scrubber=deps.scrubber,
    )
    return ToolOutcome(
        payload=result_payload, provenance="internal_workspace", status="already_persisted"
    )


def assert_workspace_readable(ctx: ToolContext) -> None:
    """Enforce that `workspace_blind` sessions can never read workspace Git state."""
    if ctx.isolation_scope == "workspace_blind":
        raise AuthorizationError(
            "workspace_blind_workspace_denied",
            "workspace_blind sessions cannot access company workspace files.",
        )


def assert_session_owns_blob_for_blind(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    ctx: ToolContext,
    blob_id: str,
) -> None:
    """Restrict `workspace_blind` sessions to blobs emitted within their own session."""
    if ctx.isolation_scope != "workspace_blind":
        return
    direct = handle.fetchone(
        "SELECT 1 AS hit FROM session_events "
        "WHERE session_id = ? AND event_type = 'tool_result' AND blob_ref = ? LIMIT 1;",
        (ctx.session_id, blob_id),
    )
    if direct is None:
        raise AuthorizationError(
            "workspace_blind_blob_denied",
            "workspace_blind sessions may only read blobs created in their own session.",
        )


def assigned_workspace_ref(handle: SqlReadHandle | SqlWriteHandle, ctx: ToolContext) -> str | None:
    """Use the latest assignment the issuing turn actually saw, even during a redirect."""
    if ctx.isolation_scope != "read_only":
        return None
    row = handle.fetchone(
        "SELECT workspace_sha AS sha FROM session_events "
        "WHERE session_id = ? AND event_type = 'turn_input' AND event_seq <= COALESCE(("
        " SELECT turn_start_event_seq FROM session_events "
        " WHERE session_id = ? AND event_type = 'llm_output' AND event_seq = ?"
        "), event_seq) ORDER BY event_seq DESC LIMIT 1;",
        (ctx.session_id, ctx.session_id, ctx.llm_output_event_seq),
    )
    return str(row["sha"]) if row and row["sha"] else None


def resolve_read_ref(
    deps: CompanyToolDependencies,
    ctx: ToolContext,
    requested_ref: str | None,
) -> str:
    """Resolve explicit, assigned, review, active branch or pinned base references in order."""
    if requested_ref:
        return requested_ref
    with deps.db.read_conn() as ro:
        assigned = assigned_workspace_ref(ro, ctx)
        if assigned:
            return assigned
        task = get_task(ro, ctx.task_id)
    if task.review_branch:
        return task.review_branch
    if deps.git.head_sha(deps.company_id, task.git_branch) is not None:
        return task.git_branch
    return task.base_commit_sha

"""Execution DIP contracts closing the boundary between company/ and agent/."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypedDict, Unpack

from sourdough.foundation.contracts.sandbox import ExecRequest, RepoMountSpec, SandboxPolicy
from sourdough.foundation.contracts.state_models import ShiftStatus

ShiftKind = Literal["standard", "consolidation"]


@dataclass(frozen=True, slots=True)
class ShiftActionTrace:
    """Single action invocation captured at Plane 1 ActionGateway for ShiftReceipt."""

    action: str
    mutating: bool
    outcome: Literal["allowed", "denied", "error"]
    error_code: str | None = None
    resource: str = "*"


@dataclass(frozen=True, slots=True)
class ShiftActionSummary:
    """Permanent shift-wide action counters alongside the bounded action trace buffer."""

    traces: tuple[ShiftActionTrace, ...] = ()
    total_actions: int = 0
    mutating_actions: int = 0
    denied_actions: int = 0
    omitted_actions: int = 0


@dataclass(frozen=True, slots=True)
class ShiftReceipt:
    """Boundary-parsed single source of truth for one settled Shift."""

    shift_id: str
    agent_id: str
    shift_kind: ShiftKind
    session_scope: str
    status: ShiftStatus
    no_op: bool
    error_code: str | None = None
    mutating_action_count: int = 0
    total_actions: int = 0
    denied_actions: int = 0
    omitted_actions: int = 0
    actions: tuple[ShiftActionTrace, ...] = ()
    llm_requests: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    peak_context_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    changed_files: tuple[str, ...] = ()
    branches_pushed: tuple[str, ...] = ()
    outcome_summary: str = ""


@dataclass(frozen=True, slots=True)
class ShiftTriggerEvent:
    """Single claimed Inbox trigger summarized into /tmp/shift_prompt.md."""

    event_id: str
    topic: str
    payload: Mapping[str, Any]
    trust: Literal["internal", "untrusted_external"] = "internal"
    source: str = ""


@dataclass(frozen=True, slots=True)
class ShiftExecutionInput:
    """Authoritative shift execution descriptor handed from CompanyDispatcher to ShiftRunner."""

    instance_id: str
    shift_id: str
    agent_id: str
    name: str
    fencing_token: int
    adapter: str
    provider: str
    model: str
    reasoning_effort: str
    mission: str
    sandbox_image: str
    sandbox_policy: SandboxPolicy
    repo_mount: RepoMountSpec
    gateway_url: str
    shift_token: str
    triggers: tuple[ShiftTriggerEvent, ...]
    authorized_actions: tuple[str, ...] = ()
    is_consolidation: bool = False
    reset_session: bool = False
    shift_timeout_seconds: float = 300.0
    finalize_timeout_seconds: float = 45.0
    session_scope: str = "main"
    shift_kind: ShiftKind = "standard"
    wake_context_md: str = ""
    cold_start_hydration_md: str = ""
    deferred_context_md: str = ""
    role: str = ""
    run_token: str = ""
    consolidation_digest: bytes | None = None
    consolidation_outcomes_digest: bytes | None = None
    consolidation_feedback_digest: bytes | None = None
    max_turns: int = 0


@dataclass(frozen=True, slots=True)
class ShiftExecutionResult:
    """Deterministic settlement summary returned from ShiftRunner to CompanyDispatcher."""

    shift_id: str
    status: ShiftStatus
    sandbox_id: str | None = None
    repo_before_sha: str | None = None
    repo_after_sha: str | None = None
    no_op: bool = False
    error_code: str | None = None
    summary: str = ""
    receipt: ShiftReceipt | None = None
    sync_conflict_branch: str | None = None
    consolidation_diverted_branch: str | None = None
    cleanup_incomplete: bool = False


@dataclass(frozen=True, slots=True)
class ConsolidationOutcomeInput:
    """Outcome record from a completed WorkItem staged into Memory Consolidation."""

    entry_id: int
    work_id: str
    title: str
    expected_outcome: str
    outcome_status: str
    summary: str
    body: str
    meta: Mapping[str, Any] = field(default_factory=dict)
    created_at_ns: int = 0


@dataclass(frozen=True, slots=True)
class ConsolidationFeedbackInput:
    """Contrastive feedback signal (review critique, escalation, failed verify, audit deny)."""

    entry_id: int
    source_kind: Literal["review_feedback", "escalation", "verification_failed", "audit_denied"]
    work_id: str
    summary: str
    body: str
    created_at_ns: int = 0


@dataclass(frozen=True, slots=True)
class ConsolidationPlan:
    """Decision whether to skip Dreaming at $0 or stage shift, outcome & feedback digests."""

    should_run: bool
    newest_shift_id: str | None = None
    digest_bytes: bytes = b""
    activity_shift_count: int = 0
    newest_outcome_entry_id: int | None = None
    outcome_digest_bytes: bytes = b""
    outcome_count: int = 0
    newest_feedback_entry_id: int | None = None
    newest_audit_denied_ns: int | None = None
    feedback_digest_bytes: bytes = b""
    feedback_count: int = 0


class ConsolidationPlannerPort(Protocol):
    """DIP port for Plane 1 Dreaming / Memory Consolidation planning & cursor management."""

    def read_cursor(self, agent_id: str) -> str | None: ...

    def read_outcome_cursor(self, agent_id: str) -> int: ...

    def read_feedback_cursor(self, agent_id: str) -> int: ...

    def read_audit_denied_cursor(self, agent_id: str) -> int: ...

    def plan(
        self,
        agent_id: str,
        recent_records: Sequence[SessionRecord],
        *,
        recent_outcomes: Sequence[ConsolidationOutcomeInput] = (),
        recent_feedback: Sequence[ConsolidationFeedbackInput] = (),
        min_shifts: int = 1,
    ) -> ConsolidationPlan: ...

    def advance_cursor(
        self,
        agent_id: str,
        shift_id: str | None,
        *,
        updated_at_ns: int,
        **opts: Unpack[CursorAdvanceOptions],
    ) -> None: ...

    def record_diversion(
        self,
        agent_id: str,
        branch: str,
        *,
        shift_id: str | None,
        updated_at_ns: int,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """Canonical Plane 1 JSONL session transcript entry stored strictly in AgentStateDir."""

    shift_id: str
    agent_id: str
    occurred_at_ns: int
    kind: Literal["shift_start", "assistant", "action_call", "error", "shift_end"]
    data: Mapping[str, Any] = field(default_factory=dict)


class SessionStore(Protocol):
    """Canonical Plane 1 JSONL session store under AgentStateDir (never mounted in Plane 2)."""

    def append(self, agent_id: str, record: SessionRecord) -> None: ...

    def read_recent(self, agent_id: str, *, limit: int = 50) -> Sequence[SessionRecord]: ...

    def read_shift(self, agent_id: str, shift_id: str) -> Sequence[SessionRecord]: ...


class AgentAdapter(Protocol):
    """Extensible harness execution adapter (default: unified AcpAdapter via acpx)."""

    adapter_name: str

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]: ...

    def build_exec_request(
        self,
        shift: ShiftExecutionInput,
        *,
        prompt_path: str,
        warm_sandbox: bool,
    ) -> ExecRequest: ...

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None: ...


class CursorAdvanceOptions(TypedDict, total=False):
    """Optional high-water mark offsets updated alongside a consolidation cursor advance."""

    outcome_entry_id: int | None
    feedback_entry_id: int | None
    audit_denied_ns: int | None


class ShiftRunner(Protocol):
    """DIP boundary implemented by agent/runner.py and invoked by company/dispatch/dispatcher.py."""

    async def run_shift(self, shift: ShiftExecutionInput) -> ShiftExecutionResult: ...

    async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool: ...

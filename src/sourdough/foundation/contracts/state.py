"""Port 3: Bounded-context StateStore & UnitOfWork Protocols (22 Core OS tables)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Literal, Protocol, TypedDict, Unpack

from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    AgentStatus,
    ApprovalRequestRecord,
    ApprovalStatus,
    ArtifactKind,
    ArtifactRecord,
    AuditLogRecord,
    AuditOutcome,
    BindingKind,
    BoardAckRecord,
    ConnectorOutboxRecord,
    ConnectorRecord,
    EventSubscriptionRecord,
    InboxItemRecord,
    InboxState,
    LedgerAccountRecord,
    LedgerEntryRecord,
    LedgerTransactionRecord,
    LedgerTxStatus,
    OperationalSignalRecord,
    OutboxState,
    PolicyBindingRecord,
    PolicyRecord,
    PolicyStatementRecord,
    ShiftRecord,
    ShiftStatus,
    SignalCategory,
    SignalSeverity,
    SignalStatus,
    TimerRecord,
    TimerStatus,
    UsageRecord,
    WorkEntryKind,
    WorkEntryRecord,
    WorkExecutionStats,
    WorkItemRecord,
    WorkKind,
    WorkOutcomeStatus,
    WorkRelationKind,
    WorkRelationRecord,
    WorkStatus,
    WorkSubtreeUsage,
)


class FinishShiftOptions(TypedDict, total=False):
    """Optional fields settled alongside shift completion."""

    repo_after_sha: str | None
    error_code: str | None
    fencing_token: int | None


class ShiftQueryOptions(TypedDict, total=False):
    """Filter options for listing persisted shifts."""

    agent_id: str | None
    status: ShiftStatus | None
    work_id: str | None
    since_ns: int | None
    until_ns: int | None
    limit: int
    offset: int


class WorkQueryOptions(TypedDict, total=False):
    """Filter options for listing persisted work items."""

    status: WorkStatus | None
    assignee_id: str | None
    kind: WorkKind | None
    outcome_status: WorkOutcomeStatus | None
    parent_id: str | None
    limit: int


class OutboxQueryOptions(TypedDict, total=False):
    """Filter options for querying succeeded connector_outbox records."""

    connector_id: str | None
    action_names: Sequence[str]
    action_suffix: str | None
    work_id: str | None
    idempotency_key: str | None
    min_created_at_ns: int | None
    limit: int


class AuditQueryOptions(TypedDict, total=False):
    """Filter options for listing append-only audit_log entries."""

    actor_id: str | None
    outcome: AuditOutcome | None
    trace_id: str | None
    shift_id: str | None
    since_ns: int | None
    until_ns: int | None
    limit: int


class HumanGateQueryOptions(TypedDict, total=False):
    """Optional SoD filters for human-gate approval candidate lookup."""

    action: str | None
    exclude_deciders: Sequence[str]
    allowed_deciders: Sequence[str] | None
    limit: int


class ApprovalDecisionOptions(TypedDict, total=False):
    """Optional audit note and timestamps recorded alongside an approval decision."""

    decision_note: str
    consumed_at_ns: int | None
    executed_at_ns: int | None


class ApprovalConsumeOptions(TypedDict):
    """Required caller binding tuple verified atomically on approval consumption."""

    requester_id: str
    action: str
    resource: str
    args_hash: str
    now_ns: int


class SignalQueryOptions(TypedDict, total=False):
    """Filter options for listing durable operational signals."""

    status: SignalStatus | None
    category: SignalCategory | None
    severity: SignalSeverity | None
    resource_ref: str | None
    since_ns: int | None
    limit: int


@dataclass(frozen=True, slots=True)
class DerivedAccountBalance:
    """Non-authoritative balance aggregated from immutable ledger_entries."""

    account_id: str
    code: str
    currency: str
    minor_exponent: int
    posted_debit_minor: int
    posted_credit_minor: int
    pending_debit_minor: int
    pending_credit_minor: int


class AgentStore(Protocol):
    def get(self, agent_id: str) -> AgentRecord | None: ...
    def list(self, *, status: AgentStatus | None = None) -> Sequence[AgentRecord]: ...
    def insert(self, record: AgentRecord) -> None: ...
    def update_profile_and_mission(
        self,
        agent_id: str,
        *,
        execution_profile_ref: str,
        mission: str,
        role: str | None = None,
    ) -> AgentRecord: ...
    def set_budget_override(
        self, agent_id: str, budget_override_json: str | None
    ) -> AgentRecord: ...
    def retire(self, agent_id: str, *, retired_at_ns: int) -> AgentRecord: ...


class PolicyStore(Protocol):
    def get_policy(self, policy_id: str) -> PolicyRecord | None: ...
    def get_policy_by_name(self, name: str) -> PolicyRecord | None: ...
    def list_policies(self) -> Sequence[PolicyRecord]: ...
    def list_statements(self, policy_id: str) -> Sequence[PolicyStatementRecord]: ...
    def upsert_policy(
        self,
        policy: PolicyRecord,
        statements: Sequence[PolicyStatementRecord],
        *,
        expected_version: int | None = None,
    ) -> PolicyRecord: ...
    def get_binding(self, binding_id: str) -> PolicyBindingRecord | None: ...
    def list_active_bindings(
        self,
        subject_id: str,
        *,
        now_ns: int,
        binding_kind: BindingKind | None = None,
    ) -> Sequence[PolicyBindingRecord]: ...
    def list_active_bindings_for_policy(
        self,
        policy_id: str,
        *,
        now_ns: int,
    ) -> Sequence[PolicyBindingRecord]: ...
    def bind_policy(self, binding: PolicyBindingRecord) -> None: ...
    def revoke_binding(self, binding_id: str, *, revoked_at_ns: int) -> bool: ...


@dataclass(frozen=True, slots=True)
class InboxSettlementUpdate:
    """Fenced inbox settlement parameters supporting per-item dead-lettering."""

    shift_id: str
    final_state: Literal["done", "queued", "dead_letter"]
    updated_at_ns: int
    next_attempt_at_ns: int | None = None
    last_error: str | None = None
    fencing_token: int | None = None
    max_attempts: int | None = None


class SchedulerStore(Protocol):
    def upsert_subscription(self, sub: EventSubscriptionRecord) -> None: ...
    def delete_subscription(self, agent_id: str, label: str) -> bool: ...
    def list_subscriptions(
        self, *, agent_id: str | None = None, enabled_only: bool = True
    ) -> Sequence[EventSubscriptionRecord]: ...
    def upsert_timer(self, timer: TimerRecord) -> None: ...
    def get_timer(self, timer_id: str) -> TimerRecord | None: ...
    def list_timers(
        self,
        *,
        agent_id: str | None = None,
        status: TimerStatus | None = None,
        limit: int = 500,
    ) -> Sequence[TimerRecord]: ...
    def list_due_timers(
        self,
        *,
        now_ns: int,
        limit: int = 50,
        exclude_agent_ids: Sequence[str] = (),
    ) -> Sequence[TimerRecord]: ...
    def update_timer_schedule(
        self,
        timer_id: str,
        *,
        due_at_ns: int,
        status: TimerStatus,
        fire_count: int,
        updated_at_ns: int,
    ) -> None: ...
    def enqueue_inbox_idempotent(self, item: InboxItemRecord) -> bool: ...
    def list_due_agent_ids(
        self, *, now_ns: int, limit: int = 32, coalesce_ns: int = 0
    ) -> Sequence[str]: ...
    def claim_next_batch(
        self,
        agent_id: str,
        *,
        shift_id: str,
        now_ns: int,
        lease_expires_at_ns: int,
        max_batch_size: int,
    ) -> tuple[int, Sequence[InboxItemRecord]]: ...
    def settle_inbox_shift_fenced(self, update: InboxSettlementUpdate) -> int: ...
    def insert_shift(self, shift: ShiftRecord) -> None: ...
    def set_shift_metadata(
        self,
        shift_id: str,
        *,
        sandbox_id: str | None = None,
        repo_before_sha: str | None = None,
        no_op: bool | None = None,
    ) -> None: ...
    def finish_shift(
        self,
        shift_id: str,
        *,
        status: ShiftStatus,
        finished_at_ns: int,
        **opts: Unpack[FinishShiftOptions],
    ) -> bool: ...
    def get_shift(self, shift_id: str) -> ShiftRecord | None: ...
    def list_shifts(
        self,
        **opts: Unpack[ShiftQueryOptions],
    ) -> Sequence[ShiftRecord]: ...
    def get_running_shift(self, agent_id: str) -> ShiftRecord | None: ...
    def list_inbox_items(
        self,
        *,
        agent_id: str | None = None,
        state: InboxState | None = None,
        limit: int = 100,
    ) -> Sequence[InboxItemRecord]: ...
    def retry_inbox_item(self, item_id: str, *, now_ns: int) -> InboxItemRecord | None: ...
    def cancel_inbox_item(self, item_id: str, *, now_ns: int) -> InboxItemRecord | None: ...
    def reclaim_expired_shifts(
        self,
        *,
        now_ns: int,
        reclaim_all_running: bool = False,
        max_attempts: int = 5,
        limit: int = 64,
    ) -> Sequence[str]: ...


class CollabStore(Protocol):
    def create_work_item(self, item: WorkItemRecord) -> WorkItemRecord: ...
    def get_work_item(self, work_id: str) -> WorkItemRecord | None: ...
    def list_work_items(
        self,
        **opts: Unpack[WorkQueryOptions],
    ) -> Sequence[WorkItemRecord]: ...
    def list_children(self, parent_id: str) -> Sequence[WorkItemRecord]: ...
    def find_work_items_by_branch(self, branch: str) -> Sequence[WorkItemRecord]: ...
    def update_work_item_cas(
        self, item: WorkItemRecord, *, expected_version: int
    ) -> WorkItemRecord: ...
    def list_blockers(self, work_id: str) -> Sequence[str]: ...
    def list_dependents(self, blocked_by_work_id: str) -> Sequence[str]: ...
    def add_relation(self, edge: WorkRelationRecord) -> None: ...
    def remove_relation(
        self, source_work_id: str, target_work_id: str, relation_kind: WorkRelationKind
    ) -> bool: ...
    def list_relations(
        self,
        work_id: str,
        *,
        relation_kind: WorkRelationKind | None = None,
    ) -> tuple[Sequence[WorkRelationRecord], Sequence[WorkRelationRecord]]: ...
    def add_work_entry(self, entry: WorkEntryRecord) -> tuple[WorkEntryRecord, bool]: ...
    def get_work_entry(self, entry_id: int) -> WorkEntryRecord | None: ...
    def list_work_entries(
        self,
        work_id: str,
        *,
        kind: WorkEntryKind | None = None,
        limit: int = 50,
        after_entry_id: int | None = None,
    ) -> Sequence[WorkEntryRecord]: ...
    def list_recent_work_entries(
        self, work_id: str, *, limit: int = 8
    ) -> Sequence[WorkEntryRecord]: ...
    def update_work_entry_meta(self, entry_id: int, *, meta_json: str) -> None: ...
    def list_entries_by_kinds(
        self,
        kinds: Sequence[WorkEntryKind],
        *,
        since_ns: int | None = None,
        after_entry_id: int | None = None,
        limit: int = 200,
    ) -> Sequence[WorkEntryRecord]: ...
    def list_entry_replies(self, root_entry_ids: Sequence[int]) -> Sequence[WorkEntryRecord]: ...
    def list_open_elicitations(
        self, *, work_id: str | None = None, target_id: str | None = None
    ) -> Sequence[WorkEntryRecord]: ...
    def list_outcomes_for_agent(
        self, agent_id: str, *, after_entry_id: int = 0, limit: int = 50
    ) -> Sequence[tuple[WorkEntryRecord, WorkItemRecord]]: ...
    def list_feedback_for_agent(
        self, agent_id: str, *, after_entry_id: int = 0, limit: int = 50
    ) -> Sequence[tuple[WorkEntryRecord, WorkItemRecord]]: ...
    def get_work_execution_stats(self, work_id: str) -> WorkExecutionStats: ...
    def get_work_subtree_usage(
        self,
        work_ids: Sequence[str],
        *,
        candidate_shift_ids: Sequence[str] | None = None,
    ) -> WorkSubtreeUsage: ...


class OutboxStateOptions(TypedDict, total=False):
    """Optional fields updated alongside connector_outbox state transitions."""

    external_ref_id: str | None
    receipt_redacted_json: str | None
    error_code: str | None
    next_reconcile_at_ns: int | None
    increment_attempt: bool


class ConnectorStore(Protocol):
    def upsert_connector(self, record: ConnectorRecord) -> None: ...
    def get_connector(self, name: str) -> ConnectorRecord | None: ...
    def get_connector_by_id(self, connector_id: str) -> ConnectorRecord | None: ...
    def list_connectors(self) -> Sequence[ConnectorRecord]: ...
    def delete_connector(self, name: str) -> bool: ...
    def update_stream_cursor(
        self, name: str, *, stream_cursor: str | None, updated_at_ns: int
    ) -> bool: ...
    def prepare_outbox(self, record: ConnectorOutboxRecord) -> ConnectorOutboxRecord: ...
    def get_outbox(self, outbox_id: str) -> ConnectorOutboxRecord | None: ...
    def get_outbox_by_key(self, idempotency_key: str) -> ConnectorOutboxRecord | None: ...
    def update_outbox_state(
        self,
        outbox_id: str,
        *,
        state: OutboxState,
        updated_at_ns: int,
        **opts: Unpack[OutboxStateOptions],
    ) -> bool: ...
    def list_outbox(
        self, *, states: Sequence[OutboxState] | None = None, limit: int = 50
    ) -> Sequence[ConnectorOutboxRecord]: ...

    def find_succeeded_outbox_ids(
        self,
        **opts: Unpack[OutboxQueryOptions],
    ) -> tuple[str, ...]: ...
    def count_outbox_for_connector(
        self,
        connector_id: str,
        *,
        states: Sequence[OutboxState] | None = None,
        since_ns: int | None = None,
    ) -> int: ...
    def list_due_outbox_reconciles(
        self,
        now_ns: int,
        *,
        limit: int = 20,
        exclude_connector_ids: Sequence[str] | None = None,
    ) -> Sequence[ConnectorOutboxRecord]: ...


class AuditStore(Protocol):
    """Strictly append-only security audit store (MUST NOT expose UPDATE or DELETE)."""

    def append(self, record: AuditLogRecord) -> None: ...
    def list_entries(
        self,
        **opts: Unpack[AuditQueryOptions],
    ) -> Sequence[AuditLogRecord]: ...
    def list_by_action(
        self,
        action: str,
        *,
        since_ns: int | None = None,
        until_ns: int | None = None,
        limit: int = 200,
    ) -> Sequence[AuditLogRecord]: ...


class LedgerStore(Protocol):
    """Corporate General Ledger & AI Usage store (entries and posted txs are immutable)."""

    def create_account(self, account: LedgerAccountRecord) -> None: ...
    def get_account_by_code(self, code: str) -> LedgerAccountRecord | None: ...
    def list_accounts(self) -> Sequence[LedgerAccountRecord]: ...
    def post_transaction(
        self, tx: LedgerTransactionRecord, entries: Sequence[LedgerEntryRecord]
    ) -> LedgerTransactionRecord: ...
    def transition_pending_transaction(
        self,
        tx_id: str,
        *,
        new_status: Literal["posted", "voided"],
        at_ns: int,
    ) -> LedgerTransactionRecord: ...
    def get_transaction_by_key(self, idempotency_key: str) -> LedgerTransactionRecord | None: ...
    def list_transactions(
        self, *, status: LedgerTxStatus | None = None, limit: int = 50
    ) -> Sequence[LedgerTransactionRecord]: ...

    def find_posted_tx_by_source_ref(self, source_ref: str) -> str | None: ...
    def list_entries(self, tx_id: str) -> Sequence[LedgerEntryRecord]: ...
    def compute_balances(self) -> Sequence[DerivedAccountBalance]: ...
    def record_usage(self, usage: UsageRecord) -> bool: ...
    def list_usage(
        self,
        *,
        agent_id: str | None = None,
        shift_id: str | None = None,
        since_ns: int | None = None,
        until_ns: int | None = None,
        limit: int = 50,
    ) -> Sequence[UsageRecord]: ...
    def summarize_usage_since(self, since_ns: int) -> Mapping[str, tuple[int, int]]: ...


class BoardStateStore(Protocol):
    """Durable Board oversight state store."""

    def get_board_ack(self, scope: str = "board") -> BoardAckRecord | None: ...
    def upsert_board_ack(self, record: BoardAckRecord) -> BoardAckRecord: ...
    def insert_board_ack_if_absent(self, record: BoardAckRecord) -> bool: ...


class ArtifactStore(Protocol):
    """Durable artifact metadata store (content-addressed blobs and delivery spills)."""

    def insert(self, record: ArtifactRecord) -> ArtifactRecord: ...
    def get(self, artifact_id: str) -> ArtifactRecord | None: ...
    def list(
        self,
        *,
        kind: ArtifactKind | None = None,
        work_id: str | None = None,
        shift_id: str | None = None,
        created_by: str | None = None,
        limit: int = 50,
    ) -> Sequence[ArtifactRecord]: ...
    def count_by_sha256(self, sha256: str) -> int: ...
    def delete_expired_spills(
        self, *, older_than_ns: int, limit: int = 500
    ) -> Sequence[ArtifactRecord]: ...


class ApprovalStore(Protocol):
    """Durable dual-control approval request store (atomic decide + single-use consume)."""

    def create(self, record: ApprovalRequestRecord) -> ApprovalRequestRecord: ...
    def get(self, approval_id: str) -> ApprovalRequestRecord | None: ...
    def find_matching_pending(
        self,
        *,
        requester_id: str,
        action: str,
        resource: str,
        args_hash: str,
        now_ns: int,
    ) -> ApprovalRequestRecord | None: ...
    def find_matching_approved(
        self,
        *,
        requester_id: str,
        action: str,
        resource: str,
        args_hash: str,
        now_ns: int,
    ) -> ApprovalRequestRecord | None: ...
    def list(
        self,
        *,
        status: ApprovalStatus | None = None,
        requester_id: str | None = None,
        work_id: str | None = None,
        limit: int = 50,
        now_ns: int | None = None,
    ) -> Sequence[ApprovalRequestRecord]: ...
    def list_human_gate_candidates(
        self,
        work_id: str,
        *,
        now_ns: int,
        **opts: Unpack[HumanGateQueryOptions],
    ) -> Sequence[ApprovalRequestRecord]: ...
    def decide(
        self,
        approval_id: str,
        *,
        status: ApprovalStatus,
        decided_by: str,
        **opts: Unpack[ApprovalDecisionOptions],
    ) -> ApprovalRequestRecord: ...
    def consume(
        self,
        approval_id: str,
        **opts: Unpack[ApprovalConsumeOptions],
    ) -> ApprovalRequestRecord | None: ...
    def mark_execution_outcome(
        self,
        approval_id: str,
        *,
        status: Literal["executed", "failed"],
        executed_at_ns: int,
        decision_note: str | None = None,
    ) -> ApprovalRequestRecord: ...
    def expire_pending(self, *, now_ns: int, limit: int = 200) -> int: ...


class SignalStore(Protocol):
    """Durable operational_signals store with active dedupe upsert, ack, and resolve."""

    def upsert_active(
        self, record: OperationalSignalRecord
    ) -> tuple[OperationalSignalRecord, bool]: ...
    def get(self, signal_id: str) -> OperationalSignalRecord | None: ...
    def get_active_by_dedupe_key(self, dedupe_key: str) -> OperationalSignalRecord | None: ...
    def list(
        self,
        **opts: Unpack[SignalQueryOptions],
    ) -> Sequence[OperationalSignalRecord]: ...
    def count(
        self,
        *,
        status: SignalStatus | None = None,
        categories: Sequence[SignalCategory] | None = None,
        severity: SignalSeverity | None = None,
    ) -> int: ...
    def latest_resolved_at_ns(self, dedupe_key: str) -> int | None: ...
    def ack(self, signal_id: str, *, acked_by: str, now_ns: int) -> OperationalSignalRecord: ...
    def resolve(
        self, signal_id: str, *, resolved_by: str, now_ns: int, note: str = ""
    ) -> OperationalSignalRecord: ...


class UnitOfWork(Protocol):
    """Transactional unit of work composing all bounded-context Stores."""

    @property
    def agents(self) -> AgentStore: ...
    @property
    def policies(self) -> PolicyStore: ...
    @property
    def scheduler(self) -> SchedulerStore: ...
    @property
    def collab(self) -> CollabStore: ...
    @property
    def connectors(self) -> ConnectorStore: ...
    @property
    def audit(self) -> AuditStore: ...
    @property
    def ledger(self) -> LedgerStore: ...
    @property
    def board(self) -> BoardStateStore: ...
    @property
    def artifacts(self) -> ArtifactStore: ...
    @property
    def approvals(self) -> ApprovalStore: ...
    @property
    def signals(self) -> SignalStore: ...

    def __enter__(self) -> UnitOfWork: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...


class StateStore(Protocol):
    """Port 3 factory opening write transactions and isolated read-only sessions."""

    backend_name: str

    def begin_write(self) -> UnitOfWork: ...
    def begin_read(self) -> UnitOfWork: ...
    def close(self) -> None: ...


__all__ = [
    "AgentRecord",
    "AgentStore",
    "ApprovalRequestRecord",
    "ApprovalStatus",
    "ApprovalStore",
    "ArtifactKind",
    "ArtifactRecord",
    "ArtifactStore",
    "AuditLogRecord",
    "AuditStore",
    "BoardAckRecord",
    "BoardStateStore",
    "CollabStore",
    "ConnectorOutboxRecord",
    "ConnectorRecord",
    "ConnectorStore",
    "DerivedAccountBalance",
    "EventSubscriptionRecord",
    "InboxItemRecord",
    "InboxSettlementUpdate",
    "LedgerAccountRecord",
    "LedgerEntryRecord",
    "LedgerStore",
    "LedgerTransactionRecord",
    "OperationalSignalRecord",
    "OutboxStateOptions",
    "PolicyBindingRecord",
    "PolicyRecord",
    "PolicyStatementRecord",
    "PolicyStore",
    "SchedulerStore",
    "ShiftRecord",
    "SignalCategory",
    "SignalSeverity",
    "SignalStatus",
    "SignalStore",
    "StateStore",
    "TimerRecord",
    "UnitOfWork",
    "UsageRecord",
    "WorkEntryRecord",
    "WorkExecutionStats",
    "WorkItemRecord",
    "WorkRelationRecord",
    "WorkSubtreeUsage",
]

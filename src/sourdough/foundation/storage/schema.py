"""Authoritative 22-table Core Company OS schema (SQLAlchemy 2.0 Core, SQLite STRICT & PG)."""

from __future__ import annotations

import sqlalchemy as sa

from sourdough.foundation.storage.schema_ledger import build_ledger_tables
from sourdough.foundation.storage.schema_work import build_work_extension_tables

CORE_METADATA = sa.MetaData()

# SQLite STRICT requires INTEGER (64-bit signed) and INTEGER 0/1 for booleans;
# PostgreSQL uses BIGINT and BOOLEAN natively.
INT64 = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
BOOL_COL = sa.Boolean().with_variant(sa.Integer(), "sqlite")

# 1. Employees (1 table)
agents_table = sa.Table(
    "agents",
    CORE_METADATA,
    sa.Column("agent_id", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("role", sa.Text, nullable=False, server_default=""),
    sa.Column("avatar_type", sa.Text, nullable=False, server_default=""),
    sa.Column("avatar_color", sa.Text, nullable=False, server_default=""),
    sa.Column("agent_dir", sa.Text, nullable=False, unique=True),
    sa.Column("mission", sa.Text, nullable=False, server_default=""),
    sa.Column("adapter", sa.Text, nullable=False),
    sa.Column("provider", sa.Text, nullable=False),
    sa.Column("execution_profile_ref", sa.Text, nullable=False),
    sa.Column("fencing_token", INT64, nullable=False, server_default="1"),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("retired_at_ns", INT64, nullable=True),
    sa.Column("budget_override_json", sa.Text, nullable=True),
    sa.CheckConstraint("status IN ('active', 'retired')", name="ck_agents_status"),
    sqlite_strict=True,
)
sa.Index(
    "uq_agents_active_name_lower",
    sa.func.lower(agents_table.c.name),
    unique=True,
    sqlite_where=agents_table.c.status == "active",
    postgresql_where=agents_table.c.status == "active",
)

# 2. Dynamic Policy Authorization (3 tables)
policies_table = sa.Table(
    "policies",
    CORE_METADATA,
    sa.Column("policy_id", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False, unique=True),
    sa.Column("description", sa.Text, nullable=False, server_default=""),
    sa.Column("version", INT64, nullable=False, server_default="1"),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sqlite_strict=True,
)

policy_statements_table = sa.Table(
    "policy_statements",
    CORE_METADATA,
    sa.Column("statement_id", sa.Text, primary_key=True),
    sa.Column("policy_id", sa.Text, sa.ForeignKey("policies.policy_id"), nullable=False),
    sa.Column("effect", sa.Text, nullable=False),
    sa.Column("action_pattern", sa.Text, nullable=False),
    sa.Column("resource_pattern", sa.Text, nullable=False, server_default="*"),
    sa.Column("condition_json", sa.Text, nullable=False, server_default="{}"),
    sa.CheckConstraint(
        "effect IN ('allow', 'deny', 'require_approval')",
        name="ck_policy_statements_effect",
    ),
    sqlite_strict=True,
)
sa.Index("idx_policy_statements_policy", policy_statements_table.c.policy_id)

policy_bindings_table = sa.Table(
    "policy_bindings",
    CORE_METADATA,
    sa.Column("binding_id", sa.Text, primary_key=True),
    sa.Column("subject_id", sa.Text, nullable=False),
    sa.Column("policy_id", sa.Text, sa.ForeignKey("policies.policy_id"), nullable=False),
    sa.Column("binding_kind", sa.Text, nullable=False),
    sa.Column("resource_scope", sa.Text, nullable=False, server_default="*"),
    sa.Column("expires_at_ns", INT64, nullable=True),
    sa.Column("revoked_at_ns", INT64, nullable=True),
    sa.Column("granted_by", sa.Text, nullable=False),
    sa.Column("reason", sa.Text, nullable=False, server_default=""),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.CheckConstraint("binding_kind IN ('grant', 'boundary')", name="ck_policy_bindings_kind"),
    sqlite_strict=True,
)
sa.Index(
    "idx_policy_bindings_active",
    policy_bindings_table.c.subject_id,
    policy_bindings_table.c.binding_kind,
    sqlite_where=policy_bindings_table.c.revoked_at_ns.is_(None),
    postgresql_where=policy_bindings_table.c.revoked_at_ns.is_(None),
)

# 3. Event Router & Scheduler (4 tables)
event_subscriptions_table = sa.Table(
    "event_subscriptions",
    CORE_METADATA,
    sa.Column("subscription_id", sa.Text, primary_key=True),
    sa.Column("agent_id", sa.Text, sa.ForeignKey("agents.agent_id"), nullable=False),
    sa.Column("label", sa.Text, nullable=False),
    sa.Column("topic_pattern", sa.Text, nullable=False),
    sa.Column("resource_filter", sa.Text, nullable=True),
    sa.Column("enabled", BOOL_COL, nullable=False, server_default="1"),
    sa.Column("assigned_by", sa.Text, nullable=False),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sa.UniqueConstraint("agent_id", "label", name="uq_event_subscriptions_agent_label"),
    sqlite_strict=True,
)

timers_table = sa.Table(
    "timers",
    CORE_METADATA,
    sa.Column("timer_id", sa.Text, primary_key=True),
    sa.Column("agent_id", sa.Text, sa.ForeignKey("agents.agent_id"), nullable=False),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("label", sa.Text, nullable=False),
    sa.Column("due_at_ns", INT64, nullable=False),
    sa.Column("cron_expr", sa.Text, nullable=True),
    sa.Column("interval_ns", INT64, nullable=True),
    sa.Column("timezone", sa.Text, nullable=False, server_default="UTC"),
    sa.Column("payload_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("status", sa.Text, nullable=False, server_default="active"),
    sa.Column("fire_count", INT64, nullable=False, server_default="0"),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sa.CheckConstraint("kind IN ('once', 'recurring')", name="ck_timers_kind"),
    sa.CheckConstraint("status IN ('active', 'done', 'cancelled')", name="ck_timers_status"),
    sa.CheckConstraint(
        "(kind = 'once' AND cron_expr IS NULL AND interval_ns IS NULL) OR "
        "(kind = 'recurring' AND ((cron_expr IS NOT NULL AND interval_ns IS NULL) OR "
        "(cron_expr IS NULL AND interval_ns IS NOT NULL AND interval_ns > 0)))",
        name="ck_timers_schedule",
    ),
    sqlite_strict=True,
)
sa.Index("idx_timers_due", timers_table.c.status, timers_table.c.due_at_ns)

inbox_table = sa.Table(
    "inbox",
    CORE_METADATA,
    sa.Column("item_id", sa.Text, primary_key=True),
    sa.Column("agent_id", sa.Text, sa.ForeignKey("agents.agent_id"), nullable=False),
    sa.Column("event_id", sa.Text, nullable=False),
    sa.Column("topic", sa.Text, nullable=False),
    sa.Column("event_payload_json", sa.Text, nullable=False),
    sa.Column("priority", sa.Integer, nullable=False),
    sa.Column("state", sa.Text, nullable=False, server_default="queued"),
    sa.Column("attempt_count", sa.Integer, nullable=False, server_default="0"),
    sa.Column("next_attempt_at_ns", INT64, nullable=False),
    sa.Column("shift_id", sa.Text, nullable=True),
    sa.Column("fencing_token", INT64, nullable=True),
    sa.Column("lease_expires_at_ns", INT64, nullable=True),
    sa.Column("last_error", sa.Text, nullable=True),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sa.UniqueConstraint("agent_id", "event_id", name="uq_inbox_agent_event"),
    sa.CheckConstraint("priority BETWEEN 0 AND 4", name="ck_inbox_priority"),
    sa.CheckConstraint(
        "state IN ('queued', 'running', 'batched', 'done', 'cancelled', 'dead_letter')",
        name="ck_inbox_state",
    ),
    sqlite_strict=True,
)
sa.Index(
    "idx_inbox_one_running",
    inbox_table.c.agent_id,
    unique=True,
    sqlite_where=inbox_table.c.state == "running",
    postgresql_where=inbox_table.c.state == "running",
)
sa.Index(
    "idx_inbox_active",
    inbox_table.c.agent_id,
    inbox_table.c.priority,
    inbox_table.c.next_attempt_at_ns,
    sqlite_where=inbox_table.c.state.in_(["queued", "running"]),
    postgresql_where=inbox_table.c.state.in_(["queued", "running"]),
)

shifts_table = sa.Table(
    "shifts",
    CORE_METADATA,
    sa.Column("shift_id", sa.Text, primary_key=True),
    sa.Column("agent_id", sa.Text, sa.ForeignKey("agents.agent_id"), nullable=False),
    sa.Column("fencing_token", INT64, nullable=False),
    sa.Column("execution_profile_snapshot_json", sa.Text, nullable=False),
    sa.Column("sandbox_id", sa.Text, nullable=True),
    sa.Column("repo_before_sha", sa.Text, nullable=True),
    sa.Column("repo_after_sha", sa.Text, nullable=True),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("error_code", sa.Text, nullable=True),
    sa.Column("no_op", BOOL_COL, nullable=False, server_default="0"),
    sa.Column("work_id", sa.Text, sa.ForeignKey("work_items.work_id"), nullable=True),
    sa.Column("session_scope", sa.Text, nullable=False, server_default="ops"),
    sa.Column("started_at_ns", INT64, nullable=False),
    sa.Column("finished_at_ns", INT64, nullable=True),
    sa.CheckConstraint(
        "status IN ('running', 'succeeded', 'failed', 'timed_out', 'paused', 'interrupted', "
        "'cancelled')",
        name="ck_shifts_status",
    ),
    sqlite_strict=True,
)
sa.Index("idx_shifts_agent_started", shifts_table.c.agent_id, shifts_table.c.started_at_ns.desc())
sa.Index(
    "idx_shifts_work",
    shifts_table.c.work_id,
    shifts_table.c.started_at_ns.desc(),
    sqlite_where=shifts_table.c.work_id.is_not(None),
    postgresql_where=shifts_table.c.work_id.is_not(None),
)

# 4. Unified Work-Centric Company Collaboration (3 tables: work_items, work_entries, work_relations)
work_items_table = sa.Table(
    "work_items",
    CORE_METADATA,
    sa.Column("work_id", sa.Text, primary_key=True),
    sa.Column("kind", sa.Text, nullable=False, server_default="work"),
    sa.Column("parent_id", sa.Text, sa.ForeignKey("work_items.work_id"), nullable=True),
    sa.Column("idempotency_key", sa.Text, nullable=True, unique=True),
    sa.Column("title", sa.Text, nullable=False),
    sa.Column("description", sa.Text, nullable=False, server_default=""),
    sa.Column("priority", sa.Integer, nullable=False, server_default="2"),
    sa.Column("status", sa.Text, nullable=False, server_default="open"),
    sa.Column("health", sa.Text, nullable=True),
    sa.Column("assignee_id", sa.Text, sa.ForeignKey("agents.agent_id"), nullable=True),
    sa.Column("reviewer_id", sa.Text, nullable=True),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("links_json", sa.Text, nullable=False, server_default="[]"),
    sa.Column("expected_outcome", sa.Text, nullable=False, server_default=""),
    sa.Column("outcome_status", sa.Text, nullable=False, server_default="none"),
    sa.Column("outcome_summary", sa.Text, nullable=False, server_default=""),
    sa.Column("outcome_review_at_ns", INT64, nullable=True),
    sa.Column("version", INT64, nullable=False, server_default="1"),
    sa.Column("due_at_ns", INT64, nullable=True),
    sa.Column("completed_at_ns", INT64, nullable=True),
    sa.Column("validation_spec_json", sa.Text, nullable=True),
    sa.Column("validation_status", sa.Text, nullable=True),
    sa.Column("budget_usd_minor", INT64, nullable=True),
    sa.Column("budget_tokens", INT64, nullable=True),
    sa.Column("budget_max_shifts", INT64, nullable=True),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sa.CheckConstraint("kind IN ('initiative', 'work')", name="ck_work_items_kind"),
    sa.CheckConstraint("parent_id IS NULL OR parent_id <> work_id", name="ck_work_items_no_self"),
    sa.CheckConstraint("priority BETWEEN 0 AND 4", name="ck_work_items_priority"),
    sa.CheckConstraint(
        "status IN ('triage', 'open', 'blocked', 'in_progress', 'needs_input', "
        "'in_review', 'done', 'cancelled')",
        name="ck_work_items_status",
    ),
    sa.CheckConstraint(
        "health IS NULL OR health IN ('on_track', 'at_risk', 'off_track')",
        name="ck_work_items_health",
    ),
    sa.CheckConstraint(
        "outcome_status IN ('none', 'pending', 'exceeded', 'met', 'missed', 'mixed')",
        name="ck_work_items_outcome_status",
    ),
    sa.CheckConstraint(
        "validation_status IS NULL OR validation_status IN ('pending', 'passed', 'failed')",
        name="ck_work_items_validation_status",
    ),
    sa.CheckConstraint(
        "budget_usd_minor IS NULL OR budget_usd_minor >= 0",
        name="ck_work_items_budget_usd",
    ),
    sa.CheckConstraint(
        "budget_tokens IS NULL OR budget_tokens >= 0",
        name="ck_work_items_budget_tokens",
    ),
    sa.CheckConstraint(
        "budget_max_shifts IS NULL OR budget_max_shifts >= 0",
        name="ck_work_items_budget_shifts",
    ),
    sqlite_strict=True,
)
sa.Index(
    "idx_work_items_active",
    work_items_table.c.status,
    work_items_table.c.priority,
    work_items_table.c.created_at_ns,
    sqlite_where=work_items_table.c.status.notin_(["done", "cancelled"]),
    postgresql_where=work_items_table.c.status.notin_(["done", "cancelled"]),
)
sa.Index("idx_work_items_assignee", work_items_table.c.assignee_id, work_items_table.c.status)
sa.Index(
    "idx_work_items_parent",
    work_items_table.c.parent_id,
    work_items_table.c.status,
    sqlite_where=work_items_table.c.parent_id.is_not(None),
    postgresql_where=work_items_table.c.parent_id.is_not(None),
)
sa.Index(
    "idx_work_items_pending_outcome",
    work_items_table.c.outcome_status,
    work_items_table.c.completed_at_ns,
    sqlite_where=work_items_table.c.outcome_status == "pending",
    postgresql_where=work_items_table.c.outcome_status == "pending",
)

work_entries_table, work_relations_table = build_work_extension_tables(
    CORE_METADATA, int64_type=INT64
)

# 5. External Connectors (2 tables)
connectors_table = sa.Table(
    "connectors",
    CORE_METADATA,
    sa.Column("connector_id", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False, unique=True),
    sa.Column("adapter_type", sa.Text, nullable=False),
    sa.Column("ledger_authority", sa.Text, nullable=False, server_default="none"),
    sa.Column("target_binding_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("config_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("auth_kind", sa.Text, nullable=False, server_default="none"),
    sa.Column("secret_ref", sa.Text, nullable=True),
    sa.Column("inbound_mode", sa.Text, nullable=False, server_default="none"),
    sa.Column("webhook_secret_ref", sa.Text, nullable=True),
    sa.Column("call_policy_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("cached_actions_json", sa.Text, nullable=False, server_default="[]"),
    sa.Column("preset_id", sa.Text, nullable=True),
    sa.Column("stream_cursor", sa.Text, nullable=True),
    sa.Column("stream_cursor_updated_at_ns", INT64, nullable=True),
    sa.Column("status", sa.Text, nullable=False, server_default="active"),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sa.CheckConstraint(
        "ledger_authority IN ('none', 'simulated', 'authoritative')",
        name="ck_connectors_ledger_authority",
    ),
    sa.CheckConstraint("auth_kind IN ('none', 'bearer', 'oauth2')", name="ck_connectors_auth"),
    sa.CheckConstraint(
        "inbound_mode IN ('none', 'webhook', 'transport', 'stream')",
        name="ck_connectors_inbound",
    ),
    sa.CheckConstraint("status IN ('active', 'disabled')", name="ck_connectors_status"),
    sqlite_strict=True,
)

connector_outbox_table = sa.Table(
    "connector_outbox",
    CORE_METADATA,
    sa.Column("outbox_id", sa.Text, primary_key=True),
    sa.Column("idempotency_key", sa.Text, nullable=False, unique=True),
    sa.Column("request_hash", sa.Text, nullable=False, server_default=""),
    sa.Column("connector_id", sa.Text, sa.ForeignKey("connectors.connector_id"), nullable=False),
    sa.Column("action_name", sa.Text, nullable=False),
    sa.Column("actor_id", sa.Text, nullable=False),
    sa.Column("shift_id", sa.Text, sa.ForeignKey("shifts.shift_id"), nullable=True),
    sa.Column("state", sa.Text, nullable=False, server_default="pending"),
    sa.Column("attempt_count", sa.Integer, nullable=False, server_default="0"),
    sa.Column("external_ref_id", sa.Text, nullable=True),
    sa.Column("request_redacted_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("receipt_redacted_json", sa.Text, nullable=True),
    sa.Column("next_reconcile_at_ns", INT64, nullable=True),
    sa.Column("error_code", sa.Text, nullable=True),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sa.CheckConstraint(
        "state IN ('pending', 'dispatching', 'outcome_unknown', 'succeeded', 'failed')",
        name="ck_connector_outbox_state",
    ),
    sqlite_strict=True,
)
sa.Index(
    "idx_connector_outbox_active",
    connector_outbox_table.c.state,
    connector_outbox_table.c.next_reconcile_at_ns,
    sqlite_where=connector_outbox_table.c.state.in_(["pending", "dispatching", "outcome_unknown"]),
    postgresql_where=connector_outbox_table.c.state.in_(
        ["pending", "dispatching", "outcome_unknown"]
    ),
)

# 6. Append-Only Security Audit (1 table)
audit_log_table = sa.Table(
    "audit_log",
    CORE_METADATA,
    sa.Column("audit_id", sa.Text, primary_key=True),
    sa.Column("occurred_at_ns", INT64, nullable=False),
    sa.Column("actor_id", sa.Text, nullable=False),
    sa.Column("shift_id", sa.Text, sa.ForeignKey("shifts.shift_id"), nullable=True),
    sa.Column("action", sa.Text, nullable=False),
    sa.Column("resource", sa.Text, nullable=False),
    sa.Column("outcome", sa.Text, nullable=False),
    sa.Column("reason_code", sa.Text, nullable=False, server_default=""),
    sa.Column("trace_id", sa.Text, nullable=False, server_default=""),
    sa.Column("metadata_redacted_json", sa.Text, nullable=False, server_default="{}"),
    sa.CheckConstraint("outcome IN ('allowed', 'denied', 'error')", name="ck_audit_outcome"),
    sqlite_strict=True,
)
sa.Index("idx_audit_occurred", audit_log_table.c.occurred_at_ns.desc())
sa.Index("idx_audit_actor", audit_log_table.c.actor_id, audit_log_table.c.occurred_at_ns.desc())
sa.Index("idx_audit_outcome", audit_log_table.c.outcome, audit_log_table.c.occurred_at_ns.desc())
sa.Index("idx_audit_trace", audit_log_table.c.trace_id)

# 7. Corporate General Ledger & Shift AI Usage (4 tables)
(
    ledger_accounts_table,
    ledger_transactions_table,
    ledger_entries_table,
    usage_records_table,
) = build_ledger_tables(CORE_METADATA, int64_type=INT64)

# 8. Durable Board Oversight State (1 table)
board_state_table = sa.Table(
    "board_state",
    CORE_METADATA,
    sa.Column("scope", sa.Text, primary_key=True),
    sa.Column("ack_at_ns", INT64, nullable=False),
    sa.Column("ack_by", sa.Text, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sqlite_strict=True,
)

# 9. Durable Artifacts & Delivery Spills (1 table)
artifacts_table = sa.Table(
    "artifacts",
    CORE_METADATA,
    sa.Column("artifact_id", sa.Text, primary_key=True),
    sa.Column(
        "work_id",
        sa.Text,
        sa.ForeignKey("work_items.work_id", ondelete="SET NULL"),
        nullable=True,
    ),
    sa.Column(
        "shift_id",
        sa.Text,
        sa.ForeignKey("shifts.shift_id", ondelete="SET NULL"),
        nullable=True,
    ),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("title", sa.Text, nullable=False, server_default=""),
    sa.Column("uri", sa.Text, nullable=False),
    sa.Column("sha256", sa.Text, nullable=False),
    sa.Column("media_type", sa.Text, nullable=False, server_default="application/octet-stream"),
    sa.Column("byte_size", INT64, nullable=False),
    sa.Column("metadata_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.CheckConstraint(
        "kind IN ('repo_commit', 'repo_file', 'external_ref', 'blob', 'report', 'delivery_spill')",
        name="ck_artifacts_kind",
    ),
    sa.CheckConstraint("byte_size >= 0", name="ck_artifacts_byte_size"),
    sqlite_strict=True,
)
sa.Index("idx_artifacts_kind_created", artifacts_table.c.kind, artifacts_table.c.created_at_ns)
sa.Index("idx_artifacts_work", artifacts_table.c.work_id)
sa.Index("idx_artifacts_shift", artifacts_table.c.shift_id)
sa.Index("idx_artifacts_sha256", artifacts_table.c.sha256)

# 10. Dual-Control Approval Requests (1 table)
approval_requests_table = sa.Table(
    "approval_requests",
    CORE_METADATA,
    sa.Column("approval_id", sa.Text, primary_key=True),
    sa.Column("requester_id", sa.Text, nullable=False),
    sa.Column("action", sa.Text, nullable=False),
    sa.Column("resource", sa.Text, nullable=False),
    sa.Column("args_redacted_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("payload_json", sa.Text, nullable=True),
    sa.Column("args_hash", sa.Text, nullable=False),
    sa.Column("preview_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column(
        "work_id",
        sa.Text,
        sa.ForeignKey("work_items.work_id", ondelete="SET NULL"),
        nullable=True,
    ),
    sa.Column("required_approver", sa.Text, nullable=False, server_default="board"),
    sa.Column("status", sa.Text, nullable=False, server_default="pending"),
    sa.Column("decided_by", sa.Text, nullable=True),
    sa.Column("decision_note", sa.Text, nullable=False, server_default=""),
    sa.Column("expires_at_ns", INT64, nullable=True),
    sa.Column("consumed_at_ns", INT64, nullable=True),
    sa.Column("executed_at_ns", INT64, nullable=True),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.CheckConstraint(
        "status IN ('pending', 'approved', 'rejected', 'expired', 'executed', 'failed')",
        name="ck_approval_requests_status",
    ),
    sqlite_strict=True,
)
sa.Index(
    "idx_approval_requests_status_created",
    approval_requests_table.c.status,
    approval_requests_table.c.created_at_ns,
)
sa.Index(
    "idx_approval_requests_requester_status",
    approval_requests_table.c.requester_id,
    approval_requests_table.c.status,
)
sa.Index("idx_approval_requests_work", approval_requests_table.c.work_id)

# 11. Operational Signals & Qualitative Intelligence (1 table -> 22 Core tables total)
operational_signals_table = sa.Table(
    "operational_signals",
    CORE_METADATA,
    sa.Column("signal_id", sa.Text, primary_key=True),
    sa.Column("category", sa.Text, nullable=False),
    sa.Column("severity", sa.Text, nullable=False),
    sa.Column("dedupe_key", sa.Text, nullable=False),
    sa.Column("resource_ref", sa.Text, nullable=False, server_default=""),
    sa.Column("status", sa.Text, nullable=False, server_default="open"),
    sa.Column("summary", sa.Text, nullable=False),
    sa.Column("details_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("detected_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sa.Column("acked_by", sa.Text, nullable=True),
    sa.Column("resolved_at_ns", INT64, nullable=True),
    sa.CheckConstraint(
        "category IN ('alert', 'readiness', 'budget', 'connector', 'friction', 'delight')",
        name="ck_operational_signals_category",
    ),
    sa.CheckConstraint(
        "severity IN ('info', 'warning', 'danger')",
        name="ck_operational_signals_severity",
    ),
    sa.CheckConstraint(
        "status IN ('open', 'acked', 'resolved')",
        name="ck_operational_signals_status",
    ),
    sqlite_strict=True,
)
sa.Index(
    "uq_operational_signals_active_dedupe",
    operational_signals_table.c.dedupe_key,
    unique=True,
    sqlite_where=sa.text("status != 'resolved'"),
    postgresql_where=sa.text("status != 'resolved'"),
)
sa.Index(
    "idx_operational_signals_status_detected",
    operational_signals_table.c.status,
    operational_signals_table.c.detected_at_ns,
)
sa.Index(
    "idx_operational_signals_cat_status",
    operational_signals_table.c.category,
    operational_signals_table.c.status,
)
sa.Index(
    "idx_operational_signals_resource",
    operational_signals_table.c.resource_ref,
)

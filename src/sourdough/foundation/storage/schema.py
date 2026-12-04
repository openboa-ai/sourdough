"""Authoritative 20-table Core Company OS schema (SQLAlchemy 2.0 Core, SQLite STRICT & PG)."""

from __future__ import annotations

import sqlalchemy as sa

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
    sa.Column("display_name", sa.Text, nullable=False),
    sa.Column("agent_dir", sa.Text, nullable=False, unique=True),
    sa.Column("mission", sa.Text, nullable=False, server_default=""),
    sa.Column("adapter", sa.Text, nullable=False),
    sa.Column("provider", sa.Text, nullable=False),
    sa.Column("execution_profile_ref", sa.Text, nullable=False),
    sa.Column("fencing_token", INT64, nullable=False, server_default="1"),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("retired_at_ns", INT64, nullable=True),
    sa.CheckConstraint("status IN ('active', 'retired')", name="ck_agents_status"),
    sqlite_strict=True,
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
    sa.CheckConstraint("effect IN ('allow', 'deny')", name="ck_policy_statements_effect"),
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

# 4. Domain-Neutral Company Collaboration (5 tables)
channels_table = sa.Table(
    "channels",
    CORE_METADATA,
    sa.Column("channel_id", sa.Text, primary_key=True),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("name", sa.Text, nullable=False, unique=True),
    sa.Column("topic", sa.Text, nullable=False, server_default=""),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("archived_at_ns", INT64, nullable=True),
    sa.CheckConstraint("kind IN ('public', 'private', 'dm')", name="ck_channels_kind"),
    sqlite_strict=True,
)

channel_members_table = sa.Table(
    "channel_members",
    CORE_METADATA,
    sa.Column("channel_id", sa.Text, sa.ForeignKey("channels.channel_id"), primary_key=True),
    sa.Column("member_id", sa.Text, primary_key=True),
    sa.Column("last_read_message_id", INT64, nullable=True),
    sa.Column("joined_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sqlite_strict=True,
)
sa.Index(
    "idx_channel_members_member",
    channel_members_table.c.member_id,
    channel_members_table.c.channel_id,
)

messages_table = sa.Table(
    "messages",
    CORE_METADATA,
    sa.Column("message_id", INT64, primary_key=True, autoincrement=True),
    sa.Column("channel_id", sa.Text, sa.ForeignKey("channels.channel_id"), nullable=False),
    sa.Column("sender_id", sa.Text, nullable=False),
    sa.Column("thread_root_id", INT64, sa.ForeignKey("messages.message_id"), nullable=True),
    sa.Column("idempotency_key", sa.Text, nullable=True, unique=True),
    sa.Column("body", sa.Text, nullable=False),
    sa.Column("mentions_json", sa.Text, nullable=False, server_default="[]"),
    sa.Column("links_json", sa.Text, nullable=False, server_default="[]"),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("edited_at_ns", INT64, nullable=True),
    sqlite_strict=True,
)
sa.Index(
    "idx_messages_channel_id",
    messages_table.c.channel_id,
    messages_table.c.message_id.desc(),
)
sa.Index(
    "idx_messages_thread_root",
    messages_table.c.thread_root_id,
    messages_table.c.message_id.asc(),
    sqlite_where=messages_table.c.thread_root_id.is_not(None),
    postgresql_where=messages_table.c.thread_root_id.is_not(None),
)

work_items_table = sa.Table(
    "work_items",
    CORE_METADATA,
    sa.Column("work_id", sa.Text, primary_key=True),
    sa.Column("parent_id", sa.Text, sa.ForeignKey("work_items.work_id"), nullable=True),
    sa.Column("idempotency_key", sa.Text, nullable=True, unique=True),
    sa.Column("title", sa.Text, nullable=False),
    sa.Column("description", sa.Text, nullable=False, server_default=""),
    sa.Column("priority", sa.Integer, nullable=False, server_default="2"),
    sa.Column("status", sa.Text, nullable=False, server_default="open"),
    sa.Column("assignee_id", sa.Text, sa.ForeignKey("agents.agent_id"), nullable=True),
    sa.Column("reviewer_id", sa.Text, nullable=True),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("links_json", sa.Text, nullable=False, server_default="[]"),
    sa.Column("thread_root_id", INT64, sa.ForeignKey("messages.message_id"), nullable=True),
    sa.Column("version", INT64, nullable=False, server_default="1"),
    sa.Column("due_at_ns", INT64, nullable=True),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sa.CheckConstraint("priority BETWEEN 0 AND 4", name="ck_work_items_priority"),
    sa.CheckConstraint(
        "status IN ('open', 'in_progress', 'in_review', 'blocked', 'done', 'cancelled')",
        name="ck_work_items_status",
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

work_dependencies_table = sa.Table(
    "work_dependencies",
    CORE_METADATA,
    sa.Column("work_id", sa.Text, sa.ForeignKey("work_items.work_id"), primary_key=True),
    sa.Column("blocked_by_work_id", sa.Text, sa.ForeignKey("work_items.work_id"), primary_key=True),
    sa.CheckConstraint("work_id <> blocked_by_work_id", name="ck_work_deps_no_self"),
    sqlite_strict=True,
)
sa.Index(
    "idx_work_deps_blocker",
    work_dependencies_table.c.blocked_by_work_id,
    work_dependencies_table.c.work_id,
)

# 5. External Connectors (2 tables)
connectors_table = sa.Table(
    "connectors",
    CORE_METADATA,
    sa.Column("connector_id", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False, unique=True),
    sa.Column("adapter_type", sa.Text, nullable=False),
    sa.Column("environment", sa.Text, nullable=False),
    sa.Column("config_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("auth_kind", sa.Text, nullable=False, server_default="none"),
    sa.Column("secret_ref", sa.Text, nullable=True),
    sa.Column("inbound_mode", sa.Text, nullable=False, server_default="none"),
    sa.Column("webhook_secret_ref", sa.Text, nullable=True),
    sa.Column("call_policy_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("status", sa.Text, nullable=False, server_default="active"),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("updated_at_ns", INT64, nullable=False),
    sa.CheckConstraint("environment IN ('sandbox', 'test', 'live')", name="ck_connectors_env"),
    sa.CheckConstraint("auth_kind IN ('none', 'bearer', 'oauth2')", name="ck_connectors_auth"),
    sa.CheckConstraint(
        "inbound_mode IN ('none', 'webhook', 'transport')", name="ck_connectors_inbound"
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
ledger_accounts_table = sa.Table(
    "ledger_accounts",
    CORE_METADATA,
    sa.Column("account_id", sa.Text, primary_key=True),
    sa.Column("code", sa.Text, nullable=False, unique=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("account_type", sa.Text, nullable=False),
    sa.Column("currency", sa.Text, nullable=False),
    sa.Column("minor_exponent", sa.Integer, nullable=False),
    sa.Column("owner_id", sa.Text, nullable=True),
    sa.Column("status", sa.Text, nullable=False, server_default="active"),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.CheckConstraint(
        "account_type IN ('asset', 'liability', 'equity', 'revenue', 'expense')",
        name="ck_ledger_account_type",
    ),
    sa.CheckConstraint("minor_exponent BETWEEN 0 AND 9", name="ck_ledger_minor_exp"),
    sa.CheckConstraint("status IN ('active', 'archived')", name="ck_ledger_account_status"),
    sqlite_strict=True,
)

ledger_transactions_table = sa.Table(
    "ledger_transactions",
    CORE_METADATA,
    sa.Column("tx_id", sa.Text, primary_key=True),
    sa.Column("idempotency_key", sa.Text, nullable=False, unique=True),
    sa.Column("status", sa.Text, nullable=False, server_default="posted"),
    sa.Column("description", sa.Text, nullable=False),
    sa.Column("actor_id", sa.Text, nullable=False),
    sa.Column("shift_id", sa.Text, sa.ForeignKey("shifts.shift_id"), nullable=True),
    sa.Column("outbox_id", sa.Text, sa.ForeignKey("connector_outbox.outbox_id"), nullable=True),
    sa.Column(
        "reversal_of_tx_id",
        sa.Text,
        sa.ForeignKey("ledger_transactions.tx_id"),
        nullable=True,
        unique=True,
    ),
    sa.Column("source_ref", sa.Text, nullable=False, server_default=""),
    sa.Column("metadata_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("created_at_ns", INT64, nullable=False),
    sa.Column("posted_at_ns", INT64, nullable=True),
    sa.Column("voided_at_ns", INT64, nullable=True),
    sa.CheckConstraint("status IN ('pending', 'posted', 'voided')", name="ck_ledger_tx_status"),
    sqlite_strict=True,
)
sa.Index(
    "idx_ledger_tx_pending",
    ledger_transactions_table.c.status,
    sqlite_where=ledger_transactions_table.c.status == "pending",
    postgresql_where=ledger_transactions_table.c.status == "pending",
)
sa.Index("idx_ledger_tx_posted", ledger_transactions_table.c.posted_at_ns.desc())

ledger_entries_table = sa.Table(
    "ledger_entries",
    CORE_METADATA,
    sa.Column("entry_id", sa.Text, primary_key=True),
    sa.Column("tx_id", sa.Text, sa.ForeignKey("ledger_transactions.tx_id"), nullable=False),
    sa.Column("account_id", sa.Text, sa.ForeignKey("ledger_accounts.account_id"), nullable=False),
    sa.Column("direction", sa.Text, nullable=False),
    sa.Column("amount_minor", INT64, nullable=False),
    sa.Column("currency", sa.Text, nullable=False),
    sa.CheckConstraint("direction IN ('debit', 'credit')", name="ck_ledger_entry_dir"),
    sa.CheckConstraint("amount_minor > 0", name="ck_ledger_entry_positive"),
    sqlite_strict=True,
)
sa.Index("idx_ledger_entries_tx", ledger_entries_table.c.tx_id)
sa.Index(
    "idx_ledger_entries_account_tx",
    ledger_entries_table.c.account_id,
    ledger_entries_table.c.tx_id,
)

usage_records_table = sa.Table(
    "usage_records",
    CORE_METADATA,
    sa.Column("usage_id", sa.Text, primary_key=True),
    sa.Column("recorded_at_ns", INT64, nullable=False),
    sa.Column("agent_id", sa.Text, sa.ForeignKey("agents.agent_id"), nullable=False),
    sa.Column("shift_id", sa.Text, sa.ForeignKey("shifts.shift_id"), nullable=False),
    sa.Column("provider", sa.Text, nullable=False),
    sa.Column("model", sa.Text, nullable=False),
    sa.Column("billing_mode", sa.Text, nullable=False),
    sa.Column("request_count", sa.Integer, nullable=False),
    sa.Column("input_tokens", INT64, nullable=False),
    sa.Column("output_tokens", INT64, nullable=False),
    sa.Column("cached_tokens", INT64, nullable=False, server_default="0"),
    sa.Column("reasoning_tokens", INT64, nullable=False, server_default="0"),
    sa.Column("peak_context_tokens", INT64, nullable=False, server_default="0"),
    sa.Column("cost_minor", INT64, nullable=True),
    sa.Column("currency", sa.Text, nullable=True),
    sa.Column("minor_exponent", sa.Integer, nullable=True),
    sa.UniqueConstraint(
        "shift_id", "provider", "model", "billing_mode", name="uq_usage_shift_model"
    ),
    sa.CheckConstraint("billing_mode IN ('api_usage', 'subscription')", name="ck_usage_billing"),
    sa.CheckConstraint("request_count > 0", name="ck_usage_req_pos"),
    sa.CheckConstraint("input_tokens >= 0", name="ck_usage_in_nonneg"),
    sa.CheckConstraint("output_tokens >= 0", name="ck_usage_out_nonneg"),
    sa.CheckConstraint("cached_tokens >= 0", name="ck_usage_cached_nonneg"),
    sa.CheckConstraint("reasoning_tokens >= 0", name="ck_usage_reason_nonneg"),
    sa.CheckConstraint("peak_context_tokens >= 0", name="ck_usage_peak_nonneg"),
    sqlite_strict=True,
)
sa.Index("idx_usage_recorded", usage_records_table.c.recorded_at_ns.desc())
sa.Index(
    "idx_usage_agent", usage_records_table.c.agent_id, usage_records_table.c.recorded_at_ns.desc()
)

"""Corporate General Ledger & Shift AI Usage SQLAlchemy Core tables (4 of 21 Core OS tables)."""

from __future__ import annotations

import sqlalchemy as sa


def build_ledger_tables(
    metadata: sa.MetaData, *, int64_type: sa.types.TypeEngine[int]
) -> tuple[sa.Table, sa.Table, sa.Table, sa.Table]:
    """Register the 4 ledger & AI usage tables onto CORE_METADATA."""
    ledger_accounts_table = sa.Table(
        "ledger_accounts",
        metadata,
        sa.Column("account_id", sa.Text, primary_key=True),
        sa.Column("code", sa.Text, nullable=False, unique=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("account_type", sa.Text, nullable=False),
        sa.Column("currency", sa.Text, nullable=False),
        sa.Column("minor_exponent", sa.Integer, nullable=False),
        sa.Column("owner_id", sa.Text, nullable=True),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column("created_at_ns", int64_type, nullable=False),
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
        metadata,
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
        sa.Column("created_at_ns", int64_type, nullable=False),
        sa.Column("posted_at_ns", int64_type, nullable=True),
        sa.Column("voided_at_ns", int64_type, nullable=True),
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
        metadata,
        sa.Column("entry_id", sa.Text, primary_key=True),
        sa.Column("tx_id", sa.Text, sa.ForeignKey("ledger_transactions.tx_id"), nullable=False),
        sa.Column(
            "account_id", sa.Text, sa.ForeignKey("ledger_accounts.account_id"), nullable=False
        ),
        sa.Column("direction", sa.Text, nullable=False),
        sa.Column("amount_minor", int64_type, nullable=False),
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
        metadata,
        sa.Column("usage_id", sa.Text, primary_key=True),
        sa.Column("recorded_at_ns", int64_type, nullable=False),
        sa.Column("agent_id", sa.Text, sa.ForeignKey("agents.agent_id"), nullable=False),
        sa.Column("shift_id", sa.Text, sa.ForeignKey("shifts.shift_id"), nullable=False),
        sa.Column("provider", sa.Text, nullable=False),
        sa.Column("model", sa.Text, nullable=False),
        sa.Column("billing_mode", sa.Text, nullable=False),
        sa.Column("request_count", sa.Integer, nullable=False),
        sa.Column("input_tokens", int64_type, nullable=False),
        sa.Column("output_tokens", int64_type, nullable=False),
        sa.Column("cached_tokens", int64_type, nullable=False, server_default="0"),
        sa.Column("reasoning_tokens", int64_type, nullable=False, server_default="0"),
        sa.Column("peak_context_tokens", int64_type, nullable=False, server_default="0"),
        sa.Column("cost_minor", int64_type, nullable=True),
        sa.Column("currency", sa.Text, nullable=True),
        sa.Column("minor_exponent", sa.Integer, nullable=True),
        sa.Column("router_reason", sa.Text, nullable=True),
        sa.UniqueConstraint(
            "shift_id", "provider", "model", "billing_mode", name="uq_usage_shift_model"
        ),
        sa.CheckConstraint(
            "billing_mode IN ('api_usage', 'subscription')", name="ck_usage_billing"
        ),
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
        "idx_usage_agent",
        usage_records_table.c.agent_id,
        usage_records_table.c.recorded_at_ns.desc(),
    )
    return (
        ledger_accounts_table,
        ledger_transactions_table,
        ledger_entries_table,
        usage_records_table,
    )

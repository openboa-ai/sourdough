"""Work-centric typed thread & relation tables (ADR-41..ADR-43)."""

from __future__ import annotations

import sqlalchemy as sa


def build_work_extension_tables(
    metadata: sa.MetaData, *, int64_type: sa.types.TypeEngine[int]
) -> tuple[sa.Table, sa.Table]:
    """Register work_entries and work_relations onto CORE_METADATA."""
    work_entries_table = sa.Table(
        "work_entries",
        metadata,
        sa.Column("entry_id", int64_type, primary_key=True, autoincrement=True),
        sa.Column("work_id", sa.Text, sa.ForeignKey("work_items.work_id"), nullable=False),
        sa.Column("author_id", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False, server_default="comment"),
        sa.Column(
            "reply_to_entry_id",
            int64_type,
            sa.ForeignKey("work_entries.entry_id"),
            nullable=True,
        ),
        sa.Column("idempotency_key", sa.Text, nullable=True, unique=True),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("body_hash", sa.Text, nullable=False, server_default=""),
        sa.Column("mentions_json", sa.Text, nullable=False, server_default="[]"),
        sa.Column("links_json", sa.Text, nullable=False, server_default="[]"),
        sa.Column("meta_json", sa.Text, nullable=False, server_default="{}"),
        sa.Column("shift_id", sa.Text, sa.ForeignKey("shifts.shift_id"), nullable=True),
        sa.Column("created_at_ns", int64_type, nullable=False),
        sa.CheckConstraint(
            "kind IN ('comment', 'elicitation', 'status_update', 'review_feedback', "
            "'verification', 'escalation', 'outcome')",
            name="ck_work_entries_kind",
        ),
        sqlite_strict=True,
    )
    sa.Index(
        "idx_work_entries_work",
        work_entries_table.c.work_id,
        work_entries_table.c.entry_id.asc(),
    )
    sa.Index(
        "idx_work_entries_briefings",
        work_entries_table.c.kind,
        work_entries_table.c.created_at_ns.desc(),
        sqlite_where=work_entries_table.c.kind.in_(["status_update", "outcome", "escalation"]),
        postgresql_where=work_entries_table.c.kind.in_(["status_update", "outcome", "escalation"]),
    )
    sa.Index(
        "idx_work_entries_reply",
        work_entries_table.c.reply_to_entry_id,
        work_entries_table.c.entry_id.asc(),
        sqlite_where=work_entries_table.c.reply_to_entry_id.is_not(None),
        postgresql_where=work_entries_table.c.reply_to_entry_id.is_not(None),
    )

    work_relations_table = sa.Table(
        "work_relations",
        metadata,
        sa.Column(
            "source_work_id",
            sa.Text,
            sa.ForeignKey("work_items.work_id"),
            primary_key=True,
        ),
        sa.Column(
            "target_work_id",
            sa.Text,
            sa.ForeignKey("work_items.work_id"),
            primary_key=True,
        ),
        sa.Column("relation_kind", sa.Text, primary_key=True),
        sa.Column("created_by", sa.Text, nullable=False, server_default="system"),
        sa.Column("created_at_ns", int64_type, nullable=False, server_default="0"),
        sa.CheckConstraint("source_work_id <> target_work_id", name="ck_work_rels_no_self"),
        sa.CheckConstraint(
            "relation_kind IN ('blocks', 'follows_up', 'relates_to', 'duplicates')",
            name="ck_work_rels_kind",
        ),
        sqlite_strict=True,
    )
    sa.Index(
        "idx_work_relations_target",
        work_relations_table.c.target_work_id,
        work_relations_table.c.relation_kind,
        work_relations_table.c.source_work_id,
    )

    return work_entries_table, work_relations_table

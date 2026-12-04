"""Work-Centric OS migration (20 -> 18 Core tables): retire channels/messages & add work_entries.

Revision ID: 0004_work_centric_os
Revises: 0003_agent_identity
Create Date: 2026-12-04
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op

from sourdough.foundation.storage.schema import INT64, work_entries_table, work_relations_table

revision = "0004_work_centric_os"
down_revision = "0003_agent_identity"
branch_labels = None
depends_on = None


def _upgrade_shifts(bind: sa.Connection, inspector: sa.Inspector) -> None:
    cols = {c["name"] for c in inspector.get_columns("shifts")}
    missing = [c for c in ("work_id", "session_scope") if c not in cols]
    if missing:
        with op.batch_alter_table("shifts") as batch_op:
            if "work_id" not in cols:
                batch_op.add_column(
                    sa.Column(
                        "work_id",
                        sa.Text,
                        sa.ForeignKey("work_items.work_id", name="fk_shifts_work_id"),
                        nullable=True,
                    )
                )
            if "session_scope" not in cols:
                batch_op.add_column(
                    sa.Column("session_scope", sa.Text, nullable=False, server_default="ops")
                )
    bind.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_shifts_work "
            "ON shifts (work_id, started_at_ns DESC) WHERE work_id IS NOT NULL"
        )
    )


def _upgrade_work_items(bind: sa.Connection, inspector: sa.Inspector) -> None:
    cols = {c["name"] for c in inspector.get_columns("work_items")}
    checks = {c["name"] for c in inspector.get_check_constraints("work_items")}
    needed_cols: dict[str, sa.Column[Any]] = {
        "kind": sa.Column("kind", sa.Text, nullable=False, server_default="work"),
        "health": sa.Column("health", sa.Text, nullable=True),
        "expected_outcome": sa.Column(
            "expected_outcome", sa.Text, nullable=False, server_default=""
        ),
        "outcome_status": sa.Column(
            "outcome_status", sa.Text, nullable=False, server_default="none"
        ),
        "outcome_summary": sa.Column("outcome_summary", sa.Text, nullable=False, server_default=""),
        "outcome_review_at_ns": sa.Column("outcome_review_at_ns", INT64, nullable=True),
        "completed_at_ns": sa.Column("completed_at_ns", INT64, nullable=True),
    }
    missing = [name for name in needed_cols if name not in cols]
    drop_thread = "thread_root_id" in cols
    if missing or drop_thread or "ck_work_items_kind" not in checks:
        with op.batch_alter_table("work_items") as batch_op:
            for name in missing:
                batch_op.add_column(needed_cols[name])
            if drop_thread:
                batch_op.drop_column("thread_root_id")
            if "ck_work_items_status" in checks:
                batch_op.drop_constraint("ck_work_items_status", type_="check")
            batch_op.create_check_constraint(
                "ck_work_items_status",
                "status IN ('triage', 'open', 'blocked', 'in_progress', 'needs_input', "
                "'in_review', 'done', 'cancelled')",
            )
            if "ck_work_items_kind" not in checks:
                batch_op.create_check_constraint(
                    "ck_work_items_kind", "kind IN ('initiative', 'work')"
                )
            if "ck_work_items_health" not in checks:
                batch_op.create_check_constraint(
                    "ck_work_items_health",
                    "health IS NULL OR health IN ('on_track', 'at_risk', 'off_track')",
                )
            if "ck_work_items_outcome_status" not in checks:
                batch_op.create_check_constraint(
                    "ck_work_items_outcome_status",
                    "outcome_status IN ('none', 'pending', 'exceeded', 'met', 'missed', 'mixed')",
                )
    bind.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_work_items_parent "
            "ON work_items (parent_id, status) WHERE parent_id IS NOT NULL"
        )
    )
    bind.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_work_items_pending_outcome "
            "ON work_items (outcome_status, completed_at_ns) WHERE outcome_status = 'pending'"
        )
    )


def _migrate_dependencies(bind: sa.Connection, tables: set[str]) -> None:
    if "work_dependencies" not in tables or "work_relations" not in tables:
        return
    rows = bind.execute(
        sa.text("SELECT work_id, blocked_by_work_id FROM work_dependencies")
    ).fetchall()
    for work_id, blocker_id in rows:
        exists = bind.execute(
            sa.text(
                "SELECT 1 FROM work_relations WHERE source_work_id = :src "
                "AND target_work_id = :dst AND relation_kind = 'blocks'"
            ),
            {"src": blocker_id, "dst": work_id},
        ).first()
        if exists is None:
            bind.execute(
                sa.text(
                    "INSERT INTO work_relations "
                    "(source_work_id, target_work_id, relation_kind, created_by, created_at_ns) "
                    "VALUES (:src, :dst, 'blocks', 'system', 0)"
                ),
                {"src": blocker_id, "dst": work_id},
            )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    _upgrade_shifts(bind, inspector)
    _upgrade_work_items(bind, inspector)
    if "work_entries" not in tables:
        work_entries_table.create(bind=bind, checkfirst=True)
    if "work_relations" not in tables:
        work_relations_table.create(bind=bind, checkfirst=True)
    _migrate_dependencies(bind, set(sa.inspect(bind).get_table_names()))
    for legacy in ("work_dependencies", "messages", "channel_members", "channels"):
        if legacy in tables:
            op.drop_table(legacy)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "work_relations" in tables:
        op.drop_table("work_relations")
    if "work_entries" in tables:
        op.drop_table("work_entries")
    bind.execute(sa.text("DROP INDEX IF EXISTS idx_work_items_pending_outcome"))
    bind.execute(sa.text("DROP INDEX IF EXISTS idx_work_items_parent"))
    bind.execute(sa.text("DROP INDEX IF EXISTS idx_shifts_work"))

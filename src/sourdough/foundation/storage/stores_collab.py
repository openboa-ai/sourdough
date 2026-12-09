"""Bounded-context SQLAlchemy Core CollabStore (work_items, work_entries, work_relations)."""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from sourdough.foundation.contracts.state_models import (
    WorkEntryKind,
    WorkEntryRecord,
    WorkExecutionStats,
    WorkItemRecord,
    WorkKind,
    WorkOutcomeStatus,
    WorkQueryFilter,
    WorkRelationKind,
    WorkRelationRecord,
    WorkStatus,
    WorkSubtreeUsage,
)
from sourdough.foundation.contracts.types import normalize_usd_micro
from sourdough.foundation.errors import NotFoundError, VersionConflictError
from sourdough.foundation.storage.dialect import MAX_STORAGE_ROWS
from sourdough.foundation.storage.schema import shifts_table, usage_records_table, work_items_table
from sourdough.foundation.storage.stores_work import (
    add_work_relation,
    insert_work_entry,
    query_entries_by_kinds,
    query_entry_replies,
    query_feedback_for_agent,
    query_open_elicitations,
    query_outcomes_for_agent,
    query_recent_work_entries,
    query_work_entries,
    query_work_entry,
    query_work_items,
    query_work_relations,
    remove_work_relation,
    update_entry_meta,
)
from sourdough.foundation.storage.stores_work import row_to_work as _row_to_work
from sourdough.foundation.work_branches import branch_matches_work_item, normalize_work_branch


class SqlCollabStore:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def create_work_item(self, item: WorkItemRecord) -> WorkItemRecord:
        if item.idempotency_key is not None:
            existing = (
                self._conn.execute(
                    sa.select(work_items_table).where(
                        work_items_table.c.idempotency_key == item.idempotency_key
                    )
                )
                .mappings()
                .first()
            )
            if existing is not None:
                return _row_to_work(existing)
        self._conn.execute(
            sa.insert(work_items_table).values(
                work_id=item.work_id,
                kind=item.kind,
                parent_id=item.parent_id,
                idempotency_key=item.idempotency_key,
                title=item.title,
                description=item.description,
                priority=item.priority,
                status=item.status,
                health=item.health,
                assignee_id=item.assignee_id,
                reviewer_id=item.reviewer_id,
                created_by=item.created_by,
                links_json=item.links_json,
                expected_outcome=item.expected_outcome,
                outcome_status=item.outcome_status,
                outcome_summary=item.outcome_summary,
                outcome_review_at_ns=item.outcome_review_at_ns,
                version=item.version,
                due_at_ns=item.due_at_ns,
                completed_at_ns=item.completed_at_ns,
                validation_spec_json=getattr(item, "validation_spec_json", None),
                validation_status=getattr(item, "validation_status", None),
                budget_usd_minor=getattr(item, "budget_usd_minor", None),
                budget_tokens=getattr(item, "budget_tokens", None),
                budget_max_shifts=getattr(item, "budget_max_shifts", None),
                created_at_ns=item.created_at_ns,
                updated_at_ns=item.updated_at_ns,
            )
        )
        return item

    def get_work_item(self, work_id: str) -> WorkItemRecord | None:
        row = (
            self._conn.execute(
                sa.select(work_items_table).where(work_items_table.c.work_id == work_id)
            )
            .mappings()
            .first()
        )
        return _row_to_work(row) if row is not None else None

    def list_work_items(
        self,
        *,
        status: WorkStatus | None = None,
        assignee_id: str | None = None,
        kind: WorkKind | None = None,
        outcome_status: WorkOutcomeStatus | None = None,
        parent_id: str | None = None,
        limit: int = 20,
    ) -> Sequence[WorkItemRecord]:
        return query_work_items(
            self._conn,
            WorkQueryFilter(
                status=status,
                assignee_id=assignee_id,
                kind=kind,
                outcome_status=outcome_status,
                parent_id=parent_id,
                limit=limit,
            ),
        )

    def list_children(self, parent_id: str) -> Sequence[WorkItemRecord]:
        stmt = (
            sa.select(work_items_table)
            .where(work_items_table.c.parent_id == parent_id)
            .order_by(work_items_table.c.created_at_ns.asc())
            .limit(MAX_STORAGE_ROWS)
        )
        return [_row_to_work(r) for r in self._conn.execute(stmt).mappings()]

    def find_work_items_by_branch(self, branch: str) -> Sequence[WorkItemRecord]:
        norm_work = normalize_work_branch(branch)
        clean = norm_work or branch.strip().removeprefix("branch:").strip()
        if not clean:
            return ()
        parts = clean.split("/", 2)
        short_alias = f"work/{parts[2]}" if len(parts) == 3 and parts[0] == "work" else None
        link_filter = (
            sa.or_(
                work_items_table.c.links_json.contains(clean),
                work_items_table.c.links_json.contains(short_alias),
            )
            if short_alias is not None
            else work_items_table.c.links_json.contains(clean)
        )
        stmt = (
            sa.select(work_items_table)
            .where(work_items_table.c.status != "cancelled", link_filter)
            .order_by(work_items_table.c.created_at_ns.asc())
            .limit(MAX_STORAGE_ROWS)
        )
        matched: list[WorkItemRecord] = []
        for row in self._conn.execute(stmt).mappings():
            rec = _row_to_work(row)
            if norm_work is not None:
                if branch_matches_work_item(
                    norm_work, links_json=rec.links_json, assignee_id=rec.assignee_id
                ):
                    matched.append(rec)
            else:
                try:
                    raw_links = json.loads(rec.links_json or "[]")
                except json.JSONDecodeError:
                    raw_links = []
                if isinstance(raw_links, list) and any(
                    isinstance(e, str) and e.strip().removeprefix("branch:").strip() == clean
                    for e in raw_links
                ):
                    matched.append(rec)
        return matched

    def update_work_item_cas(
        self, item: WorkItemRecord, *, expected_version: int
    ) -> WorkItemRecord:
        new_version = expected_version + 1
        res = self._conn.execute(
            sa.update(work_items_table)
            .where(
                work_items_table.c.work_id == item.work_id,
                work_items_table.c.version == expected_version,
            )
            .values(
                kind=item.kind,
                parent_id=item.parent_id,
                title=item.title,
                description=item.description,
                priority=item.priority,
                status=item.status,
                health=item.health,
                assignee_id=item.assignee_id,
                reviewer_id=item.reviewer_id,
                links_json=item.links_json,
                expected_outcome=item.expected_outcome,
                outcome_status=item.outcome_status,
                outcome_summary=item.outcome_summary,
                outcome_review_at_ns=item.outcome_review_at_ns,
                due_at_ns=item.due_at_ns,
                completed_at_ns=item.completed_at_ns,
                validation_spec_json=getattr(item, "validation_spec_json", None),
                validation_status=getattr(item, "validation_status", None),
                budget_usd_minor=getattr(item, "budget_usd_minor", None),
                budget_tokens=getattr(item, "budget_tokens", None),
                budget_max_shifts=getattr(item, "budget_max_shifts", None),
                version=new_version,
                updated_at_ns=item.updated_at_ns,
            )
        )
        if res.rowcount == 0:
            current = self.get_work_item(item.work_id)
            if current is None:
                raise NotFoundError(f"Work item '{item.work_id}' not found.")
            raise VersionConflictError(
                f"Work item '{item.work_id}' version conflict "
                f"(expected {expected_version}, current {current.version}).",
                hint=f"Call work.get for '{item.work_id}' to fetch the latest version.",
            )
        updated = self.get_work_item(item.work_id)
        if updated is None:
            raise NotFoundError(f"Work item '{item.work_id}' not found.")
        return updated

    def list_blockers(self, work_id: str) -> Sequence[str]:
        _, incoming = query_work_relations(self._conn, work_id, relation_kind="blocks")
        return [r.source_work_id for r in incoming]

    def list_dependents(self, blocked_by_work_id: str) -> Sequence[str]:
        outgoing, _ = query_work_relations(self._conn, blocked_by_work_id, relation_kind="blocks")
        return [r.target_work_id for r in outgoing]

    def add_relation(self, edge: WorkRelationRecord) -> None:
        add_work_relation(self._conn, edge)

    def remove_relation(
        self, source_work_id: str, target_work_id: str, relation_kind: WorkRelationKind
    ) -> bool:
        return remove_work_relation(self._conn, source_work_id, target_work_id, relation_kind)

    def list_relations(
        self, work_id: str, *, relation_kind: WorkRelationKind | None = None
    ) -> tuple[Sequence[WorkRelationRecord], Sequence[WorkRelationRecord]]:
        return query_work_relations(self._conn, work_id, relation_kind=relation_kind)

    def add_work_entry(self, entry: WorkEntryRecord) -> tuple[WorkEntryRecord, bool]:
        return insert_work_entry(self._conn, entry)

    def get_work_entry(self, entry_id: int) -> WorkEntryRecord | None:
        return query_work_entry(self._conn, entry_id)

    def list_work_entries(
        self,
        work_id: str,
        *,
        kind: WorkEntryKind | None = None,
        limit: int = 50,
        after_entry_id: int | None = None,
    ) -> Sequence[WorkEntryRecord]:
        return query_work_entries(
            self._conn, work_id, kind=kind, limit=limit, after_entry_id=after_entry_id
        )

    def list_recent_work_entries(
        self, work_id: str, *, limit: int = 8
    ) -> Sequence[WorkEntryRecord]:
        return query_recent_work_entries(self._conn, work_id, limit=limit)

    def update_work_entry_meta(self, entry_id: int, *, meta_json: str) -> None:
        update_entry_meta(self._conn, entry_id, meta_json=meta_json)

    def list_entries_by_kinds(
        self,
        kinds: Sequence[WorkEntryKind],
        *,
        since_ns: int | None = None,
        after_entry_id: int | None = None,
        limit: int = 200,
    ) -> Sequence[WorkEntryRecord]:
        return query_entries_by_kinds(
            self._conn, kinds, since_ns=since_ns, after_entry_id=after_entry_id, limit=limit
        )

    def list_entry_replies(self, root_entry_ids: Sequence[int]) -> Sequence[WorkEntryRecord]:
        return query_entry_replies(self._conn, root_entry_ids)

    def list_open_elicitations(
        self, *, work_id: str | None = None, target_id: str | None = None
    ) -> Sequence[WorkEntryRecord]:
        return query_open_elicitations(self._conn, work_id=work_id, target_id=target_id)

    def list_outcomes_for_agent(
        self, agent_id: str, *, after_entry_id: int = 0, limit: int = 50
    ) -> Sequence[tuple[WorkEntryRecord, WorkItemRecord]]:
        return query_outcomes_for_agent(
            self._conn, agent_id, after_entry_id=after_entry_id, limit=limit
        )

    def list_feedback_for_agent(
        self, agent_id: str, *, after_entry_id: int = 0, limit: int = 50
    ) -> Sequence[tuple[WorkEntryRecord, WorkItemRecord]]:
        return query_feedback_for_agent(
            self._conn, agent_id, after_entry_id=after_entry_id, limit=limit
        )

    def get_work_execution_stats(self, work_id: str) -> WorkExecutionStats:
        shift_count = int(
            self._conn.execute(
                sa.select(sa.func.count(shifts_table.c.shift_id)).where(
                    shifts_table.c.work_id == work_id
                )
            ).scalar_one()
        )
        if shift_count == 0:
            return WorkExecutionStats()
        latest = (
            self._conn.execute(
                sa.select(
                    shifts_table.c.shift_id,
                    shifts_table.c.started_at_ns,
                    shifts_table.c.finished_at_ns,
                )
                .where(shifts_table.c.work_id == work_id)
                .order_by(shifts_table.c.started_at_ns.desc())
                .limit(1)
            )
            .mappings()
            .one()
        )
        agg = self._conn.execute(
            sa.select(
                sa.func.coalesce(sa.func.sum(usage_records_table.c.input_tokens), 0),
                sa.func.coalesce(sa.func.sum(usage_records_table.c.cached_tokens), 0),
                sa.func.coalesce(sa.func.sum(usage_records_table.c.output_tokens), 0),
                sa.func.coalesce(sa.func.sum(usage_records_table.c.cost_minor), 0),
            )
            .select_from(
                usage_records_table.join(
                    shifts_table, usage_records_table.c.shift_id == shifts_table.c.shift_id
                )
            )
            .where(shifts_table.c.work_id == work_id)
        ).one()
        return WorkExecutionStats(
            shift_count=shift_count,
            total_input_tokens=int(agg[0]),
            total_cached_tokens=int(agg[1]),
            total_output_tokens=int(agg[2]),
            total_api_cost_minor=int(agg[3]),
            last_shift_id=str(latest["shift_id"]),
            last_shift_at_ns=int(latest["finished_at_ns"] or latest["started_at_ns"]),
        )

    def _subtree_work_ids_subq(self, clean_ids: list[str]) -> sa.Select[tuple[str]]:
        w = work_items_table
        base = sa.select(
            w.c.work_id.label("work_id"),
            sa.literal(0).label("depth"),
        ).where(w.c.work_id.in_(clean_ids))
        cte = base.cte(name="work_subtree", recursive=True)
        step = sa.select(
            w.c.work_id.label("work_id"),
            (cte.c.depth + 1).label("depth"),
        ).where(w.c.parent_id == cte.c.work_id, cte.c.depth < 64)
        cte = cte.union(step)
        return sa.select(cte.c.work_id)

    def _match_subtree_shift_ids(
        self, clean_ids: list[str], candidate_shift_ids: Sequence[str] | None
    ) -> tuple[str, ...]:
        work_subq = self._subtree_work_ids_subq(clean_ids)
        if candidate_shift_ids is not None:
            cands = list(dict.fromkeys(s for s in candidate_shift_ids if s))
            if not cands:
                return ()
            matched: list[str] = []
            for start in range(0, len(cands), MAX_STORAGE_ROWS):
                chunk = cands[start : start + MAX_STORAGE_ROWS]
                stmt = (
                    sa.select(shifts_table.c.shift_id)
                    .distinct()
                    .where(
                        shifts_table.c.work_id.in_(work_subq),
                        shifts_table.c.shift_id.in_(chunk),
                    )
                    .limit(MAX_STORAGE_ROWS)
                )
                matched.extend(str(r) for r in self._conn.execute(stmt).scalars())
            return tuple(matched)
        all_ids: list[str] = []
        cursor: str | None = None
        while True:
            page_stmt = (
                sa.select(shifts_table.c.shift_id)
                .distinct()
                .where(shifts_table.c.work_id.in_(work_subq))
                .order_by(shifts_table.c.shift_id.asc())
                .limit(MAX_STORAGE_ROWS)
            )
            if cursor is not None:
                page_stmt = page_stmt.where(shifts_table.c.shift_id > cursor)
            page = [str(r) for r in self._conn.execute(page_stmt).scalars()]
            if not page:
                break
            all_ids.extend(page)
            if len(page) < MAX_STORAGE_ROWS:
                break
            cursor = page[-1]
        return tuple(all_ids)

    def get_work_subtree_usage(
        self,
        work_ids: Sequence[str],
        *,
        candidate_shift_ids: Sequence[str] | None = None,
    ) -> WorkSubtreeUsage:
        clean_ids = list(dict.fromkeys(w for w in work_ids if w))
        if not clean_ids:
            return WorkSubtreeUsage()
        work_subq = self._subtree_work_ids_subq(clean_ids)
        shifts_used = int(
            self._conn.execute(
                sa.select(sa.func.count(sa.distinct(shifts_table.c.shift_id))).where(
                    shifts_table.c.work_id.in_(work_subq)
                )
            ).scalar_one()
            or 0
        )
        if shifts_used == 0:
            return WorkSubtreeUsage()
        shift_subq = (
            sa.select(shifts_table.c.shift_id)
            .distinct()
            .where(shifts_table.c.work_id.in_(work_subq))
        )
        u = usage_records_table
        api_cost_expr = sa.func.coalesce(
            sa.func.sum(
                sa.case(
                    (u.c.billing_mode == "api_usage", sa.func.coalesce(u.c.cost_minor, 0)),
                    else_=0,
                )
            ),
            0,
        )
        tok_expr = sa.func.coalesce(sa.func.sum(u.c.input_tokens + u.c.output_tokens), 0)
        usage_stmt = (
            sa.select(
                u.c.currency,
                u.c.minor_exponent,
                api_cost_expr.label("api_cost_minor"),
                tok_expr.label("total_tokens"),
            )
            .where(u.c.shift_id.in_(shift_subq))
            .group_by(u.c.currency, u.c.minor_exponent)
            .limit(MAX_STORAGE_ROWS)
        )
        usd_used = 0
        tokens_used = 0
        for row in self._conn.execute(usage_stmt).mappings():
            raw_cost = int(row["api_cost_minor"] or 0)
            if raw_cost > 0:
                usd_used += normalize_usd_micro(
                    raw_cost,
                    str(row["currency"]) if row["currency"] is not None else None,
                    int(row["minor_exponent"]) if row["minor_exponent"] is not None else None,
                )
            tokens_used += int(row["total_tokens"] or 0)
        matched_ids = self._match_subtree_shift_ids(clean_ids, candidate_shift_ids)
        return WorkSubtreeUsage(
            shifts_used=shifts_used,
            usd_used_minor=usd_used,
            tokens_used=tokens_used,
            shift_ids=matched_ids,
        )

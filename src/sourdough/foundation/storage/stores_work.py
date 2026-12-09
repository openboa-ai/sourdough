"""SQLAlchemy Core helpers for work_items, work_entries, work_relations & shift stats."""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from sourdough.foundation.contracts.state_models import (
    WorkEntryKind,
    WorkEntryRecord,
    WorkItemRecord,
    WorkQueryFilter,
    WorkRelationKind,
    WorkRelationRecord,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.storage.dialect import MAX_STORAGE_ROWS, insert_or_ignore
from sourdough.foundation.storage.schema import (
    work_entries_table,
    work_items_table,
    work_relations_table,
)

_ACYCLIC_RELATION_KINDS = frozenset({"blocks", "follows_up"})


def row_to_work(row: RowMapping) -> WorkItemRecord:
    return WorkItemRecord(
        work_id=row["work_id"],
        kind=row["kind"],
        parent_id=row["parent_id"],
        idempotency_key=row["idempotency_key"],
        title=row["title"],
        description=row["description"],
        priority=int(row["priority"]),
        status=row["status"],
        health=row["health"],
        assignee_id=row["assignee_id"],
        reviewer_id=row["reviewer_id"],
        created_by=row["created_by"],
        links_json=row["links_json"],
        expected_outcome=row["expected_outcome"],
        outcome_status=row["outcome_status"],
        outcome_summary=row["outcome_summary"],
        outcome_review_at_ns=(
            int(row["outcome_review_at_ns"]) if row["outcome_review_at_ns"] is not None else None
        ),
        version=int(row["version"]),
        due_at_ns=int(row["due_at_ns"]) if row["due_at_ns"] is not None else None,
        completed_at_ns=int(row["completed_at_ns"]) if row["completed_at_ns"] is not None else None,
        validation_spec_json=row.get("validation_spec_json"),
        validation_status=row.get("validation_status"),
        budget_usd_minor=(
            int(row["budget_usd_minor"]) if row.get("budget_usd_minor") is not None else None
        ),
        budget_tokens=int(row["budget_tokens"]) if row.get("budget_tokens") is not None else None,
        budget_max_shifts=(
            int(row["budget_max_shifts"]) if row.get("budget_max_shifts") is not None else None
        ),
        created_at_ns=int(row["created_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
    )


def row_to_work_entry(row: RowMapping) -> WorkEntryRecord:
    return WorkEntryRecord(
        entry_id=int(row["entry_id"]),
        work_id=row["work_id"],
        author_id=row["author_id"],
        kind=row["kind"],
        reply_to_entry_id=(
            int(row["reply_to_entry_id"]) if row["reply_to_entry_id"] is not None else None
        ),
        idempotency_key=row["idempotency_key"],
        body=row["body"],
        body_hash=row["body_hash"],
        mentions_json=row["mentions_json"],
        links_json=row["links_json"],
        meta_json=row["meta_json"],
        shift_id=row["shift_id"],
        created_at_ns=int(row["created_at_ns"]),
    )


def row_to_work_relation(row: RowMapping) -> WorkRelationRecord:
    return WorkRelationRecord(
        source_work_id=row["source_work_id"],
        target_work_id=row["target_work_id"],
        relation_kind=row["relation_kind"],
        created_by=row["created_by"],
        created_at_ns=int(row["created_at_ns"]),
    )


def query_work_items(conn: Connection, filt: WorkQueryFilter) -> Sequence[WorkItemRecord]:
    stmt = sa.select(work_items_table).order_by(
        work_items_table.c.priority.asc(), work_items_table.c.created_at_ns.asc()
    )
    if filt.status is not None:
        stmt = stmt.where(work_items_table.c.status == filt.status)
    if filt.assignee_id is not None:
        stmt = stmt.where(work_items_table.c.assignee_id == filt.assignee_id)
    if filt.kind is not None:
        stmt = stmt.where(work_items_table.c.kind == filt.kind)
    if filt.outcome_status is not None:
        stmt = stmt.where(work_items_table.c.outcome_status == filt.outcome_status)
    if filt.parent_id is not None:
        stmt = stmt.where(work_items_table.c.parent_id == filt.parent_id)
    stmt = stmt.limit(max(1, min(filt.limit, 5000)))
    return [row_to_work(r) for r in conn.execute(stmt).mappings()]


_MAX_DAG_NODES = 1000
_MAX_DAG_DEPTH = 64


def _outgoing_targets(
    conn: Connection, source_id: str, relation_kind: WorkRelationKind
) -> list[str]:
    rows = conn.execute(
        sa.select(work_relations_table.c.target_work_id)
        .where(
            work_relations_table.c.source_work_id == source_id,
            work_relations_table.c.relation_kind == relation_kind,
        )
        .limit(MAX_STORAGE_ROWS)
    ).scalars()
    return [str(r) for r in rows]


def add_work_relation(conn: Connection, edge: WorkRelationRecord) -> None:
    if edge.source_work_id == edge.target_work_id:
        raise PreconditionFailedError("A work item cannot relate to itself.")
    existing = conn.execute(
        sa.select(work_relations_table.c.source_work_id).where(
            work_relations_table.c.source_work_id == edge.source_work_id,
            work_relations_table.c.target_work_id == edge.target_work_id,
            work_relations_table.c.relation_kind == edge.relation_kind,
        )
    ).first()
    if existing is not None:
        return
    if edge.relation_kind in _ACYCLIC_RELATION_KINDS:
        frontier: list[tuple[str, int]] = [(edge.target_work_id, 1)]
        visited: set[str] = set()
        while frontier:
            node, depth = frontier.pop()
            if node == edge.source_work_id:
                raise PreconditionFailedError(
                    f"Relation cycle ({edge.relation_kind}) detected involving "
                    f"'{edge.source_work_id}' and '{edge.target_work_id}'."
                )
            if node in visited:
                continue
            if depth > _MAX_DAG_DEPTH or len(visited) >= _MAX_DAG_NODES:
                raise PreconditionFailedError(
                    f"Relation DAG bound exceeded ({edge.relation_kind}: "
                    f"depth<={_MAX_DAG_DEPTH}, nodes<={_MAX_DAG_NODES})."
                )
            visited.add(node)
            frontier.extend(
                (nxt, depth + 1) for nxt in _outgoing_targets(conn, node, edge.relation_kind)
            )
    insert_or_ignore(
        conn,
        work_relations_table,
        {
            "source_work_id": edge.source_work_id,
            "target_work_id": edge.target_work_id,
            "relation_kind": edge.relation_kind,
            "created_by": edge.created_by,
            "created_at_ns": edge.created_at_ns,
        },
    )


def remove_work_relation(
    conn: Connection,
    source_work_id: str,
    target_work_id: str,
    relation_kind: WorkRelationKind,
) -> bool:
    res = conn.execute(
        sa.delete(work_relations_table).where(
            work_relations_table.c.source_work_id == source_work_id,
            work_relations_table.c.target_work_id == target_work_id,
            work_relations_table.c.relation_kind == relation_kind,
        )
    )
    return res.rowcount > 0


def query_work_relations(
    conn: Connection,
    work_id: str,
    *,
    relation_kind: WorkRelationKind | None = None,
) -> tuple[Sequence[WorkRelationRecord], Sequence[WorkRelationRecord]]:
    out_stmt = (
        sa.select(work_relations_table)
        .where(work_relations_table.c.source_work_id == work_id)
        .limit(MAX_STORAGE_ROWS)
    )
    in_stmt = (
        sa.select(work_relations_table)
        .where(work_relations_table.c.target_work_id == work_id)
        .limit(MAX_STORAGE_ROWS)
    )
    if relation_kind is not None:
        out_stmt = out_stmt.where(work_relations_table.c.relation_kind == relation_kind)
        in_stmt = in_stmt.where(work_relations_table.c.relation_kind == relation_kind)
    outgoing = [row_to_work_relation(r) for r in conn.execute(out_stmt).mappings()]
    incoming = [row_to_work_relation(r) for r in conn.execute(in_stmt).mappings()]
    return outgoing, incoming


def insert_work_entry(conn: Connection, entry: WorkEntryRecord) -> tuple[WorkEntryRecord, bool]:
    if entry.idempotency_key is not None:
        existing = (
            conn.execute(
                sa.select(work_entries_table).where(
                    work_entries_table.c.idempotency_key == entry.idempotency_key
                )
            )
            .mappings()
            .first()
        )
        if existing is not None:
            return row_to_work_entry(existing), True

    if entry.reply_to_entry_id is not None:
        parent = (
            conn.execute(
                sa.select(work_entries_table).where(
                    work_entries_table.c.entry_id == entry.reply_to_entry_id
                )
            )
            .mappings()
            .first()
        )
        if parent is None:
            raise NotFoundError(f"Parent work entry '{entry.reply_to_entry_id}' not found.")
        if str(parent["work_id"]) != entry.work_id:
            raise ValidationFailedError("Reply entry MUST belong to the same work_id.")
        if parent["reply_to_entry_id"] is not None:
            raise ValidationFailedError("Only single-level replies are permitted on work entries.")

    res = conn.execute(
        sa.insert(work_entries_table).values(
            work_id=entry.work_id,
            author_id=entry.author_id,
            kind=entry.kind,
            reply_to_entry_id=entry.reply_to_entry_id,
            idempotency_key=entry.idempotency_key,
            body=entry.body,
            body_hash=entry.body_hash,
            mentions_json=entry.mentions_json,
            links_json=entry.links_json,
            meta_json=entry.meta_json,
            shift_id=entry.shift_id,
            created_at_ns=entry.created_at_ns,
        )
    )
    pk = res.inserted_primary_key
    if pk is None:
        raise RuntimeError("Failed to retrieve inserted work_entries primary key.")
    entry_id = int(pk[0])
    saved = (
        conn.execute(sa.select(work_entries_table).where(work_entries_table.c.entry_id == entry_id))
        .mappings()
        .one()
    )
    return row_to_work_entry(saved), False


def query_work_entry(conn: Connection, entry_id: int) -> WorkEntryRecord | None:
    row = (
        conn.execute(sa.select(work_entries_table).where(work_entries_table.c.entry_id == entry_id))
        .mappings()
        .first()
    )
    return row_to_work_entry(row) if row is not None else None


def query_work_entries(
    conn: Connection,
    work_id: str,
    *,
    kind: WorkEntryKind | None = None,
    limit: int = 50,
    after_entry_id: int | None = None,
) -> Sequence[WorkEntryRecord]:
    stmt = (
        sa.select(work_entries_table)
        .where(work_entries_table.c.work_id == work_id)
        .order_by(work_entries_table.c.entry_id.asc())
    )
    if kind is not None:
        stmt = stmt.where(work_entries_table.c.kind == kind)
    if after_entry_id is not None:
        stmt = stmt.where(work_entries_table.c.entry_id > after_entry_id)
    stmt = stmt.limit(max(1, min(limit, 500)))
    return [row_to_work_entry(r) for r in conn.execute(stmt).mappings()]


def query_recent_work_entries(
    conn: Connection,
    work_id: str,
    *,
    limit: int = 8,
) -> Sequence[WorkEntryRecord]:
    """Return latest `limit` entries (ORDER BY entry_id DESC), reversed chronologically."""
    stmt = (
        sa.select(work_entries_table)
        .where(work_entries_table.c.work_id == work_id)
        .order_by(work_entries_table.c.entry_id.desc())
        .limit(max(1, min(limit, 200)))
    )
    rows = [row_to_work_entry(r) for r in conn.execute(stmt).mappings()]
    rows.reverse()
    return rows


def update_entry_meta(conn: Connection, entry_id: int, *, meta_json: str) -> None:
    conn.execute(
        sa.update(work_entries_table)
        .where(work_entries_table.c.entry_id == entry_id)
        .values(meta_json=meta_json)
    )


def query_entries_by_kinds(
    conn: Connection,
    kinds: Sequence[WorkEntryKind],
    *,
    since_ns: int | None = None,
    after_entry_id: int | None = None,
    limit: int = 200,
) -> Sequence[WorkEntryRecord]:
    if not kinds:
        return ()
    stmt = (
        sa.select(work_entries_table)
        .where(work_entries_table.c.kind.in_(list(kinds)))
        .order_by(work_entries_table.c.created_at_ns.desc(), work_entries_table.c.entry_id.desc())
    )
    if since_ns is not None:
        stmt = stmt.where(work_entries_table.c.created_at_ns > since_ns)
    if after_entry_id is not None:
        stmt = stmt.where(work_entries_table.c.entry_id > after_entry_id)
    stmt = stmt.limit(max(1, min(limit, MAX_STORAGE_ROWS)))
    return [row_to_work_entry(r) for r in conn.execute(stmt).mappings()]


def query_entry_replies(
    conn: Connection, root_entry_ids: Sequence[int]
) -> Sequence[WorkEntryRecord]:
    if not root_entry_ids:
        return ()
    stmt = (
        sa.select(work_entries_table)
        .where(work_entries_table.c.reply_to_entry_id.in_(list(root_entry_ids)))
        .order_by(work_entries_table.c.entry_id.asc())
        .limit(MAX_STORAGE_ROWS)
    )
    return [row_to_work_entry(r) for r in conn.execute(stmt).mappings()]


def _matches_open_elicitation(rec: WorkEntryRecord, target_id: str | None) -> bool:
    try:
        meta = json.loads(rec.meta_json or "{}")
    except json.JSONDecodeError:
        meta = {}
    if not isinstance(meta, dict) or meta.get("resolved") is True:
        return False
    if target_id is None:
        return True
    raw_target = str(meta.get("target_id") or "")
    return raw_target.removeprefix("agent:") == target_id.removeprefix("agent:")


def query_open_elicitations(
    conn: Connection, *, work_id: str | None = None, target_id: str | None = None
) -> Sequence[WorkEntryRecord]:
    replies = work_entries_table.alias("elicitation_replies")
    has_reply = sa.exists(
        sa.select(sa.literal(1)).where(replies.c.reply_to_entry_id == work_entries_table.c.entry_id)
    )
    batch_size = 500
    found: list[WorkEntryRecord] = []
    after_id = 0
    while len(found) < batch_size:
        stmt = (
            sa.select(work_entries_table)
            .where(
                work_entries_table.c.kind == "elicitation",
                work_entries_table.c.entry_id > after_id,
                ~has_reply,
            )
            .order_by(work_entries_table.c.entry_id.asc())
            .limit(batch_size)
        )
        if work_id is not None:
            stmt = stmt.where(work_entries_table.c.work_id == work_id)
        rows = list(conn.execute(stmt).mappings())
        for row in rows:
            rec = row_to_work_entry(row)
            after_id = rec.entry_id
            if _matches_open_elicitation(rec, target_id):
                found.append(rec)
                if len(found) >= batch_size:
                    break
        if len(rows) < batch_size:
            break
    return found


def query_outcomes_for_agent(
    conn: Connection, agent_id: str, *, after_entry_id: int = 0, limit: int = 50
) -> Sequence[tuple[WorkEntryRecord, WorkItemRecord]]:
    clean = agent_id.removeprefix("agent:")
    stmt = (
        sa.select(work_entries_table, work_items_table)
        .join(work_items_table, work_entries_table.c.work_id == work_items_table.c.work_id)
        .where(
            work_entries_table.c.kind == "outcome",
            work_entries_table.c.entry_id > after_entry_id,
            sa.or_(
                work_items_table.c.assignee_id == clean,
                work_items_table.c.reviewer_id == clean,
                work_items_table.c.reviewer_id == f"agent:{clean}",
                work_items_table.c.created_by == clean,
                work_items_table.c.created_by == f"agent:{clean}",
            ),
        )
        .order_by(work_entries_table.c.entry_id.asc())
        .limit(max(1, min(limit, 200)))
    )
    out: list[tuple[WorkEntryRecord, WorkItemRecord]] = []
    for row in conn.execute(stmt):
        e_map = {col.name: row[i] for i, col in enumerate(work_entries_table.columns)}
        offset = len(work_entries_table.columns)
        w_map = {col.name: row[offset + i] for i, col in enumerate(work_items_table.columns)}
        out.append((row_to_work_entry(e_map), row_to_work(w_map)))  # type: ignore[arg-type]
    return out


def query_feedback_for_agent(
    conn: Connection, agent_id: str, *, after_entry_id: int = 0, limit: int = 50
) -> Sequence[tuple[WorkEntryRecord, WorkItemRecord]]:
    """Query post-cursor review_feedback, escalation & failed verification entries for an agent."""
    clean = agent_id.removeprefix("agent:")
    stmt = (
        sa.select(work_entries_table, work_items_table)
        .join(work_items_table, work_entries_table.c.work_id == work_items_table.c.work_id)
        .where(
            work_entries_table.c.kind.in_(["review_feedback", "escalation", "verification"]),
            work_entries_table.c.entry_id > after_entry_id,
            sa.or_(
                work_items_table.c.assignee_id == clean,
                work_items_table.c.reviewer_id == clean,
                work_items_table.c.reviewer_id == f"agent:{clean}",
                work_items_table.c.created_by == clean,
                work_items_table.c.created_by == f"agent:{clean}",
            ),
        )
        .order_by(work_entries_table.c.entry_id.asc())
        .limit(max(1, min(limit, 200)))
    )
    out: list[tuple[WorkEntryRecord, WorkItemRecord]] = []
    for row in conn.execute(stmt):
        e_map = {col.name: row[i] for i, col in enumerate(work_entries_table.columns)}
        offset = len(work_entries_table.columns)
        w_map = {col.name: row[offset + i] for i, col in enumerate(work_items_table.columns)}
        entry = row_to_work_entry(e_map)  # type: ignore[arg-type]
        if entry.kind == "verification":
            try:
                meta = json.loads(entry.meta_json or "{}")
            except json.JSONDecodeError:
                meta = {}
            if isinstance(meta, dict) and meta.get("passed") is True:
                continue
        out.append((entry, row_to_work(w_map)))  # type: ignore[arg-type]
    return out

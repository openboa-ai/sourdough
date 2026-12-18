"""Unified Work Board, open claiming, owned-path leases, findings, and Signal-Before-Wait."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from sourdough.company.runtime import (
    CompanyRuntime,
    add_budget_window,
    destroy_work_sandbox,
    get_company_required,
    read_budget_window,
    row_to_agent,
    row_to_changeset,
    row_to_finding,
    row_to_proposal,
    row_to_run,
    row_to_work,
    write_audit,
)
from sourdough.company.workspaces import get_workspace_by_id, get_workspace_by_slug
from sourdough.domain.clock import format_utc, parse_utc, utc_hour_key
from sourdough.domain.errors import (
    BudgetExceededError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    ValidationError,
)
from sourdough.domain.ids import new_id
from sourdough.domain.policy import (
    canonical_json_sha256,
    check_origin_trust_invariant,
    normalize_scoped_glob,
    paths_overlap,
)
from sourdough.domain.scheduling import has_dependency_cycle

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.domain.types import (
        ActorType,
        FindingOutcome,
        FindingRecord,
        FindingSeverity,
        ProposalRecord,
        TrustLevel,
        WorkMode,
        WorkOrigin,
        WorkPriority,
        WorkRecord,
    )
    from sourdough.platform.db import WriteTransaction


def _resolve_agent_id(
    tx: WriteTransaction,
    *,
    agent_id: str | None,
    agent_slug: str | None,
) -> str | None:
    if agent_id is not None:
        row = tx.fetchone("SELECT agent_id, status FROM agents WHERE agent_id = ?", (agent_id,))
        if row is None:
            raise NotFoundError("agent_not_found", f"Agent {agent_id!r} not found.")
        if str(row["status"]) == "retired":
            raise ConflictError("agent_retired", f"Agent {agent_id!r} is retired.")
        return str(row["agent_id"])
    if agent_slug is not None:
        row = tx.fetchone("SELECT agent_id, status FROM agents WHERE slug = ?", (agent_slug,))
        if row is None:
            raise NotFoundError("agent_not_found", f"Agent slug {agent_slug!r} not found.")
        if str(row["status"]) == "retired":
            raise ConflictError("agent_retired", f"Agent {agent_slug!r} is retired.")
        return str(row["agent_id"])
    return None


def _ancestor_work_ids(tx: WriteTransaction, parent_work_id: str | None) -> frozenset[str]:
    """Return `parent_work_id` and all ancestor work IDs up to root."""
    ancestors: set[str] = set()
    cur = parent_work_id
    while cur and cur not in ancestors:
        ancestors.add(cur)
        row = tx.fetchone("SELECT parent_work_id FROM work WHERE work_id = ?", (cur,))
        if row is None or row["parent_work_id"] is None:
            break
        cur = str(row["parent_work_id"])
    return frozenset(ancestors)


def _check_owned_paths_disjoint(
    tx: WriteTransaction,
    *,
    candidate_paths: Sequence[str],
    exclude_work_ids: frozenset[str] = frozenset(),
) -> None:
    if not candidate_paths:
        return
    rows = tx.fetchall(
        """
        SELECT work_id, owned_paths_json FROM work
        WHERE status IN ('open', 'queued', 'running', 'waiting', 'blocked')
        """
    )
    for row in rows:
        wid = str(row["work_id"])
        if wid in exclude_work_ids:
            continue
        existing = tuple(str(x) for x in json.loads(str(row["owned_paths_json"] or "[]")))
        if existing and paths_overlap(candidate_paths, existing):
            raise ConflictError(
                "owned_paths_conflict",
                f"owned_paths overlaps active work {wid}.",
                detail={"conflicting_work_id": wid},
            )


def _check_dependency_acyclic(
    tx: WriteTransaction, *, work_id: str, depends_on: Sequence[str]
) -> None:
    if not depends_on:
        return
    rows = tx.fetchall("SELECT work_id, depends_on_json FROM work")
    graph: dict[str, tuple[str, ...]] = {}
    for row in rows:
        wid = str(row["work_id"])
        deps = tuple(str(x) for x in json.loads(str(row["depends_on_json"] or "[]")))
        graph[wid] = deps
    for dep in depends_on:
        if dep not in graph:
            raise NotFoundError("dependency_not_found", f"Dependency work {dep!r} not found.")
    if has_dependency_cycle(work_id, depends_on, graph):
        raise ValidationError("dependency_cycle", "Work dependency graph must remain acyclic.")


def _check_tree_budget_tx(
    tx: WriteTransaction, *, root_work_id: str, cap_micros: int | None
) -> None:
    if cap_micros is None:
        return
    row = tx.fetchone(
        """
        SELECT COALESCE(SUM(COALESCE(r.cost_micros, 0)), 0) AS spent
        FROM runs r
        JOIN work w ON r.work_id = w.work_id
        WHERE w.root_work_id = ?
        """,
        (root_work_id,),
    )
    spent = int(row["spent"]) if row is not None else 0
    if spent >= cap_micros:
        raise BudgetExceededError(
            "tree_budget_exceeded",
            f"Work tree {root_work_id} reached max_tree_cost_micros ({spent} >= {cap_micros}).",
        )


def _enforce_peer_post_cap(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    sender_agent_id: str,
    target_agent_id: str | None,
    cap_per_hour: int,
) -> None:
    hour_key = utc_hour_key(rt.clock.now())
    scope_ref = f"{sender_agent_id}:{target_agent_id or 'open'}"
    _, _, calls = read_budget_window(
        tx, window_kind="peer_post_window", scope_ref=scope_ref, window_key=hour_key
    )
    if calls >= cap_per_hour:
        raise RateLimitError(
            "peer_post_rate_limited",
            f"Hourly peer post cap ({cap_per_hour}) reached for {scope_ref}.",
        )
    add_budget_window(
        rt,
        tx,
        window_kind="peer_post_window",
        scope_ref=scope_ref,
        window_key=hour_key,
        call_delta=1,
    )


def _resolve_tree_root_and_cap(
    tx: WriteTransaction,
    *,
    wid: str,
    parent_work_id: str | None,
    requested_cap: int | None,
    policy_cap: int,
) -> tuple[str, int | None]:
    if parent_work_id is None:
        return wid, requested_cap
    parent_row = tx.fetchone(
        "SELECT root_work_id, max_tree_cost_micros FROM work WHERE work_id = ?",
        (parent_work_id,),
    )
    if parent_row is None:
        raise NotFoundError("parent_work_not_found", f"Parent {parent_work_id!r} missing.")
    root_id = str(parent_row["root_work_id"])
    cap = requested_cap
    if cap is None and parent_row["max_tree_cost_micros"] is not None:
        cap = int(parent_row["max_tree_cost_micros"])
    if cap is None:
        cap = policy_cap
    _check_tree_budget_tx(tx, root_work_id=root_id, cap_micros=cap)
    return root_id, cap


def create_work(
    rt: CompanyRuntime,
    *,
    title: str,
    instructions: str,
    origin: WorkOrigin = "founder",
    trust_level: TrustLevel = "founder",
    mode: WorkMode = "execute",
    agent_id: str | None = None,
    agent_slug: str | None = None,
    workspace_id: str | None = None,
    workspace_slug: str | None = None,
    partition_key: str | None = None,
    priority: WorkPriority = 2,
    available_at: str | None = None,
    claim_key: str | None = None,
    owned_paths: Sequence[str] = (),
    depends_on: Sequence[str] = (),
    parent_work_id: str | None = None,
    trigger_id: str | None = None,
    target_changeset_id: str | None = None,
    max_tree_cost_micros: int | None = None,
    actor_type: ActorType = "founder",
    actor_id: str = "founder",
    sender_agent_id: str | None = None,
    tx: WriteTransaction | None = None,
) -> WorkRecord:
    """Create one unified `Work` item (`open` if unassigned, `queued` if assigned)."""
    check_origin_trust_invariant(origin, trust_level)
    if not title.strip():
        raise ValidationError("invalid_title", "Work title cannot be blank.")
    scrubbed_title = rt.scrubber.scrub_text(title.strip())
    scrubbed_instr = rt.scrubber.scrub_text(instructions)
    now = rt.now_iso()
    avail = format_utc(parse_utc(available_at)) if available_at is not None else now
    wid = new_id("work")

    def _run_in_tx(inner_tx: WriteTransaction) -> WorkRecord:
        company = get_company_required(rt, tx=inner_tx)
        ws = (
            get_workspace_by_id(rt, workspace_id, tx=inner_tx)
            if workspace_id is not None
            else get_workspace_by_slug(rt, workspace_slug or "company", tx=inner_tx)
        )
        resolved_agent = _resolve_agent_id(inner_tx, agent_id=agent_id, agent_slug=agent_slug)
        norm_owned = tuple(
            f"{ws_s}:{glob_s}"
            for ws_s, glob_s in (
                normalize_scoped_glob(p, default_workspace=ws.slug) for p in owned_paths
            )
        )
        _check_owned_paths_disjoint(
            inner_tx,
            candidate_paths=norm_owned,
            exclude_work_ids=_ancestor_work_ids(inner_tx, parent_work_id),
        )
        _check_dependency_acyclic(inner_tx, work_id=wid, depends_on=depends_on)
        root_id, effective_tree_cap = _resolve_tree_root_and_cap(
            inner_tx,
            wid=wid,
            parent_work_id=parent_work_id,
            requested_cap=max_tree_cost_micros,
            policy_cap=company.policy.max_tree_cost_micros,
        )
        if origin == "peer" and sender_agent_id is not None:
            _enforce_peer_post_cap(
                rt,
                inner_tx,
                sender_agent_id=sender_agent_id,
                target_agent_id=resolved_agent,
                cap_per_hour=company.policy.max_peer_posts_per_hour,
            )

        status = "open" if resolved_agent is None else "queued"
        part = (partition_key or f"{ws.slug}:{wid}").strip()
        inner_tx.execute(
            """
            INSERT INTO work (
              work_id, parent_work_id, root_work_id, agent_id, trigger_id, workspace_id,
              title, instructions, origin, trust_level, mode, status,
              partition_key, priority, available_at, claim_key, owned_paths_json,
              depends_on_json, target_changeset_id, updates_json, latest_update_seq,
              failure_retries, audit_rounds, max_tree_cost_micros, created_at, updated_at
            ) VALUES (
              ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 0, 0, 0, ?, ?, ?
            )
            """,
            (
                wid,
                parent_work_id,
                root_id,
                resolved_agent,
                trigger_id,
                ws.workspace_id,
                scrubbed_title,
                scrubbed_instr,
                origin,
                trust_level,
                mode,
                status,
                part,
                int(priority),
                avail,
                claim_key,
                json.dumps(list(norm_owned)),
                json.dumps(list(depends_on)),
                target_changeset_id,
                effective_tree_cap,
                now,
                now,
            ),
        )
        write_audit(
            rt,
            inner_tx,
            actor_type=actor_type,
            actor_id=actor_id,
            event_type="work.created",
            resource_type="work",
            resource_id=wid,
            detail={"status": status, "origin": origin, "priority": int(priority)},
        )
        row = inner_tx.fetchone("SELECT * FROM work WHERE work_id = ?", (wid,))
        if row is None:
            raise NotFoundError("work_not_found", "Newly inserted work missing.")
        return row_to_work(dict(row))

    if tx is not None:
        rec = _run_in_tx(tx)
    else:
        with rt.db.write_tx() as new_tx:
            rec = _run_in_tx(new_tx)
    rt.events.publish("work.created", now, {"work_id": rec.work_id, "status": rec.status})
    if rec.status == "queued":
        rt.signal_wakeup()
    return rec


def claim_open_work(rt: CompanyRuntime, *, work_id: str, agent_id: str) -> WorkRecord:
    """Atomically claim an `open` board work (`WHERE status='open' AND agent_id IS NULL`)."""
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        ag_row = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (agent_id,))
        if ag_row is None:
            raise NotFoundError("agent_not_found", f"Agent {agent_id!r} not found.")
        if str(ag_row["status"]) != "active":
            raise ConflictError("agent_not_active", f"Agent {agent_id!r} cannot claim work.")
        cur = tx.execute(
            """
            UPDATE work
            SET status = 'queued', agent_id = ?, updated_at = ?
            WHERE work_id = ? AND status = 'open' AND agent_id IS NULL
            """,
            (agent_id, now, work_id),
        )
        if cur.rowcount == 0:
            exists = tx.fetchone("SELECT status FROM work WHERE work_id = ?", (work_id,))
            if exists is None:
                raise NotFoundError("work_not_found", f"Work {work_id!r} not found.")
            raise ConflictError("already_claimed", f"Work {work_id!r} is already claimed.")
        write_audit(
            rt,
            tx,
            actor_type="agent",
            actor_id=agent_id,
            event_type="work.claimed",
            resource_type="work",
            resource_id=work_id,
            detail={"agent_id": agent_id},
        )
        row = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (work_id,))
    if row is None:
        raise NotFoundError("work_not_found", f"Work {work_id!r} missing.")
    rec = row_to_work(dict(row))
    rt.events.publish("work.claimed", now, {"work_id": work_id, "agent_id": agent_id})
    rt.signal_wakeup()
    return rec


def append_work_update_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    work_id: str,
    actor_type: ActorType,
    actor_id: str,
    kind: str,
    note: str,
    requeue_if_waiting_or_blocked: bool = False,
) -> WorkRecord:
    """Atomically append a steering/event update and increment `latest_update_seq`."""
    row = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (work_id,))
    if row is None:
        raise NotFoundError("work_not_found", f"Work {work_id!r} not found.")
    work = row_to_work(dict(row))
    now = rt.now_iso()
    next_seq = work.latest_update_seq + 1
    updates = json.loads(str(row["updates_json"] or "[]"))
    updates.append(
        {
            "seq": next_seq,
            "occurred_at": now,
            "actor_type": actor_type,
            "actor_id": actor_id,
            "kind": kind,
            "note": rt.scrubber.scrub_text(note),
        }
    )
    new_status = work.status
    if requeue_if_waiting_or_blocked and work.status in {"waiting", "blocked"}:
        new_status = "queued"
    tx.execute(
        """
        UPDATE work
        SET updates_json = ?, latest_update_seq = ?, status = ?,
            available_at = CASE
                WHEN ? = 'queued' AND status != 'queued' THEN ? ELSE available_at END,
            wait_since_at = CASE WHEN ? = 'queued' THEN NULL ELSE wait_since_at END,
            updated_at = ?
        WHERE work_id = ?
        """,
        (
            json.dumps(updates),
            next_seq,
            new_status,
            new_status,
            now,
            new_status,
            now,
            work_id,
        ),
    )
    updated = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (work_id,))
    if updated is None:
        raise NotFoundError("work_not_found", f"Work {work_id!r} missing.")
    return row_to_work(dict(updated))


def steer_work(
    rt: CompanyRuntime,
    *,
    work_id: str,
    note: str,
    actor_type: ActorType = "founder",
    actor_id: str = "founder",
) -> WorkRecord:
    """Append a steering instruction (`latest_update_seq += 1`) to an active workstream."""
    if not note.strip():
        raise ValidationError("empty_steer_note", "Steer note cannot be blank.")
    with rt.db.write_tx() as tx:
        rec = append_work_update_tx(
            rt,
            tx,
            work_id=work_id,
            actor_type=actor_type,
            actor_id=actor_id,
            kind="steer",
            note=note.strip(),
            requeue_if_waiting_or_blocked=True,
        )
        write_audit(
            rt,
            tx,
            actor_type=actor_type,
            actor_id=actor_id,
            event_type="work.steered",
            resource_type="work",
            resource_id=work_id,
            detail={"latest_update_seq": rec.latest_update_seq},
        )
    rt.events.publish(
        "work.steered",
        rt.now_iso(),
        {"work_id": work_id, "latest_update_seq": rec.latest_update_seq},
    )
    if rec.status == "queued":
        rt.signal_wakeup()
    return rec


def _collect_active_descendants_tx(tx: WriteTransaction, root_work_id: str) -> list[str]:
    all_rows = tx.fetchall("SELECT work_id, parent_work_id, status FROM work")
    children_map: dict[str, list[str]] = {}
    status_map: dict[str, str] = {}
    for r in all_rows:
        wid = str(r["work_id"])
        status_map[wid] = str(r["status"])
        if r["parent_work_id"] is not None:
            children_map.setdefault(str(r["parent_work_id"]), []).append(wid)
    queue = [root_work_id]
    visited: set[str] = set()
    active_ids: list[str] = []
    while queue:
        cur_id = queue.pop(0)
        if cur_id in visited:
            continue
        visited.add(cur_id)
        if status_map.get(cur_id) in {"open", "queued", "running", "waiting", "blocked"}:
            active_ids.append(cur_id)
        queue.extend(children_map.get(cur_id, ()))
    return active_ids


async def cancel_work_cascade(
    rt: CompanyRuntime,
    *,
    work_id: str,
    reason: str = "Cancelled by founder",
    actor_type: ActorType = "founder",
    actor_id: str = "founder",
) -> tuple[WorkRecord, tuple[str, ...]]:
    """Cancel `work_id` and all active descendant works, killing live runs in `0ms`."""
    now = rt.now_iso()
    runs_to_kill: list[str] = []
    with rt.db.write_tx() as tx:
        if tx.fetchone("SELECT 1 FROM work WHERE work_id = ?", (work_id,)) is None:
            raise NotFoundError("work_not_found", f"Work {work_id!r} not found.")
        cancelled_ids = _collect_active_descendants_tx(tx, work_id)
        for cid in cancelled_ids:
            tx.execute(
                """
                UPDATE work
                SET status = 'cancelled', lease_until = NULL, wait_connector_id = NULL,
                    wait_correlation_key = NULL, wait_since_at = NULL,
                    completed_at = ?, updated_at = ?
                WHERE work_id = ?
                """,
                (now, now, cid),
            )
            r_rows = tx.fetchall(
                "SELECT run_id FROM runs WHERE work_id = ? AND status = 'running'", (cid,)
            )
            for rr in r_rows:
                rid = str(rr["run_id"])
                runs_to_kill.append(rid)
                tx.execute(
                    """
                    UPDATE runs
                    SET status = 'cancelled', finished_at = ?,
                        cost_basis = CASE
                            WHEN cost_micros IS NULL THEN 'unknown_killed'
                            ELSE cost_basis
                        END
                    WHERE run_id = ?
                    """,
                    (now, rid),
                )
        write_audit(
            rt,
            tx,
            actor_type=actor_type,
            actor_id=actor_id,
            event_type="work.cancelled",
            resource_type="work",
            resource_id=work_id,
            detail={"reason": reason, "cancelled_ids": cancelled_ids},
        )
        wake_dependent_works_tx(
            rt, tx, finished_work_ids=cancelled_ids, terminal_status="cancelled"
        )
        updated_root = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (work_id,))

    for rid in runs_to_kill:
        rt.mcp_tokens.revoke_run(rid)
        rt.llm_proxy.revoke_run(rid)
        await rt.worker.kill_run(rid)
    for cid in cancelled_ids:
        await destroy_work_sandbox(rt, cid)

    if updated_root is None:
        raise NotFoundError("work_not_found", f"Work {work_id!r} missing.")
    rec = row_to_work(dict(updated_root))
    rt.events.publish("work.cancelled", now, {"work_id": work_id, "cancelled_ids": cancelled_ids})
    return rec, tuple(cancelled_ids)


_DEP_WAKE_BATCH_LIMIT: Final[int] = 200


def _all_dependencies_done_tx(tx: WriteTransaction, dep_ids: Sequence[str]) -> bool:
    if not dep_ids:
        return True
    unique_deps = tuple(dict.fromkeys(dep_ids))
    placeholders = ",".join("?" for _ in unique_deps)
    row = tx.fetchone(
        f"""
        SELECT COUNT(*) AS cnt FROM work
        WHERE work_id IN ({placeholders}) AND status IN ('done', 'no_op')
        """,
        unique_deps,
    )
    return row is not None and int(row["cnt"]) == len(unique_deps)


def _fetch_dependent_work_page_tx(
    tx: WriteTransaction,
    *,
    finished_chunk: tuple[str, ...],
    dep_failed: bool,
    cursor: str,
    batch_limit: int,
) -> list[WorkRecord]:
    status_sql = "status IN ('waiting', 'queued')" if dep_failed else "status = 'waiting'"
    placeholders = ",".join("?" for _ in finished_chunk)
    rows = tx.fetchall(
        f"""
        SELECT * FROM work
        WHERE {status_sql}
          AND depends_on_json != '[]'
          AND EXISTS (
              SELECT 1 FROM json_each(work.depends_on_json)
              WHERE json_each.value IN ({placeholders})
          )
          AND NOT EXISTS (
              SELECT 1 FROM agents a
              WHERE a.agent_id = work.agent_id AND a.status = 'retired'
          )
          AND work_id > ?
        ORDER BY work_id ASC
        LIMIT ?
        """,
        (*finished_chunk, cursor, batch_limit),
    )
    return [row_to_work(dict(r)) for r in rows]


def wake_dependent_works_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    finished_work_ids: Sequence[str],
    terminal_status: str,
) -> tuple[str, ...]:
    """Wake dependent `waiting`/`queued` works whose `depends_on` settled, in bounded pages."""
    unique_finished = tuple(dict.fromkeys(finished_work_ids))
    if not unique_finished:
        return ()
    finished_set = set(unique_finished)
    woken: list[str] = []
    woken_set: set[str] = set()
    now = rt.now_iso()
    dep_failed = terminal_status in {"failed", "cancelled"}
    batch_limit = _DEP_WAKE_BATCH_LIMIT

    for offset in range(0, len(unique_finished), batch_limit):
        chunk = unique_finished[offset : offset + batch_limit]
        cursor = ""
        while True:
            page = _fetch_dependent_work_page_tx(
                tx,
                finished_chunk=chunk,
                dep_failed=dep_failed,
                cursor=cursor,
                batch_limit=batch_limit,
            )
            if not page:
                break
            cursor = page[-1].work_id
            for work in page:
                if work.work_id in woken_set:
                    continue
                if not dep_failed and not _all_dependencies_done_tx(tx, work.depends_on):
                    continue
                remaining_deps = (
                    [d for d in work.depends_on if d not in finished_set]
                    if dep_failed
                    else list(work.depends_on)
                )
                tx.execute(
                    "UPDATE work SET depends_on_json = ? WHERE work_id = ?",
                    (json.dumps(remaining_deps), work.work_id),
                )
                dep_ids = sorted(finished_set & set(work.depends_on))
                note = (
                    f"Dependency {dep_ids} terminated ({terminal_status})."
                    if dep_failed
                    else "All work dependencies completed."
                )
                append_work_update_tx(
                    rt,
                    tx,
                    work_id=work.work_id,
                    actor_type="system",
                    actor_id="scheduler",
                    kind="dependency_wake",
                    note=note,
                    requeue_if_waiting_or_blocked=True,
                )
                woken_set.add(work.work_id)
                woken.append(work.work_id)
            if len(page) < batch_limit:
                break
    if woken:
        rt.events.publish("work.woken", now, {"work_ids": woken})
    return tuple(woken)


def _find_failed_dependencies_tx(
    tx: WriteTransaction, dep_ids: Sequence[str]
) -> list[dict[str, str]]:
    failed: list[dict[str, str]] = []
    for dep_id in dep_ids:
        dep_row = tx.fetchone("SELECT status FROM work WHERE work_id = ?", (dep_id,))
        if dep_row is not None and str(dep_row["status"]) in {"failed", "cancelled"}:
            failed.append({"work_id": dep_id, "status": str(dep_row["status"])})
    return failed


def _resolve_wait_connector_or_arrived_signal_tx(
    tx: WriteTransaction,
    *,
    connector_slug: str | None,
    correlation_key: str | None,
    check_since: str,
) -> tuple[str | None, dict[str, object] | None]:
    if connector_slug is None:
        return None, None
    c_row = tx.fetchone("SELECT connector_id FROM connectors WHERE slug = ?", (connector_slug,))
    if c_row is None:
        raise NotFoundError("connector_not_found", f"Connector {connector_slug!r} not found.")
    connector_id = str(c_row["connector_id"])
    if not correlation_key:
        return connector_id, None
    sig = tx.fetchone(
        """
        SELECT external_signal_id, external_event_id, payload_json, received_at
        FROM external_signals
        WHERE connector_id = ? AND correlation_key = ? AND received_at >= ?
        ORDER BY received_at ASC LIMIT 1
        """,
        (connector_id, correlation_key, check_since),
    )
    if sig is None:
        return connector_id, None
    return connector_id, {
        "external_signal_id": str(sig["external_signal_id"]),
        "external_event_id": str(sig["external_event_id"]),
        "received_at": str(sig["received_at"]),
        "payload": json.loads(str(sig["payload_json"])),
    }


def wait_work(
    rt: CompanyRuntime,
    *,
    work_id: str,
    run_id: str,
    wake_at: str,
    connector_slug: str | None = None,
    correlation_key: str | None = None,
    since_at: str | None = None,
    wait_for_work_ids: Sequence[str] = (),
    wip_ref: str | None = None,
    company_wip_ref: str | None = None,
    clear_wip_ref: bool = False,
    clear_company_wip_ref: bool = False,
) -> tuple[str, dict[str, object]]:
    """Transition `work -> waiting` (`$0` idle), or return immediately on `Signal-Before-Wait`."""
    norm_wake_at = format_utc(parse_utc(wake_at))
    norm_since_at = format_utc(parse_utc(since_at)) if since_at is not None else None
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        row = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (work_id,))
        if row is None:
            raise NotFoundError("work_not_found", f"Work {work_id!r} not found.")
        work = row_to_work(dict(row))
        if work.status != "running":
            raise ConflictError(
                "work_not_running", f"Work {work_id!r} is {work.status}, not running."
            )

        connector_id, arrived = _resolve_wait_connector_or_arrived_signal_tx(
            tx,
            connector_slug=connector_slug,
            correlation_key=correlation_key,
            check_since=norm_since_at or work.updated_at,
        )
        if arrived is not None:
            return "signal_already_arrived", arrived

        new_deps = list(work.depends_on)
        for dep_id in wait_for_work_ids:
            if dep_id not in new_deps:
                new_deps.append(dep_id)
        if wait_for_work_ids:
            _check_dependency_acyclic(tx, work_id=work_id, depends_on=new_deps)
            if failed_deps := _find_failed_dependencies_tx(tx, new_deps):
                return "dependency_already_failed", {"failed_dependencies": failed_deps}

        tx.execute(
            """
            UPDATE work
            SET status = 'waiting', available_at = ?, lease_until = NULL,
                wait_connector_id = ?, wait_correlation_key = ?, wait_since_at = ?,
                depends_on_json = ?,
                wip_ref = CASE WHEN ? THEN NULL ELSE COALESCE(?, wip_ref) END,
                company_wip_ref = CASE WHEN ? THEN NULL ELSE COALESCE(?, company_wip_ref) END,
                updated_at = ?
            WHERE work_id = ?
            """,
            (
                norm_wake_at,
                connector_id,
                correlation_key,
                norm_since_at or now,
                json.dumps(new_deps),
                1 if clear_wip_ref else 0,
                wip_ref,
                1 if clear_company_wip_ref else 0,
                company_wip_ref,
                now,
                work_id,
            ),
        )
        tx.execute(
            """
            UPDATE runs SET status = 'completed', finished_at = ?
            WHERE run_id = ? AND status = 'running'
            """,
            (now, run_id),
        )
        write_audit(
            rt,
            tx,
            actor_type="agent",
            actor_id=work.agent_id or "agent",
            event_type="work.waiting",
            resource_type="work",
            resource_id=work_id,
            detail={"run_id": run_id, "wake_at": norm_wake_at, "correlation_key": correlation_key},
        )
    rt.schedule_run_termination(run_id)
    rt.events.publish("work.waiting", now, {"work_id": work_id, "wake_at": norm_wake_at})
    return "waiting", {"work_id": work_id, "wake_at": norm_wake_at}


def record_finding(
    rt: CompanyRuntime,
    *,
    title: str,
    summary: str,
    severity: FindingSeverity = "info",
    evidence: Mapping[str, object] | None = None,
    work_id: str | None = None,
    run_id: str | None = None,
    agent_id: str | None = None,
    audited_changeset_id: str | None = None,
    supersedes_finding_id: str | None = None,
    dedup_key: str | None = None,
    outcome: FindingOutcome | None = None,
    tx: WriteTransaction | None = None,
) -> FindingRecord:
    """Persist a verbatim-evidence `Finding` with open-key dedup and optional supersession."""
    now = rt.now_iso()
    fid = new_id("finding")
    clean_title = rt.scrubber.scrub_text(title.strip())
    clean_summary = rt.scrubber.scrub_text(summary.strip())
    clean_evidence = rt.scrubber.scrub_text(json.dumps(dict(evidence or {}), sort_keys=True))

    def _run_in_tx(inner_tx: WriteTransaction) -> FindingRecord:
        if dedup_key is not None:
            existing = inner_tx.fetchone(
                "SELECT * FROM findings WHERE dedup_key = ? AND status = 'open'", (dedup_key,)
            )
            if existing is not None:
                return row_to_finding(dict(existing))
        if supersedes_finding_id is not None:
            inner_tx.execute(
                "UPDATE findings SET status = 'dismissed', updated_at = ? WHERE finding_id = ?",
                (now, supersedes_finding_id),
            )
        inner_tx.execute(
            """
            INSERT INTO findings (
              finding_id, work_id, run_id, agent_id, audited_changeset_id,
              supersedes_finding_id, dedup_key, severity, title, summary,
              evidence_json, outcome, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (
                fid,
                work_id,
                run_id,
                agent_id,
                audited_changeset_id,
                supersedes_finding_id,
                dedup_key,
                severity,
                clean_title,
                clean_summary,
                clean_evidence,
                outcome,
                now,
                now,
            ),
        )
        row = inner_tx.fetchone("SELECT * FROM findings WHERE finding_id = ?", (fid,))
        if row is None:
            raise NotFoundError("finding_not_found", "Inserted finding disappeared.")
        return row_to_finding(dict(row))

    if tx is not None:
        rec = _run_in_tx(tx)
    else:
        with rt.db.write_tx() as new_tx:
            rec = _run_in_tx(new_tx)
    rt.events.publish("finding.recorded", now, {"finding_id": rec.finding_id, "severity": severity})
    return rec


def complete_isolated_research_work(
    rt: CompanyRuntime,
    *,
    work_id: str,
    run_id: str,
    agent_id: str,
    finding_id: str,
    trace_id: str | None = None,
) -> None:
    """Settle an `isolated_research` Work to `done` after recording its evidence-backed Finding."""
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        cur = tx.execute(
            """
            UPDATE work
            SET status = 'done', lease_until = NULL, wip_ref = NULL, company_wip_ref = NULL,
                completed_at = ?, updated_at = ?
            WHERE work_id = ? AND mode = 'isolated_research' AND status = 'running'
            """,
            (now, now, work_id),
        )
        if cur.rowcount == 0:
            return
        tx.execute(
            """
            UPDATE runs SET status = 'completed', finished_at = ?
            WHERE run_id = ? AND status = 'running'
            """,
            (now, run_id),
        )
        wake_dependent_works_tx(rt, tx, finished_work_ids=(work_id,), terminal_status="done")
        write_audit(
            rt,
            tx,
            actor_type="agent",
            actor_id=agent_id,
            event_type="work.done",
            resource_type="work",
            resource_id=work_id,
            detail={"mode": "isolated_research", "finding_id": finding_id, "run_id": run_id},
            trace_id=trace_id,
        )
    rt.schedule_run_termination(run_id)
    rt.events.publish("work.done", now, {"work_id": work_id, "finding_id": finding_id})
    rt.signal_wakeup()


def request_decision_proposal(
    rt: CompanyRuntime,
    *,
    work_id: str,
    run_id: str,
    agent_id: str,
    title: str,
    summary: str,
    dedup_key: str | None = None,
    options: Sequence[str] = (),
    wip_ref: str | None = None,
    company_wip_ref: str | None = None,
    clear_wip_ref: bool = False,
    clear_company_wip_ref: bool = False,
) -> ProposalRecord:
    """Open a bounded voluntary `unresolvable_deadlock` `Proposal` and block `work`."""
    now = rt.now_iso()
    pid = new_id("proposal")
    payload = {"title": title, "summary": summary, "options": list(options), "work_id": work_id}
    payload_sha = canonical_json_sha256(payload)
    payload_json = rt.scrubber.scrub_text(json.dumps(payload, sort_keys=True))
    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        if dedup_key is not None:
            existing = tx.fetchone(
                "SELECT * FROM proposals WHERE dedup_key = ? AND status = 'pending'", (dedup_key,)
            )
            if existing is not None:
                return row_to_proposal(dict(existing))
        cnt_row = tx.fetchone(
            """
            SELECT COUNT(*) AS cnt FROM proposals
            WHERE action_kind = 'decision' AND status = 'pending'
            """
        )
        pending_cnt = int(cnt_row["cnt"]) if cnt_row is not None else 0
        if pending_cnt >= company.policy.max_pending_decision_proposals:
            cap = company.policy.max_pending_decision_proposals
            raise ForbiddenError(
                "decision_proposal_cap_reached",
                f"Pending decision proposal cap ({cap}) reached.",
            )
        tx.execute(
            """
            INSERT INTO proposals (
              proposal_id, work_id, run_id, agent_id, dedup_key, stop_kind, action_kind,
              title, summary, payload_sha256, payload_json, status, fulfillment_status, created_at
            ) VALUES (
              ?, ?, ?, ?, ?, 'unresolvable_deadlock', 'decision',
              ?, ?, ?, ?, 'pending', 'none', ?
            )
            """,
            (
                pid,
                work_id,
                run_id,
                agent_id,
                dedup_key,
                rt.scrubber.scrub_text(title.strip()),
                rt.scrubber.scrub_text(summary.strip()),
                payload_sha,
                payload_json,
                now,
            ),
        )
        tx.execute(
            """
            UPDATE work
            SET status = 'blocked', lease_until = NULL,
                wip_ref = CASE WHEN ? THEN NULL ELSE COALESCE(?, wip_ref) END,
                company_wip_ref = CASE WHEN ? THEN NULL ELSE COALESCE(?, company_wip_ref) END,
                updated_at = ?
            WHERE work_id = ?
            """,
            (
                1 if clear_wip_ref else 0,
                wip_ref,
                1 if clear_company_wip_ref else 0,
                company_wip_ref,
                now,
                work_id,
            ),
        )
        tx.execute(
            """
            UPDATE runs SET status = 'completed', finished_at = ?
            WHERE run_id = ? AND status = 'running'
            """,
            (now, run_id),
        )
        write_audit(
            rt,
            tx,
            actor_type="agent",
            actor_id=agent_id,
            event_type="proposal.created",
            resource_type="proposal",
            resource_id=pid,
            detail={"stop_kind": "unresolvable_deadlock", "action_kind": "decision"},
        )
        row = tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (pid,))
    rt.schedule_run_termination(run_id)
    if row is None:
        raise NotFoundError("proposal_not_found", "Inserted proposal missing.")
    prop = row_to_proposal(dict(row))
    rt.events.publish("proposal.created", now, {"proposal_id": pid, "work_id": work_id})
    return prop


def list_work(
    rt: CompanyRuntime, *, status: str | None = None, limit: int = 200
) -> tuple[WorkRecord, ...]:
    """Return bounded list of `WorkRecord`s."""
    bounded = max(1, min(limit, 500))
    if status is not None:
        rows = rt.db.fetchall(
            "SELECT * FROM work WHERE status = ? ORDER BY priority ASC, created_at DESC LIMIT ?",
            (status, bounded),
        )
    else:
        rows = rt.db.fetchall(
            "SELECT * FROM work ORDER BY priority ASC, created_at DESC LIMIT ?", (bounded,)
        )
    return tuple(row_to_work(dict(r)) for r in rows)


def get_work_detail(rt: CompanyRuntime, work_id: str) -> dict[str, object]:
    """Fetch `Work`, its `Runs`, `Changesets`, `Findings`, and `Proposals`."""
    row = rt.db.fetchone("SELECT * FROM work WHERE work_id = ?", (work_id,))
    if row is None:
        raise NotFoundError("work_not_found", f"Work {work_id!r} not found.")
    runs = rt.db.fetchall(
        "SELECT * FROM runs WHERE work_id = ? ORDER BY started_at ASC LIMIT 100", (work_id,)
    )
    changesets = rt.db.fetchall(
        "SELECT * FROM changesets WHERE work_id = ? ORDER BY created_at ASC LIMIT 100", (work_id,)
    )
    findings = rt.db.fetchall(
        "SELECT * FROM findings WHERE work_id = ? ORDER BY created_at ASC LIMIT 100", (work_id,)
    )
    proposals = rt.db.fetchall(
        "SELECT * FROM proposals WHERE work_id = ? ORDER BY created_at ASC LIMIT 100", (work_id,)
    )
    return {
        "work": row_to_work(dict(row)),
        "runs": tuple(row_to_run(dict(r)) for r in runs),
        "changesets": tuple(row_to_changeset(dict(c)) for c in changesets),
        "findings": tuple(row_to_finding(dict(f)) for f in findings),
        "proposals": tuple(row_to_proposal(dict(p)) for p in proposals),
    }


def list_active_agents_roster(rt: CompanyRuntime) -> tuple[dict[str, object], ...]:
    """Return compact Transactive Roster of active agents for `sourdough_company_state`."""
    rows = rt.db.fetchall("SELECT * FROM agents WHERE status = 'active' ORDER BY slug LIMIT 200")
    out: list[dict[str, object]] = []
    for row in rows:
        ag = row_to_agent(dict(row))
        out.append(
            {
                "agent_id": ag.agent_id,
                "slug": ag.slug,
                "name": ag.name,
                "mandate": ag.mandate,
                "harness": ag.harness,
                "model": ag.model,
            }
        )
    return tuple(out)


def list_findings(
    rt: CompanyRuntime, *, status: str | None = None, limit: int = 100
) -> tuple[FindingRecord, ...]:
    """List recent findings optionally filtered by status."""
    bounded = max(1, min(limit, 500))
    if status is not None:
        rows = rt.db.fetchall(
            "SELECT * FROM findings WHERE status = ? ORDER BY created_at DESC LIMIT ?",
            (status, bounded),
        )
    else:
        rows = rt.db.fetchall("SELECT * FROM findings ORDER BY created_at DESC LIMIT ?", (bounded,))
    return tuple(row_to_finding(dict(r)) for r in rows)


def update_finding_status(
    rt: CompanyRuntime,
    finding_id: str,
    *,
    status: str,
) -> FindingRecord:
    """Update a finding status (`open | acknowledged | dismissed`)."""
    if status not in {"open", "acknowledged", "dismissed"}:
        raise ValidationError("invalid_finding_status", f"Unsupported finding status: {status!r}")
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        cur = tx.execute(
            "UPDATE findings SET status = ?, updated_at = ? WHERE finding_id = ?",
            (status, now, finding_id),
        )
        if cur.rowcount == 0:
            raise NotFoundError("finding_not_found", f"Finding {finding_id!r} not found.")
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="finding.updated",
            resource_type="finding",
            resource_id=finding_id,
            detail={"status": status},
        )
        row = tx.fetchone("SELECT * FROM findings WHERE finding_id = ?", (finding_id,))
    if row is None:
        raise NotFoundError("finding_not_found", f"Finding {finding_id!r} missing.")
    return row_to_finding(dict(row))


def read_run_logs(rt: CompanyRuntime, run_id: str) -> dict[str, object]:
    """Return scrubbed JSONL log lines for one `Run`."""
    row = rt.db.fetchone("SELECT * FROM runs WHERE run_id = ?", (run_id,))
    if row is None:
        raise NotFoundError("run_not_found", f"Run {run_id!r} not found.")
    run = row_to_run(dict(row))
    lines: list[str] = []
    if run.log_path:
        log_file = rt.company_dir / "logs" / f"{run.run_id}.jsonl"
        if log_file.is_file():
            raw = log_file.read_text(encoding="utf-8", errors="replace")
            lines = [rt.scrubber.scrub_text(ln) for ln in raw.splitlines()]
    return {"run_id": run.run_id, "status": run.status, "lines": lines}

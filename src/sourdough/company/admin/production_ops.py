"""Production :8080 oversight routes: overview, digest/ack, approve, branches & recovery."""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sourdough.company.admin.production_recovery import (
    RecoveryCtx,
    cancel_inbox_item,
    finish_oauth_callback,
    list_briefings_rollup,
    list_inbox_items,
    patch_connector_record,
    resolve_outbox_item,
    retry_inbox_item,
    start_oauth_flow,
)
from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.collab import (
    PublishCoordinator,
    PublishFlowInput,
    UpdateWorkInput,
    WorkBoardService,
)
from sourdough.company.connectors import ConnectorService
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.repos import RepoBranch, RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import WorkItemRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import (
    PreconditionFailedError,
    ValidationFailedError,
    VersionConflictError,
)

_DAY_NS = 24 * 60 * 60 * 1_000_000_000


def is_board_escalated_work(item: WorkItemRecord, known_agent_ids: set[str]) -> bool:
    """Strict REQ-UI-02 filter separating Board escalations from peer agent reviews."""
    if item.status != "in_review":
        return False
    rev = (item.reviewer_id or "").strip()
    if not rev or rev == "board" or rev.startswith("board:"):
        return True
    return not (rev.startswith("agent:") or rev in known_agent_ids)


def _extract_work_branch(links_json: str) -> str | None:
    try:
        raw = json.loads(links_json or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, list):
        return None
    for entry in raw:
        if not isinstance(entry, str):
            continue
        clean = entry.strip().removeprefix("branch:")
        if clean.startswith("work/"):
            return clean
    return None


@dataclass(frozen=True, slots=True)
class AdminProductionDeps:
    """Dependencies injected into CompanyAdminProductionOps."""

    state: StateStore
    repo: RepoStore
    config_mgr: ConfigManager
    pause: OperationalPauseService
    work_board: WorkBoardService
    connectors: ConnectorService
    data_dir: pathlib.Path
    transport: EventTransport | None = None
    audit: AuditService | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class CompanyAdminProductionOps:
    """Implements AdminProductionHandler (:8080 production oversight & recovery routes)."""

    def __init__(self, deps: AdminProductionDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._ids: IdGenerator = deps.ids or UuidIdGenerator()
        self._oauth_states: dict[str, tuple[str, str, int]] = {}

    @property
    def _ack_path(self) -> pathlib.Path:
        return self._deps.data_dir / "state" / "board_ack.json"

    def _read_ack(self) -> tuple[int | None, str | None]:
        if not self._ack_path.exists():
            return None, None
        try:
            raw = json.loads(self._ack_path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return None, None
        ack_ns = raw.get("ack_at_ns")
        actor = raw.get("actor_id")
        return (
            ack_ns if isinstance(ack_ns, int) else None,
            actor if isinstance(actor, str) else None,
        )

    def _safe_branches(self, *, prefix: str = "") -> list[RepoBranch]:
        try:
            return list(self._deps.repo.list_branches(prefix=prefix))
        except Exception:
            return []

    async def _emit(
        self, *, topic: str, actor_id: str, resource_ref: str, payload: Mapping[str, Any]
    ) -> None:
        if self._deps.transport is None:
            return
        ev_id = self._ids.new_id("ev")
        with contextlib.suppress(Exception):
            await self._deps.transport.publish(
                EventEnvelope(
                    event_id=ev_id,
                    topic=topic,
                    source="admin",
                    actor_id=actor_id,
                    resource_ref=resource_ref,
                    dedupe_key=f"{topic}:{ev_id}",
                    occurred_at_ns=self._clock.now_ns(),
                    payload=dict(payload),
                )
            )

    def _record_audit(
        self,
        *,
        actor_id: str,
        action: str,
        resource: str,
        reason_code: str,
        metadata: Mapping[str, Any],
    ) -> None:
        if self._deps.audit is None:
            return
        self._deps.audit.record(
            AuditEventInput(
                actor_id=actor_id,
                action=action,
                resource=resource,
                outcome="allowed",
                reason_code=reason_code,
                metadata=metadata,
            )
        )

    async def get_overview(self) -> Mapping[str, Any]:
        cfg = self._deps.config_mgr.get().config
        with self._deps.state.begin_read() as ro:
            agents = ro.agents.list()
            work_items = ro.collab.list_work_items(limit=5000)
            shifts = ro.scheduler.list_shifts(limit=500)
            dead_letters = ro.scheduler.list_inbox_items(state="dead_letter", limit=500)
            unknown_outbox = ro.connectors.list_outbox(states=("outcome_unknown",), limit=500)
            timers = ro.scheduler.list_timers(status="active", limit=500)
            denied_audits = ro.audit.list_entries(outcome="denied", limit=50)
        known_ids = {a.agent_id for a in agents}
        active_agents = [a for a in agents if a.status == "active"]
        branches = self._safe_branches()
        esc_branches = [b for b in branches if b.kind in {"consolidation", "conflict"}]
        board_work = [w for w in work_items if is_board_escalated_work(w, known_ids)]
        blocked_work = [w for w in work_items if w.status == "blocked"]
        active_shifts = [s for s in shifts if s.status == "running"]
        failed_shifts = [s for s in shifts[:50] if s.status in {"failed", "timed_out"}]
        ack_ns, _ = self._read_ack()
        return {
            "instance_id": cfg.instance_id,
            "company_name": cfg.company.name,
            "agent_count": len(active_agents),
            "retired_agent_count": len(agents) - len(active_agents),
            "active_pauses": sorted(self._deps.pause.list_active().keys()),
            "active_shifts": len(active_shifts),
            "board_decision_count": len(board_work) + len(esc_branches) + len(unknown_outbox),
            "exception_count": (
                len(blocked_work) + len(failed_shifts) + len(dead_letters) + len(denied_audits)
            ),
            "outcome_unknown_count": len(unknown_outbox),
            "dead_letter_count": len(dead_letters),
            "pending_branch_count": len(branches),
            "next_scheduled_wake_ns": min((t.due_at_ns for t in timers), default=None),
            "board_ack_at_ns": ack_ns,
        }

    async def get_digest(self, *, since_ns: int | None = None) -> Mapping[str, Any]:
        now_ns = self._clock.now_ns()
        ack_ns, ack_actor = self._read_ack()
        effective_since = (
            since_ns
            if since_ns is not None
            else (ack_ns if ack_ns is not None else max(0, now_ns - _DAY_NS))
        )
        with self._deps.state.begin_read() as ro:
            agents = ro.agents.list()
            work_items = ro.collab.list_work_items(limit=5000)
            shifts = ro.scheduler.list_shifts(limit=500)
            dead_letters = ro.scheduler.list_inbox_items(state="dead_letter", limit=200)
            unknown_outbox = ro.connectors.list_outbox(states=("outcome_unknown",), limit=200)
            usage = ro.ledger.list_usage(limit=2000)
            timers = ro.scheduler.list_timers(status="active", limit=200)
            denied_audits = ro.audit.list_entries(outcome="denied", limit=50)
        known_ids = {a.agent_id for a in agents}
        recent_shifts = [
            s for s in shifts if (s.finished_at_ns or s.started_at_ns) > effective_since
        ]
        completed_shifts = [s for s in recent_shifts if s.status == "succeeded"]
        failed_shifts = [s for s in recent_shifts if s.status in {"failed", "timed_out"}]
        completed_work = [
            w for w in work_items if w.status == "done" and w.updated_at_ns > effective_since
        ]
        pending_decisions = [w for w in work_items if is_board_escalated_work(w, known_ids)]
        blocked_work = [w for w in work_items if w.status == "blocked"]
        recent_denied = [a for a in denied_audits if a.occurred_at_ns > effective_since]
        recent_usage = [u for u in usage if u.recorded_at_ns > effective_since]
        try:
            commits = [c for c in self._deps.repo.log(limit=50) if c.timestamp_ns > effective_since]
        except Exception:
            commits = []
        highlights: list[dict[str, Any]] = (
            [
                {
                    "kind": "decision",
                    "title": w.title,
                    "ref": f"work:{w.work_id}",
                    "at_ns": w.updated_at_ns,
                }
                for w in pending_decisions[:3]
            ]
            + [
                {
                    "kind": "exception",
                    "title": f"{s.agent_id} shift failed ({s.error_code or s.status})",
                    "ref": f"shift:{s.shift_id}",
                    "at_ns": s.finished_at_ns or s.started_at_ns,
                }
                for s in failed_shifts[:2]
            ]
            + [
                {
                    "kind": "outcome",
                    "title": w.title,
                    "ref": f"work:{w.work_id}",
                    "at_ns": w.updated_at_ns,
                }
                for w in completed_work[:3]
            ]
        )
        return {
            "since_ns": effective_since,
            "ack_at_ns": ack_ns,
            "ack_actor_id": ack_actor,
            "now_ns": now_ns,
            "shifts_completed": len(completed_shifts),
            "shifts_failed": len(failed_shifts),
            "work_completed": len(completed_work),
            "decisions_pending": len(pending_decisions) + len(unknown_outbox),
            "exceptions_count": (
                len(blocked_work) + len(failed_shifts) + len(dead_letters) + len(recent_denied)
            ),
            "commits_count": len(commits),
            "api_cost_delta_minor": sum(
                u.cost_minor or 0 for u in recent_usage if u.billing_mode == "api_usage"
            ),
            "tokens_delta": sum(u.input_tokens + u.output_tokens for u in recent_usage),
            "last_run_at_ns": max(
                (s.finished_at_ns or s.started_at_ns for s in shifts), default=None
            ),
            "next_wake_at_ns": min((t.due_at_ns for t in timers), default=None),
            "highlights": highlights[:8],
        }

    async def ack_board_visit(
        self, *, ack_at_ns: int | None = None, actor_id: str = "board:owner"
    ) -> Mapping[str, Any]:
        ts = self._clock.now_ns() if ack_at_ns is None else ack_at_ns
        if ts < 0:
            raise ValidationFailedError("ack_at_ns must be non-negative.")
        self._ack_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._ack_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"ack_at_ns": ts, "actor_id": actor_id}, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(tmp, self._ack_path)
        self._record_audit(
            actor_id=actor_id,
            action="board.ack",
            resource="board:digest",
            reason_code="explicit_ack",
            metadata={"ack_at_ns": ts},
        )
        return {"ack_at_ns": ts, "actor_id": actor_id}

    def _resolve_work_branch(self, raw_branch: str | None, assignee_id: str | None) -> str | None:
        if raw_branch is None:
            return None
        branches = {b.name for b in self._safe_branches(prefix="work/")}
        if raw_branch in branches:
            return raw_branch
        if raw_branch.startswith("work/") and assignee_id:
            clean_aid = assignee_id.removeprefix("agent:")
            scoped = f"work/{clean_aid}/{raw_branch.removeprefix('work/')}"
            if scoped in branches:
                return scoped
        return raw_branch

    async def approve_work(
        self,
        work_id: str,
        *,
        expected_version: int,
        title: str = "",
        actor_id: str = "board:owner",
    ) -> Mapping[str, Any]:
        details = self._deps.work_board.get_details(work_id)
        item = details.item
        if item.version != expected_version:
            raise VersionConflictError(
                f"Work '{work_id}' version mismatch: "
                f"expected {expected_version}, got {item.version}."
            )
        branch = self._resolve_work_branch(_extract_work_branch(item.links_json), item.assignee_id)
        merged_sha: str | None = None
        changed_files: list[str] = []
        if branch is not None:
            coordinator = PublishCoordinator(
                state=self._deps.state,
                config_provider=lambda: self._deps.config_mgr.get().config,
                repo=self._deps.repo,
                work_board=self._deps.work_board,
                transport=self._deps.transport,
                clock=self._clock,
            )
            try:
                pub = await coordinator.publish(
                    PublishFlowInput(
                        mode="merge",
                        branch=branch,
                        actor_id=actor_id,
                        title=title or f"approve: {item.title}",
                        work_id=work_id,
                        complete_work=True,
                        expected_work_version=expected_version,
                    )
                )
            except PreconditionFailedError as exc:
                owner = item.assignee_id or "ceo"
                raise PreconditionFailedError(
                    f"Merge conflict merging '{branch}' for work '{work_id}'.",
                    hint=f"Send back to {owner} to rebase '{branch}' onto main.",
                ) from exc
            merged_sha = pub.get("commit_sha")
            changed_files = list(pub.get("changed_files") or ())
            unblocked = tuple(pub.get("unblocked_work_ids") or ())
            saved_status = str(pub.get("work_status") or "done")
            saved_version = int(pub.get("work_version") or (expected_version + 1))
        else:
            saved, unblocked = await self._deps.work_board.update_item(
                UpdateWorkInput(
                    work_id=work_id,
                    expected_version=expected_version,
                    actor_id=actor_id,
                    status="done",
                )
            )
            saved_status = saved.status
            saved_version = saved.version
        self._record_audit(
            actor_id=actor_id,
            action="work.approve",
            resource=f"work:{work_id}",
            reason_code="board_approved",
            metadata={"branch": branch, "commit_sha": merged_sha, "unblocked": list(unblocked)},
        )
        return {
            "work_id": work_id,
            "status": saved_status,
            "version": saved_version,
            "merged_branch": branch,
            "commit_sha": merged_sha,
            "changed_files": changed_files,
            "unblocked_work_ids": list(unblocked),
        }

    async def list_repo_branches(self, *, prefix: str = "") -> Mapping[str, Any]:
        return {
            "prefix": prefix,
            "branches": [
                {
                    "name": b.name,
                    "sha": b.sha,
                    "timestamp_ns": b.timestamp_ns,
                    "subject": b.subject,
                    "kind": b.kind,
                    "merged": b.merged,
                }
                for b in self._safe_branches(prefix=prefix)
            ],
        }

    async def list_briefings(
        self, *, cursor: str | None = None, limit: int = 20, since_ns: int | None = None
    ) -> Mapping[str, Any]:
        return list_briefings_rollup(
            self._deps.state, cursor=cursor, limit=limit, since_ns=since_ns
        )

    async def list_inbox(
        self, *, agent_id: str | None = None, state: str | None = None, limit: int = 100
    ) -> Mapping[str, Any]:
        return list_inbox_items(
            self._deps.state, agent_id=agent_id, state_filter=state, limit=limit
        )

    async def retry_inbox(
        self, item_id: str, *, actor_id: str = "board:owner"
    ) -> Mapping[str, Any]:
        return retry_inbox_item(
            self._deps.state,
            item_id,
            actor_id=actor_id,
            clock=self._clock,
            record_audit=self._record_audit,
        )

    async def cancel_inbox(
        self, item_id: str, *, actor_id: str = "board:owner"
    ) -> Mapping[str, Any]:
        return cancel_inbox_item(
            self._deps.state,
            item_id,
            actor_id=actor_id,
            clock=self._clock,
            record_audit=self._record_audit,
        )

    def _recovery_ctx(self) -> RecoveryCtx:
        return RecoveryCtx(
            state=self._deps.state,
            connectors=self._deps.connectors,
            clock=self._clock,
            record_audit=self._record_audit,
            emit=self._emit,
        )

    async def resolve_outbox(
        self,
        outbox_id: str,
        *,
        outcome: str,
        reason: str = "",
        actor_id: str = "board:owner",
    ) -> Mapping[str, Any]:
        return await resolve_outbox_item(
            self._recovery_ctx(), outbox_id, outcome=outcome, reason=reason, actor_id=actor_id
        )

    async def patch_connector(
        self, name: str, payload: Mapping[str, Any], *, actor_id: str = "board:owner"
    ) -> Mapping[str, Any]:
        return patch_connector_record(self._recovery_ctx(), name, payload, actor_id=actor_id)

    async def start_connector_oauth(self, name: str) -> Mapping[str, Any]:
        return start_oauth_flow(self._deps.connectors, self._oauth_states, name, clock=self._clock)

    async def callback_connector_oauth(
        self, name: str, *, code: str, state: str
    ) -> Mapping[str, Any]:
        return finish_oauth_callback(
            self._deps.connectors,
            self._oauth_states,
            name,
            code=code,
            state_param=state,
            record_audit=self._record_audit,
        )


__all__ = ["AdminProductionDeps", "CompanyAdminProductionOps", "is_board_escalated_work"]

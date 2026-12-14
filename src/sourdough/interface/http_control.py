"""L3 Control Plane HTTP & SSE API (`127.0.0.1` loopback, `host.token`, `/api/v1/*`)."""

from __future__ import annotations

import asyncio
import hmac
import json
from typing import TYPE_CHECKING, Final

from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse

from sourdough.interface import http_common as hc
from sourdough.kernel.clock import format_utc, now_utc_str, parse_utc
from sourdough.kernel.errors import (
    AuthError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    SourdoughError,
    ValidationError,
)
from sourdough.kernel.policy import normalize_repo_path
from sourdough.os import outbound as ob
from sourdough.os import triggers as tr
from sourdough.os.briefing import build_briefing
from sourdough.os.validators import policy_from_mapping, scrub_json_value

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from starlette.types import Receive, Scope, Send

    from sourdough.os.company import CompanyService
    from sourdough.os.merge_gate import MergeGate
    from sourdough.os.proposals import ProposalService
    from sourdough.os.scheduler import Scheduler

_MAX_WORKSPACE_FILE_BYTES: Final[int] = 1024 * 1024
_SSE_KEEPALIVE_SECONDS: Final[float] = 15.0
_TERMINAL_TASK_STATUSES: Final[frozenset[str]] = frozenset({"done", "failed", "cancelled"})
_VALID_TRIGGER_MODES: Final[frozenset[str]] = frozenset({"standard", "blind_research"})
_TRIGGER_PATCH_KEYS: Final[frozenset[str]] = frozenset({"enabled", "reset_failures"})
_CONNECTOR_PATCH_KEYS: Final[frozenset[str]] = frozenset({"enabled"})


class _SseResponse(StreamingResponse):
    """SSE `StreamingResponse` guaranteeing subscriber cleanup even on pre-start abort."""

    def __init__(
        self,
        content: AsyncIterator[str],
        *,
        hub: hc.EventHub,
        entry: tuple[
            asyncio.AbstractEventLoop, asyncio.Queue[tuple[str, dict[str, object]] | None]
        ],
    ) -> None:
        super().__init__(content, media_type="text/event-stream")
        self._hub = hub
        self._entry = entry

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._hub.unsubscribe(self._entry)


class _ControlApi:
    """Flat, low-complexity handler binder for all 35 Control Plane endpoints."""

    def __init__(
        self,
        *,
        company: CompanyService,
        merge_gate: MergeGate,
        proposals: ProposalService,
        scheduler: Scheduler,
        event_hub: hc.EventHub,
    ) -> None:
        self._company = company
        self._merge_gate = merge_gate
        self._proposals = proposals
        self._scheduler = scheduler
        self._event_hub = event_hub

    def _scrub(self, payload: dict[str, object]) -> dict[str, object]:
        safe = scrub_json_value(self._company.scrubber, payload)
        return safe if isinstance(safe, dict) else payload

    def register(self, app: FastAPI) -> None:
        """Register all Control Plane routes onto `app`."""
        routes: tuple[tuple[str, str, Callable[..., Awaitable[object]], int], ...] = (
            ("GET", "/healthz", self.healthz, 200),
            ("GET", "/api/v1/briefing", self.briefing, 200),
            ("GET", "/api/v1/events", self.events, 200),
            ("POST", "/api/v1/company/init", self.init_company, 201),
            ("GET", "/api/v1/company", self.get_company, 200),
            ("PUT", "/api/v1/company/policy", self.put_policy, 200),
            ("POST", "/api/v1/company/pause", self.pause_company, 200),
            ("POST", "/api/v1/company/resume", self.resume_company, 200),
            ("GET", "/api/v1/workspace/file", self.get_workspace_file, 200),
            ("PUT", "/api/v1/workspace/protected-file", self.put_protected_file, 200),
            ("GET", "/api/v1/agents", self.list_agents, 200),
            ("POST", "/api/v1/agents", self.create_agent, 201),
            ("PATCH", "/api/v1/agents/{agent_id}", self.patch_agent, 200),
            ("GET", "/api/v1/triggers", self.list_triggers, 200),
            ("POST", "/api/v1/triggers", self.create_trigger, 201),
            ("PATCH", "/api/v1/triggers/{trigger_id}", self.patch_trigger, 200),
            ("GET", "/api/v1/tasks", self.list_tasks, 200),
            ("POST", "/api/v1/tasks", self.create_task, 201),
            ("GET", "/api/v1/tasks/{task_id}", self.get_task, 200),
            ("POST", "/api/v1/tasks/{task_id}/steer", self.steer_task, 200),
            ("POST", "/api/v1/tasks/{task_id}/cancel", self.cancel_task, 200),
            ("POST", "/api/v1/tasks/{task_id}/undo", self.undo_task, 200),
            ("GET", "/api/v1/sessions/{session_id}/logs", self.session_logs, 200),
            ("GET", "/api/v1/proposals", self.list_proposals, 200),
            ("POST", "/api/v1/proposals/{proposal_id}/resolve", self.resolve_proposal, 200),
            ("GET", "/api/v1/findings", self.list_findings, 200),
            ("PATCH", "/api/v1/findings/{finding_id}", self.patch_finding, 200),
            ("GET", "/api/v1/secrets", self.list_secrets, 200),
            ("POST", "/api/v1/secrets", self.set_secret, 201),
            ("POST", "/api/v1/secrets/{secret_id}/revoke", self.revoke_secret, 200),
            ("GET", "/api/v1/connectors", self.list_connectors, 200),
            ("POST", "/api/v1/connectors", self.create_connector, 201),
            ("PATCH", "/api/v1/connectors/{connector_id}", self.patch_connector, 200),
            ("GET", "/api/v1/external-actions", self.list_ext_actions, 200),
            ("GET", "/api/v1/audit", self.list_audit, 200),
        )
        for method, path, endpoint, code in routes:
            app.add_api_route(path, endpoint, methods=[method], status_code=code)

    async def healthz(self) -> dict[str, str]:
        return {"status": "ok"}

    async def briefing(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request, default_limit=50)
        return self._scrub(
            build_briefing(
                self._company.db,
                self._company.clock,
                pending_proposals_limit=lim,
                pending_proposals_offset=off,
                recent_merges_limit=lim,
                recent_merges_offset=off,
                open_findings_limit=lim,
                open_findings_offset=off,
            )
        )

    async def events(self, request: Request) -> StreamingResponse:
        entry = self._event_hub.subscribe()
        _, q = entry

        async def _stream() -> AsyncIterator[str]:
            yield "event: connected\ndata: {}\n\n"
            while True:
                if await request.is_disconnected():
                    return
                try:
                    item = await asyncio.wait_for(q.get(), timeout=_SSE_KEEPALIVE_SECONDS)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    return
                ev_type, payload = item
                safe_ev = hc.sanitize_sse_event_name(ev_type, self._company.scrubber)
                safe_pl = scrub_json_value(self._company.scrubber, payload)
                try:
                    data = json.dumps(safe_pl, sort_keys=True, allow_nan=False)
                except TypeError, ValueError:
                    data = '{"error":"unserializable_event"}'
                yield f"event: {safe_ev}\ndata: {data}\n\n"

        return _SseResponse(_stream(), hub=self._event_hub, entry=entry)

    async def init_company(self, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        res = await self._company.init_company(
            name=hc.req_str(body, "name"),
            charter_md=hc.req_str(body, "charter_md"),
            checks_json=hc.opt_str(body, "checks_json"),
            policy=hc.opt_dict(body, "policy"),
        )
        return self._scrub(res)

    async def get_company(self) -> dict[str, object]:
        return self._scrub(self._company.get_company())

    async def put_policy(self, request: Request) -> dict[str, object]:
        return self._scrub(self._company.update_policy(await hc.read_json_obj(request)))

    async def pause_company(self, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request, allow_empty=True)
        return self._scrub(
            await self._company.pause_company(reason=hc.opt_str(body, "reason") or "Founder paused")
        )

    async def resume_company(self) -> dict[str, object]:
        return self._scrub(await self._company.resume_company())

    async def get_workspace_file(self, request: Request) -> dict[str, object]:
        with self._company.db.read_tx() as tx:
            self._company.require_company_row(tx)
        norm = normalize_repo_path(request.query_params.get("path") or "")
        ref = (request.query_params.get("ref") or "main").strip()
        if ref != "main" and not hc.HEX_40_RE.fullmatch(ref):
            raise ValidationError("invalid_ref", "ref must be 'main' or a 40-char lowercase SHA.")
        raw_bytes = await asyncio.to_thread(self._company.git_ws.read_blob_at_ref, ref, norm)
        if len(raw_bytes) > _MAX_WORKSPACE_FILE_BYTES:
            raise ValidationError("file_too_large", "Workspace file exceeds 1 MiB read limit.")
        content = self._company.scrubber.scrub_text(raw_bytes.decode("utf-8", errors="replace"))
        return {"path": norm, "ref": ref, "content": content}

    async def put_protected_file(self, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        raw_content = body.get("content")
        if not isinstance(raw_content, str):
            raise ValidationError("invalid_field", "Field 'content' must be a string.")
        return self._scrub(
            await self._company.edit_protected_file(
                rel_path=hc.req_str(body, "path"),
                content=raw_content,
                message=hc.opt_str(body, "message") or "",
                expected_main_sha=hc.opt_str(body, "expected_main_sha"),
            )
        )

    async def list_agents(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        return self._scrub(self._company.list_agents(limit=lim, offset=off))

    async def create_agent(self, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        budget = hc.opt_int(body, "daily_budget_micros")
        globs = hc.opt_str_list(body, "writable_path_globs")
        return self._scrub(
            self._company.create_agent(
                slug=hc.req_str(body, "slug"),
                name=hc.opt_str(body, "name") or hc.req_str(body, "slug"),
                harness=hc.narrow_harness(hc.req_str(body, "harness").strip()),
                model=hc.req_str(body, "model"),
                role_summary=hc.opt_str(body, "role_summary") or "",
                writable_path_globs=tuple(globs) if globs is not None else (),
                daily_budget_micros=budget if budget is not None else 5_000_000,
            )
        )

    async def patch_agent(self, agent_id: str, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        raw_st = hc.opt_str(body, "status")
        return self._scrub(
            self._company.update_agent(
                agent_id,
                status=hc.narrow_agent_status(raw_st.strip()) if raw_st is not None else None,
                model=hc.opt_str(body, "model"),
                writable_path_globs=hc.opt_str_list(body, "writable_path_globs"),
                daily_budget_micros=hc.opt_int(body, "daily_budget_micros"),
                role_summary=hc.opt_str(body, "role_summary"),
            )
        )

    async def list_triggers(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        with self._company.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT * FROM triggers ORDER BY created_at ASC, trigger_id ASC LIMIT ? OFFSET ?",
                (lim + 1, off),
                limit=lim,
            )
        return self._scrub({"triggers": rows, "truncated": trunc, "limit": lim, "offset": off})

    async def create_trigger(self, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        tpl = hc.opt_dict(body, "task_template")
        if tpl is None:
            raise ValidationError("invalid_trigger", "task_template must be a JSON object.")
        raw_mode = tpl.get("mode", "standard")
        if not isinstance(raw_mode, str) or raw_mode not in _VALID_TRIGGER_MODES:
            raise ValidationError(
                "invalid_trigger", "task_template.mode must be 'standard' or 'blind_research'."
            )
        raw_prio = tpl.get("priority", 3)
        if isinstance(raw_prio, bool) or not isinstance(raw_prio, int) or raw_prio not in {1, 2, 3}:
            raise ValidationError("invalid_trigger", "task_template.priority must be 1, 2, or 3.")
        if "instructions" in tpl and not isinstance(tpl["instructions"], str):
            raise ValidationError("invalid_trigger", "task_template.instructions must be string.")
        return self._scrub(
            self._company.create_trigger(
                agent_id=hc.req_str(body, "agent_id"),
                kind=hc.narrow_trigger_kind(hc.req_str(body, "kind").strip()),
                schedule_expr=hc.req_str(body, "schedule_expr"),
                task_template=tpl,
                next_fire_at=hc.req_str(body, "next_fire_at"),
                precheck_cmd=hc.opt_str_list(body, "precheck_cmd"),
            )
        )

    async def patch_trigger(self, trigger_id: str, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        extra = set(body) - _TRIGGER_PATCH_KEYS
        if extra:
            raise ValidationError("invalid_patch", f"Unsupported trigger fields: {sorted(extra)}")
        enabled = hc.opt_bool(body, "enabled")
        reset_fail = hc.opt_bool(body, "reset_failures") or False
        if enabled is None and not reset_fail:
            raise ValidationError("invalid_patch", "Provide 'enabled' or 'reset_failures'.")
        now_dt = self._company.clock.now_utc()
        now = format_utc(now_dt)
        with self._company.db.write_tx() as tx:
            comp = self._company.require_company_row(tx)
            policy = policy_from_mapping(json.loads(str(comp["policy_json"])))
            row = tx.fetchone("SELECT * FROM triggers WHERE trigger_id = ?", (trigger_id,))
            if row is None:
                raise NotFoundError("trigger_not_found", f"Trigger not found: {trigger_id}")
            was_en = int(str(row["enabled"])) == 1
            new_en = (1 if enabled else 0) if enabled is not None else int(str(row["enabled"]))
            raw_next = row["next_fire_at"]
            next_fire: str | None = str(raw_next) if raw_next is not None else None
            if not was_en and new_en == 1:
                ag = tx.fetchone(
                    "SELECT status FROM agents WHERE agent_id = ?", (str(row["agent_id"]),)
                )
                if ag is None or str(ag["status"]) != "active":
                    raise ConflictError(
                        "agent_not_active", "Cannot enable trigger for inactive agent."
                    )
                cnt = tx.fetchone(
                    "SELECT COUNT(*) AS c FROM triggers WHERE agent_id = ? AND enabled = 1",
                    (str(row["agent_id"]),),
                )
                if cnt is not None and int(str(cnt["c"])) >= policy.max_triggers_per_agent:
                    raise ConflictError("trigger_limit_reached", "Agent trigger limit reached.")
                if str(row["kind"]) == "timer":
                    if next_fire is None or parse_utc(next_fire) <= now_dt:
                        raise ConflictError("trigger_expired", "Cannot re-enable expired timer.")
                elif next_fire is None or parse_utc(next_fire) <= now_dt:
                    next_fire = format_utc(
                        tr.compute_next_cron_utc(str(row["schedule_expr"]), now_dt)
                    )
            new_fails = 0 if reset_fail else int(str(row["consecutive_failures"]))
            tx.execute(
                "UPDATE triggers SET enabled = ?, consecutive_failures = ?, next_fire_at = ?, "
                "updated_at = ? WHERE trigger_id = ?",
                (new_en, new_fails, next_fire, now, trigger_id),
            )
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="trigger.updated",
                resource_type="trigger",
                resource_id=trigger_id,
                detail={"enabled": bool(new_en), "consecutive_failures": new_fails},
            )
            updated = tx.fetchone("SELECT * FROM triggers WHERE trigger_id = ?", (trigger_id,))
        return self._scrub(dict(updated) if updated is not None else {"trigger_id": trigger_id})

    async def list_tasks(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        st, ag = request.query_params.get("status"), request.query_params.get("agent_id")
        clauses: list[str] = []
        params: list[object] = []
        if st:
            clauses.append("status = ?")
            params.append(st)
        if ag:
            clauses.append("agent_id = ?")
            params.append(ag)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.extend((lim + 1, off))
        with self._company.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                f"SELECT * FROM tasks {where}ORDER BY priority ASC, created_at DESC, task_id ASC "
                "LIMIT ? OFFSET ?",
                tuple(params),
                limit=lim,
            )
        return self._scrub({"tasks": rows, "truncated": trunc, "limit": lim, "offset": off})

    async def _validate_task_sha(self, mode: str, raw_sha: str | None) -> str | None:
        if mode != "review":
            if raw_sha is not None:
                raise ValidationError(
                    "unexpected_target_sha", "target_sha is only valid for review tasks."
                )
            return None
        if raw_sha is None or not hc.HEX_40_ANY_RE.fullmatch(raw_sha.strip()):
            raise ValidationError(
                "invalid_target_sha", "review task requires a 40-char hex target_sha."
            )
        norm = raw_sha.strip().lower()
        try:
            await asyncio.to_thread(self._company.git_ws.list_changed_paths, norm, norm)
        except SourdoughError as exc:
            raise NotFoundError("commit_not_found", f"Review target_sha not found: {norm}") from exc
        return norm

    async def create_task(self, request: Request) -> dict[str, object]:
        with self._company.db.read_tx() as tx:
            self._company.require_company_row(tx)
        body = await hc.read_json_obj(request)
        raw_aid, raw_slug = hc.opt_str(body, "agent_id"), hc.opt_str(body, "agent_slug")
        agent_ref = raw_aid.strip() if raw_aid is not None else ""
        agent_slug = raw_slug.strip() if raw_slug is not None else ""
        if not agent_ref and not agent_slug:
            raise ValidationError("invalid_task", "Provide non-empty 'agent_id' or 'agent_slug'.")
        if agent_ref and agent_slug:
            raise ValidationError("invalid_task", "Provide only one of 'agent_id' or 'agent_slug'.")
        raw_mode = hc.opt_str(body, "mode")
        mode = hc.narrow_task_mode(raw_mode.strip() if raw_mode is not None else "standard")
        norm_sha = await self._validate_task_sha(mode, hc.opt_str(body, "target_sha"))
        prio = hc.opt_int(body, "priority")
        eff_prio = 2 if prio is None else prio
        if eff_prio not in {1, 2, 3}:
            raise ValidationError("invalid_priority", "priority must be 1, 2, or 3.")
        title = self._company.scrubber.scrub_text(hc.req_str(body, "title").strip())
        instr = self._company.scrubber.scrub_text(hc.req_str(body, "instructions").strip())
        base_sha: str | None = (
            None
            if mode == "blind_research"
            else await asyncio.to_thread(self._company.git_ws.main_sha)
        )
        task_id, now = self._company.ids.new_id("task"), now_utc_str(self._company.clock)
        with self._company.db.write_tx() as tx:
            self._company.require_company_row(tx)
            ag = (
                tx.fetchone("SELECT agent_id, status FROM agents WHERE agent_id = ?", (agent_ref,))
                if agent_ref
                else tx.fetchone(
                    "SELECT agent_id, status FROM agents WHERE slug = ?", (agent_slug,)
                )
            )
            if ag is None:
                raise NotFoundError("agent_not_found", "Target agent not found.")
            if ag["status"] != "active":
                raise ConflictError("agent_not_active", "Target agent is not active.")
            aid = str(ag["agent_id"])
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                "instructions, target_sha, base_sha, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, 'queued', ?, ?)",
                (task_id, aid, mode, eff_prio, title, instr, norm_sha, base_sha, now, now),
            )
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="task.created",
                resource_type="task",
                resource_id=task_id,
                detail={"agent_id": aid, "mode": mode, "priority": eff_prio},
            )
            created = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        self._company.emit_event("task.created", {"task_id": task_id, "agent_id": aid})
        return self._scrub(dict(created) if created is not None else {"task_id": task_id})

    async def get_task(self, task_id: str) -> dict[str, object]:
        with self._company.db.read_tx() as tx:
            task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
            if task is None:
                raise NotFoundError("task_not_found", f"Task not found: {task_id}")
            sessions, s_tr = tx.fetch_bounded(
                "SELECT * FROM sessions WHERE task_id = ? ORDER BY started_at DESC, session_id ASC",
                (task_id,),
                limit=50,
            )
            props, p_tr = tx.fetch_bounded(
                "SELECT * FROM proposals WHERE task_id = ? "
                "ORDER BY created_at DESC, proposal_id ASC",
                (task_id,),
                limit=50,
            )
            findings, f_tr = tx.fetch_bounded(
                "SELECT * FROM findings WHERE task_id = ? ORDER BY created_at DESC, finding_id ASC",
                (task_id,),
                limit=50,
            )
        return self._scrub(
            {
                "task": task,
                "sessions": sessions,
                "proposals": props,
                "findings": findings,
                "truncated": {"sessions": s_tr, "proposals": p_tr, "findings": f_tr},
            }
        )

    async def steer_task(self, task_id: str, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        note = hc.req_str(body, "note").strip()
        with self._company.db.write_tx() as tx:
            row = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (task_id,))
            if row is None:
                raise NotFoundError("task_not_found", f"Task not found: {task_id}")
            if str(row["status"]) in _TERMINAL_TASK_STATUSES:
                raise ConflictError(
                    "task_terminal", f"Cannot steer terminal task ({row['status']})."
                )
            seq = self._company.append_task_update(tx, task_id=task_id, source="founder", text=note)
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="task.steered",
                resource_type="task",
                resource_id=task_id,
                detail={"seq": seq},
            )
        self._company.emit_event("task.steered", {"task_id": task_id, "latest_update_seq": seq})
        return {"task_id": task_id, "latest_update_seq": seq}

    async def cancel_task(self, task_id: str) -> dict[str, object]:
        now = now_utc_str(self._company.clock)
        async with self._company.workspace_git_lock:
            with self._company.db.write_tx() as tx:
                comp = self._company.require_company_row(tx)
                task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
                if task is None:
                    raise NotFoundError("task_not_found", f"Task not found: {task_id}")
                if str(task["status"]) in _TERMINAL_TASK_STATUSES:
                    raise ConflictError(
                        "task_terminal", f"Task already terminal ({task['status']})."
                    )
                has_pend_prop = tx.fetchone(
                    "SELECT 1 FROM proposals WHERE task_id = ? AND fulfillment_status = 'pending'",
                    (task_id,),
                )
                has_exec_ext = tx.fetchone(
                    "SELECT 1 FROM external_actions WHERE task_id = ? AND status = 'executing'",
                    (task_id,),
                )
                if task["pending_merge_id"] is not None or has_pend_prop or has_exec_ext:
                    raise ConflictError(
                        "task_has_inflight_work",
                        "Cannot cancel task with in-flight merge, fulfillment, or outbound call.",
                    )
                tx.execute(
                    "UPDATE tasks SET status = 'cancelled', completed_at = ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (now, now, task_id),
                )
                tx.execute(
                    "UPDATE proposals SET status = 'superseded', resolved_at = ? "
                    "WHERE task_id = ? AND status = 'pending' AND NOT EXISTS ("
                    "  SELECT 1 FROM external_actions ea "
                    "  WHERE ea.external_action_id = proposals.external_action_id "
                    "  AND ea.status = 'unknown'"
                    ")",
                    (now, task_id),
                )
                cursor = ""
                while True:
                    held_rows, trunc = tx.fetch_bounded(
                        "SELECT external_action_id, amount_micros, budget_window_key, "
                        "budget_reserved FROM external_actions "
                        "WHERE task_id = ? AND status = 'held' AND external_action_id > ? "
                        "ORDER BY external_action_id ASC",
                        (task_id, cursor),
                        limit=200,
                    )
                    for ea in held_rows:
                        cursor = str(ea["external_action_id"])
                        if int(str(ea["budget_reserved"])) == 1 and ea["amount_micros"] is not None:
                            ob.release_financial_window(
                                tx,
                                company_id=str(comp["company_id"]),
                                month_key=str(ea["budget_window_key"] or ""),
                                amount_micros=int(str(ea["amount_micros"])),
                                now=now,
                            )
                        tx.execute(
                            "UPDATE external_actions SET status = 'cancelled', "
                            "budget_reserved = 0, updated_at = ? WHERE external_action_id = ?",
                            (now, cursor),
                        )
                    if not held_rows or not trunc:
                        break
                tr.notify_parent_on_child_terminal_tx(
                    self._company, tx, child_row=task, outcome_text="cancelled", now=now
                )
                self._company.record_audit(
                    tx,
                    actor_type="founder",
                    actor_id="founder",
                    event_type="task.cancelled",
                    resource_type="task",
                    resource_id=task_id,
                    detail={},
                )
        await self._scheduler.cancel_task_sessions(task_id, reason="cancel")
        with self._company.db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET status = 'cancelled', finished_at = COALESCE(finished_at, ?) "
                "WHERE task_id = ? AND status = 'running'",
                (now_utc_str(self._company.clock), task_id),
            )
            updated = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        self._company.emit_event("task.cancelled", {"task_id": task_id})
        return self._scrub(dict(updated) if updated is not None else {"task_id": task_id})

    async def undo_task(self, task_id: str, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request, allow_empty=True)
        reason = hc.opt_str(body, "reason") or "Founder requested 1-click Undo"
        return self._scrub(await self._merge_gate.undo_task_merge(task_id=task_id, reason=reason))

    async def session_logs(self, session_id: str, request: Request) -> dict[str, object]:
        raw_off, raw_lim = request.query_params.get("offset"), request.query_params.get("limit")
        try:
            off = int(raw_off) if raw_off is not None else 0
            lim = int(raw_lim) if raw_lim is not None else 65536
        except ValueError as exc:
            raise ValidationError(
                "invalid_log_range", "offset and limit must be integers."
            ) from exc
        return await asyncio.to_thread(
            hc.read_session_log_bounded, self._company, session_id=session_id, offset=off, limit=lim
        )

    async def list_proposals(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        st = request.query_params.get("status") or None
        return self._scrub(self._proposals.list_proposals(status=st, limit=lim, offset=off))

    async def resolve_proposal(self, proposal_id: str, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        note = hc.opt_str(body, "resolution_note")
        if note is None:
            note = hc.opt_str(body, "note") or ""
        return self._scrub(
            await self._proposals.resolve_proposal(
                proposal_id=proposal_id,
                action=hc.narrow_resolve_action(hc.req_str(body, "action").strip()),
                expected_payload_sha256=hc.req_str(body, "expected_payload_sha256").strip(),
                resolution_note=note,
                reconcile_outcome=hc.narrow_reconcile_outcome(
                    hc.opt_str(body, "reconcile_outcome")
                ),
            )
        )

    async def list_findings(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        st = request.query_params.get("status")
        where = "WHERE status = ? " if st else ""
        params: tuple[object, ...] = (st, lim + 1, off) if st else (lim + 1, off)
        with self._company.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                f"SELECT * FROM findings {where}ORDER BY created_at DESC, finding_id ASC "
                "LIMIT ? OFFSET ?",
                params,
                limit=lim,
            )
        return self._scrub({"findings": rows, "truncated": trunc, "limit": lim, "offset": off})

    async def patch_finding(self, finding_id: str, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        return self._scrub(
            self._company.update_finding_status(
                finding_id, hc.narrow_finding_status(hc.req_str(body, "status").strip())
            )
        )

    async def list_secrets(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        with self._company.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT secret_id, slug, scope, version, status, created_at, rotated_at, "
                "revoked_at FROM secrets ORDER BY slug ASC, secret_id ASC LIMIT ? OFFSET ?",
                (lim + 1, off),
                limit=lim,
            )
        return self._scrub({"secrets": rows, "truncated": trunc, "limit": lim, "offset": off})

    async def set_secret(self, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        raw_val = body.get("plaintext")
        if not isinstance(raw_val, str):
            raise ValidationError("invalid_secret", "Field 'plaintext' must be a string.")
        return self._scrub(
            self._company.set_secret(
                slug=hc.req_str(body, "slug"),
                scope=hc.narrow_secret_scope(hc.req_str(body, "scope").strip()),
                plaintext=raw_val,
            )
        )

    async def revoke_secret(self, secret_id: str) -> dict[str, object]:
        return self._scrub(self._company.revoke_secret(secret_id))

    async def list_connectors(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        with self._company.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT * FROM connectors ORDER BY slug ASC, connector_id ASC LIMIT ? OFFSET ?",
                (lim + 1, off),
                limit=lim,
            )
        return self._scrub({"connectors": rows, "truncated": trunc, "limit": lim, "offset": off})

    async def create_connector(self, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        hosts = hc.opt_str_list(body, "allowed_hosts")
        if not hosts:
            raise ValidationError("invalid_connector", "allowed_hosts must be a non-empty list.")
        raw_rules = body.get("operation_rules", [])
        if not isinstance(raw_rules, list) or not all(isinstance(r, dict) for r in raw_rules):
            raise ValidationError("invalid_connector", "operation_rules must be a list of objects.")
        raw_kind = hc.opt_str(body, "kind")
        methods = hc.opt_str_list(body, "allowed_methods")
        paths = hc.opt_str_list(body, "allowed_paths")
        tools = hc.opt_str_list(body, "allowed_tools")
        return self._scrub(
            self._company.create_connector(
                slug=hc.req_str(body, "slug"),
                kind=hc.narrow_connector_kind(raw_kind.strip() if raw_kind is not None else "http"),
                base_url=hc.req_str(body, "base_url"),
                allowed_hosts=hosts,
                allowed_methods=methods if methods is not None else ("GET", "POST"),
                allowed_paths=paths if paths is not None else ("/",),
                allowed_tools=tools if tools is not None else (),
                operation_rules=raw_rules,
                secret_id=hc.opt_str(body, "secret_id"),
                auth_injection=hc.opt_dict(body, "auth_injection"),
            )
        )

    async def patch_connector(self, connector_id: str, request: Request) -> dict[str, object]:
        body = await hc.read_json_obj(request)
        extra = set(body) - _CONNECTOR_PATCH_KEYS
        if extra:
            raise ValidationError("invalid_patch", f"Unsupported connector fields: {sorted(extra)}")
        enabled = hc.opt_bool(body, "enabled")
        if enabled is None:
            raise ValidationError("invalid_patch", "Field 'enabled' boolean is required.")
        now = now_utc_str(self._company.clock)
        with self._company.db.write_tx() as tx:
            cur = tx.execute(
                "UPDATE connectors SET enabled = ?, updated_at = ? WHERE connector_id = ?",
                (1 if enabled else 0, now, connector_id),
            )
            if cur.rowcount != 1:
                raise NotFoundError("connector_not_found", f"Connector not found: {connector_id}")
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="connector.updated",
                resource_type="connector",
                resource_id=connector_id,
                detail={"enabled": enabled},
            )
            row = tx.fetchone("SELECT * FROM connectors WHERE connector_id = ?", (connector_id,))
        return self._scrub(dict(row) if row is not None else {"connector_id": connector_id})

    async def list_ext_actions(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        st, tid = request.query_params.get("status"), request.query_params.get("task_id")
        clauses: list[str] = []
        params: list[object] = []
        if st:
            clauses.append("status = ?")
            params.append(st)
        if tid:
            clauses.append("task_id = ?")
            params.append(tid)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.extend((lim + 1, off))
        with self._company.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                f"SELECT * FROM external_actions {where}"
                "ORDER BY created_at DESC, external_action_id ASC LIMIT ? OFFSET ?",
                tuple(params),
                limit=lim,
            )
        return self._scrub(
            {"external_actions": rows, "truncated": trunc, "limit": lim, "offset": off}
        )

    async def list_audit(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        with self._company.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT * FROM audit_log ORDER BY occurred_at DESC, audit_id DESC LIMIT ? OFFSET ?",
                (lim + 1, off),
                limit=lim,
            )
        return self._scrub({"audit": rows, "truncated": trunc, "limit": lim, "offset": off})


def build_control_plane_app(
    *,
    company: CompanyService,
    merge_gate: MergeGate,
    proposals: ProposalService,
    scheduler: Scheduler,
    host_token: str,
    event_hub: hc.EventHub,
) -> FastAPI:
    """Build loopback-only Control Plane FastAPI app serving `/healthz` and `/api/v1/*`."""
    if (
        not host_token
        or len(host_token) < 32
        or not host_token.isascii()
        or any(c.isspace() for c in host_token)
    ):
        raise ValidationError(
            "invalid_host_token", "host_token must be >= 32 whitespace-free ASCII chars."
        )
    company.scrubber.register(host_token)
    app = FastAPI(title="Sourdough Control Plane", docs_url=None, redoc_url=None, openapi_url=None)
    hc.install_canonical_error_handlers(app, company.scrubber)

    @app.middleware("http")
    async def _security_gate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        hosts = request.headers.getlist("host")
        if len(hosts) != 1 or not hc.is_loopback_host(hosts[0]):
            return hc.scrubbed_error_response(
                ForbiddenError("forbidden_host", "Control Plane accepts single loopback Host."),
                company.scrubber,
            )
        origins = request.headers.getlist("origin")
        if len(origins) > 1 or (origins and not hc.is_loopback_origin(origins[0])):
            return hc.scrubbed_error_response(
                ForbiddenError("forbidden_origin", "Non-loopback or duplicate Origin rejected."),
                company.scrubber,
            )
        if not (request.method == "GET" and request.url.path == "/healthz"):
            auths = request.headers.getlist("authorization")
            if len(auths) != 1:
                return hc.scrubbed_error_response(
                    AuthError("missing_auth", "Single Authorization Bearer header required."),
                    company.scrubber,
                )
            try:
                tok = hc.extract_bearer_token(auths[0])
            except SourdoughError as exc:
                return hc.scrubbed_error_response(exc, company.scrubber)
            if not hmac.compare_digest(tok.encode("utf-8"), host_token.encode("utf-8")):
                return hc.scrubbed_error_response(
                    AuthError("invalid_host_token", "Invalid host bearer token."),
                    company.scrubber,
                )
        resp = await call_next(request)
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        return resp

    _ControlApi(
        company=company,
        merge_gate=merge_gate,
        proposals=proposals,
        scheduler=scheduler,
        event_hub=event_hub,
    ).register(app)
    return app


__all__ = ("build_control_plane_app",)

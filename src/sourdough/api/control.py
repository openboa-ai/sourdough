"""L3 Control Plane HTTP & SSE API (`127.0.0.1` loopback, `host.token`, `/api/v1/*`)."""

from __future__ import annotations

import asyncio
import hmac
import json
from typing import TYPE_CHECKING, Final

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from starlette.datastructures import Headers, MutableHeaders

from sourdough.api import common as hc
from sourdough.api import schemas
from sourdough.company import tasks as tk
from sourdough.company import triggers as tr
from sourdough.company.briefing import build_briefing
from sourdough.company.company import UNSET_CONNECTORS
from sourdough.company.connectors import UNSET_RATE_LIMIT
from sourdough.company.validators import scrub_json_value
from sourdough.domain.errors import AuthError, ForbiddenError, SourdoughError, ValidationError
from sourdough.domain.policy import normalize_repo_path

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from sourdough.company.company import CompanyService
    from sourdough.company.connectors import ConnectorRegistry
    from sourdough.company.merge_gate import MergeGate
    from sourdough.company.proposals import ProposalService
    from sourdough.company.scheduler import Scheduler
    from sourdough.platform.secrets import SecretScrubber

_MAX_WORKSPACE_FILE_BYTES: Final[int] = 1024 * 1024
_SSE_KEEPALIVE_SECONDS: Final[float] = 15.0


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
    """Thin L3 HTTP router binding all 35 Control Plane endpoints strictly to L2 services."""

    def __init__(
        self,
        *,
        company: CompanyService,
        connectors: ConnectorRegistry,
        merge_gate: MergeGate,
        proposals: ProposalService,
        scheduler: Scheduler,
        event_hub: hc.EventHub,
    ) -> None:
        self._company = company
        self._connectors = connectors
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
        req = await hc.read_model(request, schemas.InitCompanyRequest)
        return self._scrub(
            await self._company.init_company(
                name=req.name,
                charter_md=req.charter_md,
                checks_json=req.checks_json,
                policy=req.policy,
            )
        )

    async def get_company(self) -> dict[str, object]:
        return self._scrub(self._company.get_company())

    async def put_policy(self, request: Request) -> dict[str, object]:
        return self._scrub(self._company.update_policy(await hc.read_json_obj(request)))

    async def pause_company(self, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.PauseCompanyRequest, allow_empty=True)
        return self._scrub(await self._company.pause_company(reason=req.reason or "Founder paused"))

    async def resume_company(self) -> dict[str, object]:
        return self._scrub(await self._company.resume_company())

    async def get_workspace_file(self, request: Request) -> dict[str, object]:
        self._company.get_company()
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
        req = await hc.read_model(request, schemas.PutProtectedFileRequest)
        return self._scrub(
            await self._company.edit_protected_file(
                rel_path=req.path,
                content=req.content,
                message=req.message or "",
                expected_main_sha=req.expected_main_sha,
            )
        )

    async def list_agents(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        return self._scrub(self._company.list_agents(limit=lim, offset=off))

    async def create_agent(self, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.CreateAgentRequest)
        return self._scrub(
            self._company.create_agent(
                slug=req.slug,
                name=req.name or req.slug,
                harness=req.harness,
                model=req.model,
                role_summary=req.role_summary or "",
                writable_path_globs=(
                    tuple(req.writable_path_globs) if req.writable_path_globs is not None else ()
                ),
                allowed_connectors=req.allowed_connectors,
                daily_budget_micros=(
                    req.daily_budget_micros if req.daily_budget_micros is not None else 5_000_000
                ),
            )
        )

    async def patch_agent(self, agent_id: str, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.PatchAgentRequest)
        return self._scrub(
            self._company.update_agent(
                agent_id,
                status=req.status,
                model=req.model,
                writable_path_globs=req.writable_path_globs,
                allowed_connectors=(
                    req.allowed_connectors
                    if "allowed_connectors" in req.model_fields_set
                    else UNSET_CONNECTORS
                ),
                daily_budget_micros=req.daily_budget_micros,
                role_summary=req.role_summary,
            )
        )

    async def list_triggers(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        return self._scrub(tr.list_triggers(self._company, limit=lim, offset=off))

    async def create_trigger(self, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.CreateTriggerRequest)
        return self._scrub(
            tr.create_trigger(
                self._company,
                agent_id=req.agent_id,
                kind=req.kind,
                schedule_expr=req.schedule_expr,
                task_template=req.task_template.model_dump(exclude_none=True),
                next_fire_at=req.next_fire_at,
                precheck_cmd=req.precheck_cmd,
            )
        )

    async def patch_trigger(self, trigger_id: str, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.PatchTriggerRequest)
        return self._scrub(
            tr.patch_trigger(
                self._company,
                trigger_id=trigger_id,
                enabled=req.enabled,
                reset_failures=bool(req.reset_failures),
            )
        )

    async def list_tasks(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        return self._scrub(
            tk.list_tasks(
                self._company,
                status=request.query_params.get("status") or None,
                agent_id=request.query_params.get("agent_id") or None,
                limit=lim,
                offset=off,
            )
        )

    async def create_task(self, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.CreateTaskRequest)
        return self._scrub(
            await tk.create_task(
                self._company,
                agent_id=req.agent_id,
                agent_slug=req.agent_slug,
                mode=req.mode if req.mode is not None else "standard",
                target_sha=req.target_sha,
                priority=req.priority if req.priority is not None else 2,
                title=req.title,
                instructions=req.instructions,
                claim_key=req.claim_key,
                owned_paths=req.owned_paths,
            )
        )

    async def get_task(self, task_id: str) -> dict[str, object]:
        return self._scrub(tk.get_task_detail(self._company, task_id))

    async def steer_task(self, task_id: str, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.SteerTaskRequest)
        return tk.steer_task(self._company, task_id=task_id, note=req.note)

    async def cancel_task(self, task_id: str) -> dict[str, object]:
        return self._scrub(
            await tk.cancel_task(
                self._company,
                task_id=task_id,
                cancel_sessions=lambda tid: self._scheduler.cancel_task_sessions(
                    tid, reason="cancel"
                ),
            )
        )

    async def undo_task(self, task_id: str, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.UndoTaskRequest, allow_empty=True)
        return self._scrub(
            await self._merge_gate.undo_task_merge(
                task_id=task_id, reason=req.reason or "Founder requested 1-click Undo"
            )
        )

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
        req = await hc.read_model(request, schemas.ResolveProposalRequest)
        return self._scrub(
            await self._proposals.resolve_proposal(
                proposal_id=proposal_id,
                action=req.action,
                expected_payload_sha256=req.expected_payload_sha256.strip(),
                resolution_note=req.resolution_note or "",
                reconcile_outcome=req.reconcile_outcome,
            )
        )

    async def list_findings(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        st = request.query_params.get("status") or None
        return self._scrub(self._company.list_findings(status=st, limit=lim, offset=off))

    async def patch_finding(self, finding_id: str, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.PatchFindingRequest)
        return self._scrub(self._company.update_finding_status(finding_id, req.status))

    async def list_secrets(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        return self._scrub(self._connectors.list_secrets(limit=lim, offset=off))

    async def set_secret(self, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.SetSecretRequest)
        return self._scrub(
            self._connectors.set_secret(slug=req.slug, scope=req.scope, plaintext=req.plaintext)
        )

    async def revoke_secret(self, secret_id: str) -> dict[str, object]:
        return self._scrub(self._connectors.revoke_secret(secret_id))

    async def list_connectors(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        return self._scrub(self._connectors.list_connectors(limit=lim, offset=off))

    async def create_connector(self, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.CreateConnectorRequest)
        return self._scrub(
            self._connectors.create_connector(
                slug=req.slug,
                kind=req.kind if req.kind is not None else "http",
                base_url=req.base_url,
                allowed_hosts=req.allowed_hosts,
                allowed_methods=(
                    req.allowed_methods if req.allowed_methods is not None else ("GET", "POST")
                ),
                allowed_paths=req.allowed_paths if req.allowed_paths is not None else ("/",),
                allowed_tools=req.allowed_tools if req.allowed_tools is not None else (),
                operation_rules=req.operation_rules if req.operation_rules is not None else (),
                rate_limit_policy=req.rate_limit_policy,
                secret_id=req.secret_id,
                auth_injection=req.auth_injection,
            )
        )

    async def patch_connector(self, connector_id: str, request: Request) -> dict[str, object]:
        req = await hc.read_model(request, schemas.PatchConnectorRequest)
        return self._scrub(
            self._connectors.patch_connector(
                connector_id,
                enabled=req.enabled,
                rate_limit_policy=(
                    req.rate_limit_policy
                    if "rate_limit_policy" in req.model_fields_set
                    else UNSET_RATE_LIMIT
                ),
            )
        )

    async def list_ext_actions(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        st = request.query_params.get("status") or None
        tid = request.query_params.get("task_id") or None
        return self._scrub(
            self._proposals.list_external_actions(status=st, task_id=tid, limit=lim, offset=off)
        )

    async def list_audit(self, request: Request) -> dict[str, object]:
        lim, off = hc.parse_pagination(request)
        return self._scrub(self._company.list_audit(limit=lim, offset=off))


class _ControlSecurityMiddleware:
    """Pure ASGI Control Plane loopback/Origin/Bearer gate preserving live SSE disconnects."""

    def __init__(self, app: ASGIApp, *, host_token: str, scrubber: SecretScrubber) -> None:
        self._app = app
        self._host_token = host_token
        self._scrubber = scrubber

    def _validate_request(self, scope: Scope) -> SourdoughError | None:
        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        if len(hosts) != 1 or not hc.is_loopback_host(hosts[0]):
            return ForbiddenError("forbidden_host", "Control Plane accepts single loopback Host.")
        origins = headers.getlist("origin")
        if len(origins) > 1 or (origins and not hc.is_loopback_origin(origins[0])):
            return ForbiddenError("forbidden_origin", "Non-loopback or duplicate Origin rejected.")
        if scope.get("method") == "GET" and scope.get("path") == "/healthz":
            return None
        auths = headers.getlist("authorization")
        if len(auths) != 1:
            return AuthError("missing_auth", "Single Authorization Bearer header required.")
        try:
            tok = hc.extract_bearer_token(auths[0])
        except SourdoughError as exc:
            return exc
        if not hmac.compare_digest(tok.encode("utf-8"), self._host_token.encode("utf-8")):
            return AuthError("invalid_host_token", "Invalid host bearer token.")
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        err = self._validate_request(scope)
        if err is not None:
            resp = hc.scrubbed_error_response(err, self._scrubber)
            await resp(scope, receive, send)
            return

        async def _send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("Cache-Control", "no-store")
                headers.setdefault("X-Content-Type-Options", "nosniff")
            await send(message)

        await self._app(scope, receive, _send)


def build_control_plane_app(
    *,
    company: CompanyService,
    connectors: ConnectorRegistry,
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
    app.add_middleware(_ControlSecurityMiddleware, host_token=host_token, scrubber=company.scrubber)

    _ControlApi(
        company=company,
        connectors=connectors,
        merge_gate=merge_gate,
        proposals=proposals,
        scheduler=scheduler,
        event_hub=event_hub,
    ).register(app)
    return app


__all__ = ("build_control_plane_app",)

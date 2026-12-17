"""Control Plane operational routes: Work, Runs, Changesets, Proposals, Findings, External."""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from pydantic import ValidationError as PydanticValidationError

from sourdough.api.schemas import (
    CancelWorkRequest,
    CreateConnectorRequest,
    CreateWorkRequest,
    IngestSignalRequest,
    ResolveProposalRequest,
    SteerWorkRequest,
    UndoChangesetRequest,
    UpdateConnectorRequest,
    UpdateFindingRequest,
    UpsertSecretRequest,
)
from sourdough.company.company import list_audit_entries
from sourdough.company.outbound import (
    create_connector,
    list_connectors,
    list_external_actions,
    list_secrets,
    revoke_secret,
    update_connector,
    upsert_secret,
)
from sourdough.company.proposals import list_proposals, resolve_proposal
from sourdough.company.signals import (
    ingest_external_signal,
    list_signals,
    verify_raw_signal_signature,
)
from sourdough.company.verification_gate import list_changesets, undo_changeset
from sourdough.company.work import (
    cancel_work_cascade,
    create_work,
    get_work_detail,
    list_findings,
    list_work,
    read_run_logs,
    steer_work,
    update_finding_status,
)
from sourdough.domain.errors import ValidationError

if TYPE_CHECKING:
    from sourdough.company.runtime import CompanyRuntime


def to_json_dict(obj: object) -> object:
    """Convert frozen domain dataclasses and tuples into JSON-serializable structures."""
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if isinstance(obj, tuple):
        return [to_json_dict(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): to_json_dict(v) for k, v in obj.items()}
    return obj


def _register_work_routes(router: APIRouter, rt: CompanyRuntime) -> None:
    @router.get("/work")
    def _list_work(status: str | None = None, limit: int = 200) -> dict[str, object]:
        return {"items": to_json_dict(list_work(rt, status=status, limit=limit))}

    @router.post("/work", status_code=201)
    def _create_work(body: CreateWorkRequest) -> object:
        rec = create_work(
            rt,
            title=body.title,
            instructions=body.instructions,
            origin="founder",
            trust_level="founder",
            mode=body.mode,
            agent_id=body.agent_id,
            agent_slug=body.agent_slug,
            workspace_id=body.workspace_id,
            workspace_slug=body.workspace_slug,
            partition_key=body.partition_key,
            priority=body.priority,
            available_at=body.available_at,
            claim_key=body.claim_key,
            owned_paths=tuple(body.owned_paths),
            depends_on=tuple(body.depends_on),
            max_tree_cost_micros=body.max_tree_cost_micros,
        )
        return to_json_dict(rec)

    @router.get("/work/{work_id}")
    def _get_work(work_id: str) -> object:
        return to_json_dict(get_work_detail(rt, work_id))

    @router.post("/work/{work_id}/steer")
    def _steer_work(work_id: str, body: SteerWorkRequest) -> object:
        return to_json_dict(steer_work(rt, work_id=work_id, note=body.note))

    @router.post("/work/{work_id}/cancel")
    async def _cancel_work(work_id: str, body: CancelWorkRequest) -> dict[str, object]:
        rec, cancelled = await cancel_work_cascade(rt, work_id=work_id, reason=body.reason)
        return {"work": to_json_dict(rec), "cancelled_work_ids": list(cancelled)}

    @router.get("/runs/{run_id}/logs")
    def _run_logs(run_id: str) -> dict[str, object]:
        return read_run_logs(rt, run_id)

    @router.get("/changesets")
    def _list_changesets(limit: int = 100) -> dict[str, object]:
        return {"items": to_json_dict(list_changesets(rt, limit=limit))}

    @router.post("/changesets/{changeset_id}/undo")
    async def _undo_changeset(changeset_id: str, body: UndoChangesetRequest) -> dict[str, object]:
        rec, already = await undo_changeset(rt, changeset_id=changeset_id, reason=body.reason)
        return {"changeset": to_json_dict(rec), "already_reverted": already}


def _register_governance_routes(router: APIRouter, rt: CompanyRuntime) -> None:
    @router.get("/proposals")
    def _list_proposals(status: str | None = None, limit: int = 100) -> dict[str, object]:
        return {"items": to_json_dict(list_proposals(rt, status=status, limit=limit))}

    @router.post("/proposals/{proposal_id}/resolve")
    async def _resolve_proposal(proposal_id: str, body: ResolveProposalRequest) -> object:
        rec = await resolve_proposal(
            rt,
            proposal_id=proposal_id,
            action=body.action,
            expected_payload_sha256=body.expected_payload_sha256,
            resolution_note=body.resolution_note,
            reconcile_outcome=body.reconcile_outcome,
        )
        return to_json_dict(rec)

    @router.get("/findings")
    def _list_findings(status: str | None = None, limit: int = 100) -> dict[str, object]:
        return {"items": to_json_dict(list_findings(rt, status=status, limit=limit))}

    @router.patch("/findings/{finding_id}")
    def _update_finding(finding_id: str, body: UpdateFindingRequest) -> object:
        return to_json_dict(update_finding_status(rt, finding_id, status=body.status))

    @router.get("/audit")
    def _list_audit(limit: int = 100) -> dict[str, object]:
        return {"items": to_json_dict(list_audit_entries(rt, limit=limit))}


def _register_secrets_connectors_routes(router: APIRouter, rt: CompanyRuntime) -> None:
    @router.get("/secrets")
    def _list_secrets() -> dict[str, object]:
        return {"items": to_json_dict(list_secrets(rt))}

    @router.post("/secrets", status_code=201)
    def _upsert_secret(body: UpsertSecretRequest) -> object:
        return to_json_dict(
            upsert_secret(rt, slug=body.slug, scope=body.scope, plaintext=body.plaintext)
        )

    @router.post("/secrets/{secret_id}/revoke")
    def _revoke_secret(secret_id: str) -> object:
        return to_json_dict(revoke_secret(rt, secret_id))

    @router.get("/connectors")
    def _list_connectors() -> dict[str, object]:
        return {"items": to_json_dict(list_connectors(rt))}

    @router.post("/connectors", status_code=201)
    def _create_connector(body: CreateConnectorRequest) -> object:
        return to_json_dict(
            create_connector(
                rt,
                slug=body.slug,
                kind=body.kind,
                base_url=body.base_url,
                allowed_hosts=body.allowed_hosts,
                allowed_methods=body.allowed_methods,
                allowed_paths=body.allowed_paths,
                allowed_tools=body.allowed_tools,
                pinned_tools_sha256=body.pinned_tools_sha256,
                operation_rules=body.operation_rules,
                reconcile_rules=body.reconcile_rules,
                rate_limit_policy=body.rate_limit_policy,
                secret_slug=body.secret_slug,
                webhook_secret_slug=body.webhook_secret_slug,
                auth_injection=body.auth_injection,
            )
        )

    @router.patch("/connectors/{connector_id}")
    def _update_connector(connector_id: str, body: UpdateConnectorRequest) -> object:
        return to_json_dict(
            update_connector(
                rt,
                connector_id,
                enabled=body.enabled,
                pinned_tools_sha256=body.pinned_tools_sha256,
            )
        )


def _register_signals_actions_routes(router: APIRouter, rt: CompanyRuntime) -> None:
    @router.get("/external-actions")
    def _list_external_actions(status: str | None = None, limit: int = 100) -> dict[str, object]:
        return {"items": to_json_dict(list_external_actions(rt, status=status, limit=limit))}

    @router.get("/signals")
    def _list_signals(limit: int = 100) -> dict[str, object]:
        return {"items": to_json_dict(list_signals(rt, limit=limit))}

    @router.post("/signals", status_code=201)
    async def _ingest_signal(request: Request) -> dict[str, object]:
        raw_body = await request.body()
        sig_hdr = request.headers.get("x-sourdough-signature")
        ts_hdr = request.headers.get("x-sourdough-timestamp")
        verify_raw_signal_signature(
            rt,
            raw_body=raw_body,
            connector_slug_hint=request.headers.get("x-sourdough-connector"),
            signature_header=sig_hdr,
            timestamp_header=ts_hdr,
        )
        try:
            body = IngestSignalRequest.model_validate_json(raw_body)
        except (PydanticValidationError, json.JSONDecodeError) as exc:
            raise ValidationError(
                "invalid_signal_payload", "Malformed external signal JSON payload."
            ) from exc
        rec, duplicate = ingest_external_signal(
            rt,
            connector_slug=body.connector_slug,
            external_event_id=body.external_event_id,
            raw_body=raw_body,
            payload=body.payload,
            correlation_key=body.correlation_key,
            occurred_at=body.occurred_at,
            signature_header=sig_hdr,
            timestamp_header=ts_hdr,
        )
        return {"signal": to_json_dict(rec), "duplicate": duplicate}


def build_ops_router(rt: CompanyRuntime) -> APIRouter:
    """Assemble operational Control Plane sub-routes under `/api/v1`."""
    router = APIRouter()
    _register_work_routes(router, rt)
    _register_governance_routes(router, rt)
    _register_secrets_connectors_routes(router, rt)
    _register_signals_actions_routes(router, rt)
    return router

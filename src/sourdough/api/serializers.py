"""L5 deterministic dict serializers converting L1-L4 records into closed JSON payloads."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sourdough.api.schemas import CompanySummaryDto

if TYPE_CHECKING:
    from sourdough.company.agents import AgentRecord
    from sourdough.company.findings import FindingRecord
    from sourdough.company.presence import PresenceSnapshot
    from sourdough.company.tasks import TaskRecord
    from sourdough.company.triggers import TriggerRecord
    from sourdough.platform.sovereignty import (
        CompanyRecord,
        DeviceRecord,
        MemberRecord,
        PairingInviteRecord,
    )
    from sourdough.runtime.sessions import SessionEventRecord, SessionRecord
    from sourdough.security.gateway import ConnectorRecord, ExternalActionRecord
    from sourdough.security.proposals import ProposalRecord
    from sourdough.security.secrets import SecretRecord


def company_to_summary_dto(comp: CompanyRecord, presence: PresenceSnapshot) -> CompanySummaryDto:
    """Build `CompanySummaryDto` combining immutable company state and live 3-state Presence."""
    return CompanySummaryDto(
        company_id=comp.company_id,
        slug=comp.slug,
        name=comp.name,
        status=comp.status,
        paused=comp.paused,
        node_public_key_ed25519=comp.node_public_key_ed25519,
        node_id=comp.node_id,
        relay_url=comp.relay_url,
        presence=presence.presence,
        presence_reasons=list(presence.reasons),
        version=comp.version,
        created_at=comp.created_at,
        updated_at=comp.updated_at,
    )


def member_to_dict(m: MemberRecord) -> dict[str, object]:
    """Serialize `MemberRecord`."""
    return {
        "member_id": m.member_id,
        "display_name": m.display_name,
        "role": m.role,
        "status": m.status,
        "last_visited_at": m.last_visited_at,
        "created_at": m.created_at,
        "updated_at": m.updated_at,
    }


def device_to_dict(d: DeviceRecord) -> dict[str, object]:
    """Serialize `DeviceRecord`."""
    return {
        "device_id": d.device_id,
        "member_id": d.member_id,
        "name": d.name,
        "kind": d.kind,
        "public_key_ed25519": d.public_key_ed25519,
        "key_fingerprint_sha256": d.key_fingerprint_sha256,
        "step_up_capable": d.step_up_capable,
        "step_up_credential_kind": d.step_up_credential_kind,
        "last_used_at": d.last_used_at,
        "revoked_at": d.revoked_at,
        "created_at": d.created_at,
    }


def invite_to_dict(inv: PairingInviteRecord) -> dict[str, object]:
    """Serialize `PairingInviteRecord` (never exposing raw token)."""
    return {
        "invite_id": inv.invite_id,
        "target_member_id": inv.target_member_id,
        "invited_role": inv.invited_role,
        "invited_display_name": inv.invited_display_name,
        "created_by_member_id": inv.created_by_member_id,
        "expires_at": inv.expires_at,
        "consumed_at": inv.consumed_at,
        "revoked_at": inv.revoked_at,
        "created_at": inv.created_at,
    }


def agent_to_dict(a: AgentRecord) -> dict[str, object]:
    """Serialize `AgentRecord`."""
    return {
        "agent_id": a.agent_id,
        "slug": a.slug,
        "name": a.name,
        "role_summary": a.role_summary,
        "model_preference": a.model_preference,
        "sandbox_image": a.sandbox_image,
        "policy": json.loads(a.policy.model_dump_json()),
        "status": a.status,
        "version": a.version,
        "created_at": a.created_at,
        "updated_at": a.updated_at,
    }


def task_to_dict(t: TaskRecord) -> dict[str, object]:
    """Serialize `TaskRecord`."""
    return {
        "task_id": t.task_id,
        "parent_task_id": t.parent_task_id,
        "origin_task_id": t.origin_task_id,
        "spinoff_depth": t.spinoff_depth,
        "trigger_id": t.trigger_id,
        "depth": t.depth,
        "owner_agent_id": t.owner_agent_id,
        "priority_lane": t.priority_lane,
        "title": t.title,
        "description": t.description,
        "acceptance_criteria": t.acceptance_criteria,
        "status": t.status,
        "git_branch": t.git_branch,
        "base_commit_sha": t.base_commit_sha,
        "review_branch": t.review_branch,
        "merge_rebase_attempts": t.merge_rebase_attempts,
        "rollback_ref": t.rollback_ref,
        "reverted_at": t.reverted_at,
        "revert_commit_sha": t.revert_commit_sha,
        "revert_reason": t.revert_reason,
        "merge_receipt": json.loads(t.merge_receipt_json) if t.merge_receipt_json else None,
        "human_interventions_count": t.human_interventions_count,
        "version": t.version,
        "created_at": t.created_at,
        "updated_at": t.updated_at,
        "completed_at": t.completed_at,
    }


def session_to_dict(s: SessionRecord) -> dict[str, object]:
    """Serialize `SessionRecord`."""
    return {
        "session_id": s.session_id,
        "task_id": s.task_id,
        "agent_id": s.agent_id,
        "parent_session_id": s.parent_session_id,
        "depth": s.depth,
        "priority_lane": s.priority_lane,
        "isolation_scope": s.isolation_scope,
        "fresh_context": s.fresh_context,
        "model_override": s.model_override,
        "status": s.status,
        "lease_epoch": s.lease_epoch,
        "turn_count": s.turn_count,
        "input_tokens": s.input_tokens,
        "output_tokens": s.output_tokens,
        "cost_micros": s.cost_micros,
        "not_before_at": s.not_before_at,
        "wait_expires_at": s.wait_expires_at,
        "last_event_seq": s.last_event_seq,
        "created_at": s.created_at,
        "updated_at": s.updated_at,
        "ended_at": s.ended_at,
    }


def session_event_to_dict(ev: SessionEventRecord) -> dict[str, object]:
    """Serialize `SessionEventRecord`."""
    return {
        "session_id": ev.session_id,
        "event_seq": ev.event_seq,
        "event_type": ev.event_type,
        "provenance": ev.provenance,
        "payload": json.loads(ev.payload_json),
        "blob_ref": ev.blob_ref,
        "cost_micros": ev.cost_micros,
        "created_at": ev.created_at,
    }


def trigger_to_dict(tr: TriggerRecord) -> dict[str, object]:
    """Serialize `TriggerRecord`."""
    return {
        "trigger_id": tr.trigger_id,
        "owner_agent_id": tr.owner_agent_id,
        "connector_id": tr.connector_id,
        "priority_lane": tr.priority_lane,
        "kind": tr.kind,
        "spec": dict(tr.spec),
        "pace_limits": dict(tr.pace_limits),
        "fires_today": tr.fires_today,
        "consecutive_failures": tr.consecutive_failures,
        "status": tr.status,
        "paused_reason": tr.paused_reason,
        "coalesced_since": tr.coalesced_since,
        "next_fire_at": tr.next_fire_at,
        "last_fired_at": tr.last_fired_at,
        "version": tr.version,
        "created_at": tr.created_at,
        "updated_at": tr.updated_at,
    }


def proposal_to_dict(p: ProposalRecord) -> dict[str, object]:
    """Serialize `ProposalRecord`."""
    return {
        "proposal_id": p.proposal_id,
        "task_id": p.task_id,
        "session_id": p.session_id,
        "stop_kind": p.stop_kind,
        "action_kind": p.action_kind,
        "required_role": p.required_role,
        "summary": p.summary,
        "proposed_action": json.loads(p.proposed_action_json),
        "payload_sha256": p.payload_sha256,
        "status": p.status,
        "fulfillment_status": p.fulfillment_status,
        "fulfillment_error": p.fulfillment_error,
        "resolution_note": p.resolution_note,
        "resolved_by_member_id": p.resolved_by_member_id,
        "resolved_by_device_id": p.resolved_by_device_id,
        "expires_at": p.expires_at,
        "resolved_at": p.resolved_at,
        "created_at": p.created_at,
    }


def external_action_to_dict(ea: ExternalActionRecord) -> dict[str, object]:
    """Serialize `ExternalActionRecord`."""
    return {
        "external_action_id": ea.external_action_id,
        "session_id": ea.session_id,
        "proposal_id": ea.proposal_id,
        "reconcile_proposal_id": ea.reconcile_proposal_id,
        "connector_id": ea.connector_id,
        "action_risk": ea.action_risk,
        "idempotency_key": ea.idempotency_key,
        "request_payload": (
            json.loads(ea.request_payload_json) if ea.request_payload_json is not None else None
        ),
        "window_date": ea.window_date,
        "amount_micros": ea.amount_micros,
        "status": ea.status,
        "upstream_ref": ea.upstream_ref,
        "reconciled_at": ea.reconciled_at,
        "created_at": ea.created_at,
        "updated_at": ea.updated_at,
    }


def finding_to_dict(f: FindingRecord) -> dict[str, object]:
    """Serialize `FindingRecord`."""
    return {
        "finding_id": f.finding_id,
        "source_session_id": f.source_session_id,
        "source_task_id": f.source_task_id,
        "kind": f.kind,
        "dedupe_key": f.dedupe_key,
        "title": f.title,
        "summary": f.summary,
        "evidence_refs": list(f.evidence_refs),
        "status": f.status,
        "resolution_note": f.resolution_note,
        "resolved_by_member_id": f.resolved_by_member_id,
        "promoted_task_id": f.promoted_task_id,
        "created_at": f.created_at,
        "updated_at": f.updated_at,
        "resolved_at": f.resolved_at,
    }


def connector_to_dict(c: ConnectorRecord) -> dict[str, object]:
    """Serialize `ConnectorRecord`."""
    return {
        "connector_id": c.connector_id,
        "slug": c.slug,
        "kind": c.kind,
        "config": dict(c.config),
        "status": c.status,
        "version": c.version,
        "created_at": c.created_at,
        "updated_at": c.updated_at,
    }


def secret_to_dict(s: SecretRecord) -> dict[str, object]:
    """Serialize metadata-only `SecretRecord` (zero plaintext, zero internal vault paths)."""
    return {
        "secret_id": s.secret_id,
        "name": s.name,
        "connector_id": s.connector_id,
        "status": s.status,
        "version": s.version,
        "revoked_at": s.revoked_at,
        "created_at": s.created_at,
        "updated_at": s.updated_at,
    }

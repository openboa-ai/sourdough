"""Company founding and Joiner/Mover/Leaver (JML) staffing orchestration."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused
from ..foundation.contracts import JournalIntent
from .access import (
    create_principal,
    create_role,
    find_role_by_name,
    get_principal,
    issue_grant,
    list_active_grants,
    list_principals,
    retire_principal_record,
    revoke_all_principal_grants,
)
from .interactions import (
    COMPANY_CHARTER_ARTIFACT_ID,
    ensure_channel,
    publish_artifact,
    read_company_charter,
    transfer_artifacts_on_retirement,
)
from .ledger import post_balanced_journal
from .queue import (
    cancel_agent_queued_envelopes,
    enqueue_envelope,
    interrupt_running_envelopes,
)
from .triggers import disable_agent_triggers, upsert_trigger_rule

DEFAULT_OPERATING_CADENCE_SECONDS = 900
DEFAULT_COMPANY_MANDATE = (
    "Operate as an autonomous company that creates durable value using allocated capital, "
    "authorized Grants, and installed Domain capabilities without waiting for manual Board prompts. "
    "Formulate plans, organize and delegate to specialist staff when warranted, maintain a disciplined "
    "recurring operating rhythm, and escalate to the Board only for decisions that exceed delegated "
    "authority, budget, or risk boundaries."
)

BOARD_ROLE_ACTIONS: tuple[str, ...] = ("*",)

FOUNDER_ROLE_ACTIONS: tuple[str, ...] = (
    "company.status",
    "principal.hire",
    "principal.list",
    "principal.retire",
    "principal.role_change",
    "role.create",
    "role.list",
    "grant.issue",
    "grant.revoke",
    "channel.create",
    "channel.list",
    "channel.post",
    "channel.read",
    "artifact.publish",
    "artifact.read",
    "request.create",
    "request.decide",
    "request.list",
    "trigger.manage.self",
    "trigger.list",
    "desk.draft.read",
    "desk.draft.write",
    "desk.draft.list",
    "domain.projection.read",
    "ledger.read",
)

EMPLOYEE_ROLE_ACTIONS: tuple[str, ...] = (
    "company.status",
    "principal.list",
    "channel.list",
    "channel.post",
    "channel.read",
    "artifact.publish",
    "artifact.read",
    "request.create",
    "request.decide",
    "request.list",
    "trigger.manage.self",
    "trigger.list",
    "desk.draft.read",
    "desk.draft.write",
    "desk.draft.list",
    "domain.projection.read",
)


def found_company(
    conn: sqlite3.Connection,
    *,
    company_name: str,
    store_dir: Path,
    founder_runtime_binding: Mapping[str, Any],
    board_display_name: str = "Board",
    founder_display_name: str = "Founder",
    founder_title: str = "Founder & CEO",
    company_id: str | None = None,
    board_id: str = "board-owner",
    founder_id: str = "agent-founder",
    service_id: str = "service-system",
    initial_capital_minor: int = 0,
    company_mandate: str | None = None,
    operating_cadence_seconds: int = DEFAULT_OPERATING_CADENCE_SECONDS,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Create company, charter, board, service, founder, baseline roles/channels/triggers, and Day-1 wake."""
    ts = now_ns if now_ns is not None else time_ns()
    cid = (company_id or uuid4().hex).strip()
    clean_name = (company_name or "").strip()
    if not clean_name:
        raise DomainRefused("company_name must be non-empty")
    if type(operating_cadence_seconds) is not int or operating_cadence_seconds <= 0:
        raise DomainRefused("operating_cadence_seconds must be a positive integer")
    resolved_mandate = (company_mandate or "").strip() or DEFAULT_COMPANY_MANDATE

    company_principal = create_principal(
        conn,
        company_id=cid,
        principal_id=cid,
        kind="company",
        display_name=clean_name,
        title="Company",
        now_ns=ts,
    )
    board_principal = create_principal(
        conn,
        company_id=cid,
        principal_id=board_id,
        kind="board",
        display_name=board_display_name,
        title="Board of Directors",
        now_ns=ts,
    )
    service_principal = create_principal(
        conn,
        company_id=cid,
        principal_id=service_id,
        kind="service",
        display_name="Company Runtime Service",
        title="System Service",
        now_ns=ts,
    )

    board_role = create_role(
        conn,
        cid,
        name="board",
        action_patterns=BOARD_ROLE_ACTIONS,
        created_by=board_id,
        now_ns=ts,
    )
    founder_role = create_role(
        conn,
        cid,
        name="founder",
        action_patterns=FOUNDER_ROLE_ACTIONS,
        created_by=board_id,
        now_ns=ts,
    )
    create_role(
        conn,
        cid,
        name="employee",
        action_patterns=EMPLOYEE_ROLE_ACTIONS,
        created_by=board_id,
        now_ns=ts,
    )

    issue_grant(
        conn,
        cid,
        principal_id=board_id,
        granted_by=cid,
        role_id=board_role["role_id"],
        enforce_attenuation=False,
        now_ns=ts,
    )
    issue_grant(
        conn,
        cid,
        principal_id=service_id,
        granted_by=cid,
        action_pattern="reconcile.*",
        resource_pattern="*",
        enforce_attenuation=False,
        now_ns=ts,
    )

    ensure_channel(
        conn,
        cid,
        channel_id="board",
        kind="board",
        name="#board",
        created_by=board_id,
        visibility="company",
        now_ns=ts,
    )
    ensure_channel(
        conn,
        cid,
        channel_id="general",
        kind="project",
        name="#general",
        created_by=board_id,
        visibility="company",
        now_ns=ts,
    )
    charter_artifact = publish_artifact(
        conn,
        cid,
        author_id=board_id,
        title="Company Charter",
        kind="document",
        content=resolved_mandate,
        visibility="company",
        artifact_dir=store_dir.absolute() / "artifacts",
        artifact_id=COMPANY_CHARTER_ARTIFACT_ID,
        now_ns=ts,
    )

    if initial_capital_minor > 0:
        post_balanced_journal(
            conn,
            cid,
            idempotency_key=f"founding_capital:{cid}",
            actor_id=board_id,
            occurred_at_ns=ts,
            posted_at_ns=ts,
            legs=(
                JournalIntent(
                    entry_kind="capital",
                    account="cash",
                    currency="USD",
                    amount_minor=int(initial_capital_minor),
                    reference_id=cid,
                ),
                JournalIntent(
                    entry_kind="capital",
                    account="equity:paid_in",
                    currency="USD",
                    amount_minor=-int(initial_capital_minor),
                    reference_id=cid,
                ),
            ),
        )

    founder_desk = str((store_dir.absolute() / "desks" / founder_id).absolute())
    founder_principal = create_principal(
        conn,
        company_id=cid,
        principal_id=founder_id,
        kind="agent",
        display_name=founder_display_name,
        title=founder_title,
        manager_id=board_id,
        runtime_binding=founder_runtime_binding,
        desk_path=founder_desk,
        now_ns=ts,
    )
    issue_grant(
        conn,
        cid,
        principal_id=founder_id,
        granted_by=board_id,
        role_id=founder_role["role_id"],
        enforce_attenuation=False,
        now_ns=ts,
    )
    upsert_trigger_rule(
        conn,
        cid,
        target_agent_id=founder_id,
        trigger_kind="event",
        topic_pattern="board:message",
        label="board_channel_messages",
        created_by=board_id,
        now_ns=ts,
    )
    upsert_trigger_rule(
        conn,
        cid,
        target_agent_id=founder_id,
        trigger_kind="event",
        topic_pattern="interaction:request_*",
        label="interaction_requests",
        created_by=board_id,
        now_ns=ts,
    )
    upsert_trigger_rule(
        conn,
        cid,
        target_agent_id=founder_id,
        trigger_kind="event",
        topic_pattern="interaction:handoff_*",
        label="interaction_handoffs",
        created_by=board_id,
        now_ns=ts,
    )
    upsert_trigger_rule(
        conn,
        cid,
        target_agent_id=founder_id,
        trigger_kind="event",
        topic_pattern="domain:installed",
        label="domain_plugins_installed",
        created_by=board_id,
        now_ns=ts,
    )
    upsert_trigger_rule(
        conn,
        cid,
        target_agent_id=founder_id,
        trigger_kind="timer",
        interval_ns=operating_cadence_seconds * 1_000_000_000,
        misfire_policy="coalesce_single",
        overlap_policy="buffer_one",
        label="operating_cadence",
        created_by=board_id,
        now_ns=ts,
    )
    onboarding_env = enqueue_envelope(
        conn,
        cid,
        agent_id=founder_id,
        source_kind="onboarding",
        priority_tier=2,
        resource_ref=f"principal:{founder_id}",
        payload={
            "event": "day_one_onboarding",
            "company_name": clean_name,
            "role": "founder",
            "instructions": (
                "You are the autonomous CEO. Do not wait for Board prompts to start operating. "
                "Review the Company Charter in AGENTS.md, read relevant core and active-domain skills, "
                "inspect company capital (ledger.read), #board/#general, and active domain projections. "
                "Immediately begin executing toward the Charter within your authorized Grants: publish an "
                "operating plan artifact, initialize needed domain resources, hire/delegate specialist "
                "employees if warranted, review or tune your armed triggers (trigger.list / trigger.upsert), "
                "and post a concise execution report to #board. Escalate to the Board only when an action "
                "exceeds your Grants or risk/budget boundaries."
            ),
        },
        dedupe_key=f"onboarding:{founder_id}",
        now_ns=ts,
    )
    return {
        "company": company_principal,
        "charter": charter_artifact,
        "board": board_principal,
        "service": service_principal,
        "founder": founder_principal,
        "onboarding_envelope": onboarding_env,
    }


def hire_employee(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    hired_by: str,
    display_name: str,
    title: str,
    runtime_binding: Mapping[str, Any],
    store_dir: Path,
    role_names: Sequence[str] = ("employee",),
    manager_id: str | None = None,
    principal_id: str | None = None,
    extra_direct_grants: Sequence[tuple[str, str]] = (),
    onboarding_note: str = "",
    operating_cadence_seconds: int | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Joiner flow: create agent principal, issue attenuated roles/grants, baseline triggers, Day-1 wake."""
    ts = now_ns if now_ns is not None else time_ns()
    pid = (principal_id or f"agent-{uuid4().hex[:10]}").strip()
    desk_path = str((store_dir.absolute() / "desks" / pid).absolute())
    agent = create_principal(
        conn,
        company_id=company_id,
        principal_id=pid,
        kind="agent",
        display_name=display_name,
        title=title,
        manager_id=manager_id or hired_by,
        runtime_binding=runtime_binding,
        desk_path=desk_path,
        now_ns=ts,
    )

    hirer = get_principal(conn, company_id, hired_by)
    enforce_atten = hirer["kind"] not in ("board", "company", "service")
    grants: list[dict[str, Any]] = []
    for role_name in role_names:
        role = find_role_by_name(conn, company_id, role_name)
        if role is None:
            raise DomainRefused(f"Role not found: {role_name}")
        grants.append(
            issue_grant(
                conn,
                company_id,
                principal_id=pid,
                granted_by=hired_by,
                role_id=role["role_id"],
                enforce_attenuation=enforce_atten,
                now_ns=ts,
            )
        )
    for act_pat, res_pat in extra_direct_grants:
        grants.append(
            issue_grant(
                conn,
                company_id,
                principal_id=pid,
                granted_by=hired_by,
                action_pattern=act_pat,
                resource_pattern=res_pat,
                enforce_attenuation=enforce_atten,
                now_ns=ts,
            )
        )

    upsert_trigger_rule(
        conn,
        company_id,
        target_agent_id=pid,
        trigger_kind="event",
        topic_pattern="interaction:request_*",
        label="interaction_requests",
        created_by=hired_by,
        start_from_latest_event=True,
        now_ns=ts,
    )
    upsert_trigger_rule(
        conn,
        company_id,
        target_agent_id=pid,
        trigger_kind="event",
        topic_pattern="interaction:handoff_*",
        label="interaction_handoffs",
        created_by=hired_by,
        start_from_latest_event=True,
        now_ns=ts,
    )
    if operating_cadence_seconds is not None:
        if type(operating_cadence_seconds) is not int or operating_cadence_seconds <= 0:
            raise DomainRefused("operating_cadence_seconds must be a positive integer")
        upsert_trigger_rule(
            conn,
            company_id,
            target_agent_id=pid,
            trigger_kind="timer",
            interval_ns=operating_cadence_seconds * 1_000_000_000,
            misfire_policy="coalesce_single",
            overlap_policy="buffer_one",
            label="operating_cadence",
            created_by=hired_by,
            now_ns=ts,
        )

    onboarding_env = enqueue_envelope(
        conn,
        company_id,
        agent_id=pid,
        source_kind="onboarding",
        priority_tier=2,
        resource_ref=f"principal:{pid}",
        payload={
            "event": "day_one_onboarding",
            "hired_by": hired_by,
            "roles": list(role_names),
            "note": onboarding_note,
        },
        dedupe_key=f"onboarding:{pid}",
        now_ns=ts,
    )
    return {
        "principal": agent,
        "grants": grants,
        "onboarding_envelope": onboarding_env,
    }


def change_employee_role(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    changed_by: str,
    principal_id: str,
    new_role_names: Sequence[str],
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Mover flow: delta-revoke replaced role grants and issue new role grants under attenuation."""
    ts = now_ns if now_ns is not None else time_ns()
    target = get_principal(conn, company_id, principal_id)
    if target["kind"] != "agent" or target["status"] != "active":
        raise DomainRefused(f"Active agent not found: {principal_id}")
    changer = get_principal(conn, company_id, changed_by)
    enforce_atten = changer["kind"] not in ("board", "company", "service")

    desired_roles: dict[str, dict[str, Any]] = {}
    for name in new_role_names:
        role = find_role_by_name(conn, company_id, name)
        if role is None:
            raise DomainRefused(f"Role not found: {name}")
        desired_roles[str(role["role_id"])] = role

    current_grants = list_active_grants(conn, company_id, principal_id, now_ns=ts)
    current_role_ids = {
        str(g["role_id"]) for g in current_grants if g.get("role_id") is not None
    }

    revoked_count = 0
    for old_role_id in sorted(current_role_ids - set(desired_roles)):
        revoked_count += revoke_all_principal_grants(
            conn, company_id, principal_id, role_id=old_role_id, now_ns=ts
        )

    added_grants: list[dict[str, Any]] = []
    for new_role_id in sorted(set(desired_roles) - current_role_ids):
        added_grants.append(
            issue_grant(
                conn,
                company_id,
                principal_id=principal_id,
                granted_by=changed_by,
                role_id=new_role_id,
                enforce_attenuation=enforce_atten,
                now_ns=ts,
            )
        )
    return {
        "principal_id": principal_id,
        "revoked_role_grants": revoked_count,
        "added_grants": added_grants,
        "active_roles": sorted(r["name"] for r in desired_roles.values()),
    }


def retire_employee(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    retired_by: str,
    principal_id: str,
    custodian_fallback_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Leaver flow: retire principal, revoke grants, disable triggers, cancel/interrupt work, preserve artifacts."""
    ts = now_ns if now_ns is not None else time_ns()
    target = get_principal(conn, company_id, principal_id)
    if target["kind"] != "agent":
        raise DomainRefused("Only agent principals may be retired via retire_employee")

    fallback_custodian = custodian_fallback_id or target.get("manager_id")
    if not fallback_custodian or fallback_custodian == principal_id:
        boards = list_principals(conn, company_id, kind="board", status="active")
        fallback_custodian = str(boards[0]["principal_id"]) if boards else company_id

    retired = retire_principal_record(conn, company_id, principal_id, now_ns=ts)
    revoked_grants = revoke_all_principal_grants(
        conn, company_id, principal_id, now_ns=ts
    )
    disabled_triggers = disable_agent_triggers(
        conn, company_id, principal_id, now_ns=ts
    )
    cancelled_queued = cancel_agent_queued_envelopes(
        conn, company_id, principal_id, now_ns=ts
    )
    interrupted_runs = interrupt_running_envelopes(
        conn,
        company_id,
        cause_category="retirement",
        agent_id=principal_id,
        now_ns=ts,
    )
    transferred_artifacts = transfer_artifacts_on_retirement(
        conn,
        company_id,
        retired_principal_id=principal_id,
        new_custodian_id=str(fallback_custodian),
        now_ns=ts,
    )
    return {
        "principal": retired,
        "retired_by": retired_by,
        "revoked_grants": revoked_grants,
        "disabled_triggers": disabled_triggers,
        "cancelled_queued": cancelled_queued,
        "interrupted_runs": interrupted_runs,
        "transferred_artifacts": transferred_artifacts,
        "new_custodian_id": str(fallback_custodian),
    }


def build_desk_projection_spec(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
    *,
    installed_domains: Sequence[str] = (),
    domain_skills: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build committed-state Desk projection payload (caller writes filesystem strictly post-commit)."""
    company = get_principal(conn, company_id, company_id)
    agent = get_principal(conn, company_id, principal_id)
    grants = list_active_grants(conn, company_id, principal_id)
    role_names = sorted({str(g["role_name"]) for g in grants if g.get("role_name")})
    desk_root = Path(str(agent["desk_path"])).absolute()
    store_dir = desk_root.parent.parent
    charter_text = read_company_charter(
        conn, company_id, artifact_dir=store_dir / "artifacts"
    )
    return {
        "desk_root": desk_root,
        "company_name": str(company["display_name"]),
        "company_charter": charter_text,
        "agent_id": principal_id,
        "display_name": str(agent["display_name"]),
        "title": str(agent["title"]),
        "role_names": role_names,
        "installed_domains": list(installed_domains),
        "domain_skills": dict(domain_skills or {}),
    }


__all__ = [
    "BOARD_ROLE_ACTIONS",
    "DEFAULT_COMPANY_MANDATE",
    "DEFAULT_OPERATING_CADENCE_SECONDS",
    "EMPLOYEE_ROLE_ACTIONS",
    "FOUNDER_ROLE_ACTIONS",
    "build_desk_projection_spec",
    "change_employee_role",
    "found_company",
    "hire_employee",
    "retire_employee",
]

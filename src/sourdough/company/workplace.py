"""Company founding and Joiner/Mover/Leaver (JML) staffing orchestration.

Zero special onboarding path: founding seeds Company Charter, baseline channels, Founder's
initial operating schedule Timer (due immediately), and broadcast Subscriptions. Newly hired
employees get their direct channel, baseline Grants, optional Timer, and start their Event
offset at latest_event_seq (zero historical replay flood).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused
from ..foundation import desk_fs
from ..foundation.contracts import JournalIntent
from ..foundation.storage.db import store_dir_from_connection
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
    validate_principal_id,
)
from .events import disable_agent_subscriptions, latest_event_seq, upsert_subscription
from .inbox import cancel_agent_queued_items, interrupt_running_items
from .interactions import (
    COMPANY_CHARTER_ARTIFACT_ID,
    ensure_channel,
    list_active_skill_artifacts,
    publish_artifact,
    read_company_charter,
    transfer_artifacts_on_retirement,
)
from .ledger import post_balanced_journal
from .timers import cancel_agent_timers, upsert_schedule_timer

DEFAULT_TIMER_INTERVAL_SECONDS = 900
DEFAULT_COMPANY_MANDATE = (
    "Operate as an autonomous company that creates durable value using allocated capital, "
    "authorized Grants, and installed Domain capabilities without waiting for manual Board prompts. "
    "Formulate plans, organize and delegate to specialist staff via Messages when warranted, "
    "maintain disciplined schedule and follow-up Timers, stay quiet when no Board update is needed, "
    "and escalate via Approvals only for decisions that exceed delegated authority, budget, or risk boundaries."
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
    "artifact.transfer",
    "approval.create",
    "approval.decide",
    "approval.list",
    "timer.manage.self",
    "timer.create",
    "timer.cancel",
    "timer.list",
    "subscription.manage.self",
    "subscription.upsert",
    "subscription.disable",
    "subscription.list",
    "desk.read",
    "desk.write",
    "desk.list",
    "desk.delete",
    "desk.search",
    "skill.propose",
    "skill.rollback",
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
    "artifact.transfer",
    "approval.create",
    "approval.list",
    "timer.manage.self",
    "timer.list",
    "subscription.manage.self",
    "subscription.list",
    "desk.read",
    "desk.write",
    "desk.list",
    "desk.delete",
    "desk.search",
    "skill.propose",
    "domain.projection.read",
)


def _resolve_unique_desk_path(
    conn: sqlite3.Connection,
    store_dir: Path,
    principal_id: str,
) -> str:
    """Validate principal_id as a safe component and return a portable store-relative Desk path."""
    clean_pid = validate_principal_id(principal_id, "principal_id")
    desks_root = (store_dir.resolve() / "desks").resolve()
    abs_candidate = (desks_root / clean_pid).resolve()
    if abs_candidate.parent != desks_root or abs_candidate.name != clean_pid:
        raise DomainRefused(
            f"Desk path escapes isolated desks root for principal_id={principal_id!r}"
        )
    canonical = f"desks/{clean_pid}"
    legacy_abs = str(abs_candidate)
    legacy_raw = str((store_dir.absolute() / "desks" / clean_pid))
    existing = conn.execute(
        "SELECT principal_id FROM principal WHERE desk_path IN (?, ?, ?)",
        (canonical, legacy_abs, legacy_raw),
    ).fetchone()
    if existing is not None:
        raise DomainRefused(
            f"Desk path is already assigned to principal {existing['principal_id']}"
        )
    return canonical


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
    timer_interval_seconds: int = DEFAULT_TIMER_INTERVAL_SECONDS,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Found a company: Charter, principals, roles/grants, channels, initial Schedule Timer & Subscriptions."""
    ts = now_ns if now_ns is not None else time_ns()
    cid = (company_id or uuid4().hex).strip()
    clean_name = (company_name or "").strip()
    if not clean_name:
        raise DomainRefused("company_name must be non-empty")
    if type(timer_interval_seconds) is not int or timer_interval_seconds <= 0:
        raise DomainRefused("timer_interval_seconds must be a positive integer")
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

    founder_desk = _resolve_unique_desk_path(conn, store_dir, founder_id)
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
        last_event_seq=0,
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
    ensure_channel(
        conn,
        cid,
        channel_id=f"dm:{founder_id}",
        kind="direct",
        name=f"@{founder_id}",
        created_by=board_id,
        visibility="members",
        members=(board_id, founder_id),
        now_ns=ts,
    )

    # Initial broadcast subscriptions (direct target_ids Inbox delivery is built in automatically).
    upsert_subscription(
        conn,
        cid,
        agent_id=founder_id,
        label="board_channel",
        topic_pattern="message:posted",
        resource_filter="channel:board",
        created_by=board_id,
        now_ns=ts,
    )
    upsert_subscription(
        conn,
        cid,
        agent_id=founder_id,
        label="domains",
        topic_pattern="domain:installed",
        created_by=board_id,
        now_ns=ts,
    )
    # Initial recurring Schedule Timer due immediately -> emits Event(timer:due) on first tick!
    initial_timer = upsert_schedule_timer(
        conn,
        cid,
        owner_id=founder_id,
        label="operating",
        interval_ns=timer_interval_seconds * 1_000_000_000,
        due_at_ns=ts,
        note="Standing company operating cadence: review Charter, live projections, and active priorities.",
        created_by=board_id,
        now_ns=ts,
    )
    return {
        "company": company_principal,
        "charter": charter_artifact,
        "board": board_principal,
        "service": service_principal,
        "founder": founder_principal,
        "timer": initial_timer,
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
    timer_interval_seconds: int | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Joiner flow: create agent principal at latest event offset, attenuated Grants, DM channel, optional Timer."""
    ts = now_ns if now_ns is not None else time_ns()
    pid = validate_principal_id(
        principal_id or f"agent-{uuid4().hex[:10]}", "principal_id"
    )
    desk_path = _resolve_unique_desk_path(conn, store_dir, pid)
    current_seq = latest_event_seq(conn, company_id)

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
        last_event_seq=current_seq,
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

    dm_channel = ensure_channel(
        conn,
        company_id,
        channel_id=f"dm:{pid}",
        kind="direct",
        name=f"@{pid}",
        created_by=hired_by,
        visibility="members",
        members=(hired_by, pid),
        now_ns=ts,
    )

    seeded_timer = None
    if timer_interval_seconds is not None:
        if type(timer_interval_seconds) is not int or timer_interval_seconds <= 0:
            raise DomainRefused("timer_interval_seconds must be a positive integer")
        seeded_timer = upsert_schedule_timer(
            conn,
            company_id,
            owner_id=pid,
            label="operating",
            interval_ns=timer_interval_seconds * 1_000_000_000,
            due_at_ns=ts,
            created_by=hired_by,
            now_ns=ts,
        )

    return {
        "principal": agent,
        "grants": grants,
        "dm_channel": dm_channel,
        "timer": seeded_timer,
    }


def change_employee_role(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    changed_by: str,
    principal_id: str,
    new_role_names: Sequence[str],
    new_title: str | None = None,
    new_manager_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Mover flow: delta role reconciliation (revoke replaced roles, issue new ones under attenuation)."""
    ts = now_ns if now_ns is not None else time_ns()
    agent = get_principal(conn, company_id, principal_id)
    if agent["kind"] != "agent" or agent["status"] != "active":
        raise DomainRefused(f"Cannot change roles for non-active agent: {principal_id}")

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
    for rid in current_role_ids - set(desired_roles):
        revoked_count += revoke_all_principal_grants(
            conn, company_id, principal_id, role_id=rid, now_ns=ts
        )

    added_grants: list[dict[str, Any]] = []
    for rid in set(desired_roles) - current_role_ids:
        added_grants.append(
            issue_grant(
                conn,
                company_id,
                principal_id=principal_id,
                granted_by=changed_by,
                role_id=rid,
                enforce_attenuation=enforce_atten,
                now_ns=ts,
            )
        )

    if new_title is not None or new_manager_id is not None:
        conn.execute(
            """UPDATE principal
                  SET title = COALESCE(?, title),
                      manager_id = COALESCE(?, manager_id)
                WHERE company_id = ? AND principal_id = ?""",
            (new_title, new_manager_id, company_id, principal_id),
        )

    return {
        "principal": get_principal(conn, company_id, principal_id),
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
    """Leaver flow: retire principal, revoke grants, cancel timers/disable subscriptions, cancel/interrupt inbox, preserve artifacts."""
    ts = now_ns if now_ns is not None else time_ns()
    target = get_principal(conn, company_id, principal_id)
    if target["kind"] != "agent":
        raise DomainRefused("Only agent principals may be retired via retire_employee")

    fallback_custodian = custodian_fallback_id or target.get("manager_id")
    if fallback_custodian and fallback_custodian != principal_id:
        cand = conn.execute(
            "SELECT status FROM principal WHERE company_id = ? AND principal_id = ?",
            (company_id, str(fallback_custodian)),
        ).fetchone()
        if cand is None or str(cand["status"]) != "active":
            fallback_custodian = None
    if not fallback_custodian or fallback_custodian == principal_id:
        boards = list_principals(conn, company_id, kind="board", status="active")
        fallback_custodian = str(boards[0]["principal_id"]) if boards else company_id

    retired = retire_principal_record(conn, company_id, principal_id, now_ns=ts)
    revoked_grants = revoke_all_principal_grants(
        conn, company_id, principal_id, now_ns=ts
    )
    cancelled_timers = cancel_agent_timers(conn, company_id, principal_id, now_ns=ts)
    disabled_subscriptions = disable_agent_subscriptions(
        conn, company_id, principal_id, now_ns=ts
    )
    cancelled_queued = cancel_agent_queued_items(
        conn, company_id, principal_id, now_ns=ts
    )
    interrupted_runs = interrupt_running_items(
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
        "cancelled_timers": cancelled_timers,
        "disabled_subscriptions": disabled_subscriptions,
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
    store_dir: Path | None = None,
) -> dict[str, Any]:
    """Build committed-state Desk projection payload (caller writes filesystem strictly post-commit)."""
    company = get_principal(conn, company_id, company_id)
    agent = get_principal(conn, company_id, principal_id)
    grants = list_active_grants(conn, company_id, principal_id)
    role_names = sorted({str(g["role_name"]) for g in grants if g.get("role_name")})
    effective_store_dir = (
        store_dir.absolute()
        if store_dir is not None
        else store_dir_from_connection(conn)
    )
    desk_root = desk_fs.resolve_desk_root(
        effective_store_dir,
        str(agent.get("desk_path") or ""),
        principal_id=principal_id,
    )
    resolved_store_dir = (
        effective_store_dir
        if effective_store_dir is not None
        else desk_root.parent.parent
    )
    artifact_dir = resolved_store_dir / "artifacts"
    charter_text = read_company_charter(conn, company_id, artifact_dir=artifact_dir)
    merged_skills = dict(domain_skills or {})
    merged_skills.update(
        list_active_skill_artifacts(
            conn,
            company_id,
            artifact_dir=artifact_dir,
            principal_id=principal_id,
        )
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
        "domain_skills": merged_skills,
    }


__all__ = [
    "BOARD_ROLE_ACTIONS",
    "DEFAULT_COMPANY_MANDATE",
    "DEFAULT_TIMER_INTERVAL_SECONDS",
    "EMPLOYEE_ROLE_ACTIONS",
    "FOUNDER_ROLE_ACTIONS",
    "build_desk_projection_spec",
    "change_employee_role",
    "found_company",
    "hire_employee",
    "retire_employee",
]

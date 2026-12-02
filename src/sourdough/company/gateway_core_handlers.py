"""Table-driven Core Gateway action handlers delegating exclusively to owning Company modules.

Performs ZERO direct SQL writes to gateway_call, connector, domain_plugin, or any core table;
all state mutations delegate to access, events, inbox, interactions, ledger, timers, and workplace.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..errors import AuthorizationRefused, ConflictRefused, DomainRefused
from ..foundation import desk_fs, git_helper
from ..foundation.contracts import CallerPrincipal
from . import access, events, inbox, interactions, ledger, timers, workplace
from .gateway_catalog import filter_approvals_for_actor
from .vault import CompanyVault


@dataclass(frozen=True)
class CoreDispatchContext:
    conn: sqlite3.Connection
    company_id: str
    actor: CallerPrincipal
    principal: Mapping[str, Any]
    action: str
    args: dict[str, Any]
    now_ns: int
    store_dir: Path
    artifact_dir: Path
    vault: CompanyVault
    domain_names: tuple[str, ...]
    resolve_timer_owner: Callable[[str, CallerPrincipal, Mapping[str, Any]], str]
    resolve_subscription_agent: Callable[[str, CallerPrincipal, Mapping[str, Any]], str]
    can_read_artifact: Callable[[str, CallerPrincipal, Mapping[str, Any], int], bool]


@dataclass(frozen=True)
class CoreDispatchResult:
    data: dict[str, Any] = field(default_factory=dict)
    sync_principals: tuple[str, ...] = ()
    pause_interrupt_payload: tuple[str, list[str], str] | None = None
    deferred_kind: Literal["desk", "domain_projection", "reconcile_outbox"] | None = (
        None
    )
    desk_root: Path | None = None


CoreHandler = Callable[[CoreDispatchContext], CoreDispatchResult]


def _handle_company_status(ctx: CoreDispatchContext) -> CoreDispatchResult:
    pauses = access.list_active_pauses(ctx.conn, ctx.company_id)
    agents = access.list_principals(ctx.conn, ctx.company_id, kind="agent")
    return CoreDispatchResult(
        data={
            "company_id": ctx.company_id,
            "operational_status": "paused" if pauses else "live",
            "active_pauses": pauses,
            "active_agent_count": sum(1 for a in agents if a["status"] == "active"),
            "domains": list(ctx.domain_names),
        }
    )


def _handle_principal_list(ctx: CoreDispatchContext) -> CoreDispatchResult:
    return CoreDispatchResult(
        data={
            "principals": access.list_principals(
                ctx.conn,
                ctx.company_id,
                kind=ctx.args.get("kind"),
                status=ctx.args.get("status"),
            )
        }
    )


def _handle_principal_hire(ctx: CoreDispatchContext) -> CoreDispatchResult:
    result = workplace.hire_employee(
        ctx.conn,
        ctx.company_id,
        hired_by=ctx.actor.principal_id,
        display_name=str(ctx.args["display_name"]),
        title=str(ctx.args["title"]),
        runtime_binding=ctx.args["runtime_binding"],
        store_dir=ctx.store_dir,
        role_names=ctx.args.get("role_names") or ("employee",),
        manager_id=ctx.args.get("manager_id"),
        principal_id=ctx.args.get("principal_id"),
        timer_interval_seconds=(
            int(ctx.args["timer_interval_seconds"])
            if ctx.args.get("timer_interval_seconds") is not None
            else None
        ),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(
        data=result,
        sync_principals=(str(result["principal"]["principal_id"]),),
    )


def _handle_principal_role_change(ctx: CoreDispatchContext) -> CoreDispatchResult:
    pid = str(ctx.args["principal_id"])
    data = workplace.change_employee_role(
        ctx.conn,
        ctx.company_id,
        changed_by=ctx.actor.principal_id,
        principal_id=pid,
        new_role_names=ctx.args["new_role_names"],
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data=data, sync_principals=(pid,))


def _handle_principal_retire(ctx: CoreDispatchContext) -> CoreDispatchResult:
    pid = str(ctx.args["principal_id"])
    result = workplace.retire_employee(
        ctx.conn,
        ctx.company_id,
        retired_by=ctx.actor.principal_id,
        principal_id=pid,
        custodian_fallback_id=ctx.args.get("custodian_fallback_id"),
        now_ns=ctx.now_ns,
    )
    interrupt = (
        (ctx.company_id, list(result["interrupted_runs"]), "retirement")
        if result["interrupted_runs"]
        else None
    )
    return CoreDispatchResult(data=result, pause_interrupt_payload=interrupt)


def _handle_principal_update_runtime_binding(
    ctx: CoreDispatchContext,
) -> CoreDispatchResult:
    pid = str(ctx.args["principal_id"])
    updated = access.update_runtime_binding(
        ctx.conn, ctx.company_id, pid, ctx.args["runtime_binding"]
    )
    return CoreDispatchResult(data={"principal": updated})


def _handle_role_create(ctx: CoreDispatchContext) -> CoreDispatchResult:
    role = access.create_role(
        ctx.conn,
        ctx.company_id,
        name=str(ctx.args["name"]),
        action_patterns=ctx.args["action_patterns"],
        created_by=ctx.actor.principal_id,
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"role": role})


def _handle_role_list(ctx: CoreDispatchContext) -> CoreDispatchResult:
    return CoreDispatchResult(
        data={"roles": access.list_roles(ctx.conn, ctx.company_id)}
    )


def _handle_grant_issue(ctx: CoreDispatchContext) -> CoreDispatchResult:
    ttl = ctx.args.get("ttl_seconds")
    exp = (
        ctx.now_ns + int(ttl) * 10**9
        if ttl is not None and int(ttl) > 0
        else ctx.args.get("expires_at_ns")
    )
    pid = str(ctx.args["principal_id"])
    grant = access.issue_grant(
        ctx.conn,
        ctx.company_id,
        principal_id=pid,
        granted_by=ctx.actor.principal_id,
        role_id=ctx.args.get("role_id"),
        action_pattern=ctx.args.get("action_pattern"),
        resource_pattern=str(ctx.args.get("resource_pattern") or "*"),
        expires_at_ns=exp,
        enforce_attenuation=ctx.actor.kind not in ("board", "company"),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"grant": grant}, sync_principals=(pid,))


def _handle_grant_revoke(ctx: CoreDispatchContext) -> CoreDispatchResult:
    gid = str(ctx.args["grant_id"])
    revoked = access.revoke_grant(ctx.conn, ctx.company_id, gid, now_ns=ctx.now_ns)
    return CoreDispatchResult(data={"grant_id": gid, "revoked": revoked})


def _handle_pause_activate(ctx: CoreDispatchContext) -> CoreDispatchResult:
    cause = str(ctx.args.get("cause_category") or "board_pause")
    scope = str(ctx.args.get("scope_ref") or "company:all")
    pause_row = access.activate_pause(
        ctx.conn,
        ctx.company_id,
        triggered_by=ctx.actor.principal_id,
        reason=str(ctx.args["reason"]),
        scope_ref=scope,
        cause_category=cause,
        pause_id=ctx.args.get("pause_id"),
        now_ns=ctx.now_ns,
    )
    interrupted: list[str] = []
    pause_interrupt: tuple[str, list[str], str] | None = None
    if scope == "company:all":
        interrupted = inbox.interrupt_running_items(
            ctx.conn,
            ctx.company_id,
            cause_category=cause,
            now_ns=ctx.now_ns,
        )
        pause_interrupt = (ctx.company_id, interrupted, cause)
    elif scope.startswith("agent:"):
        target_agent = scope.split(":", 1)[1].strip()
        if target_agent:
            interrupted = inbox.interrupt_running_items(
                ctx.conn,
                ctx.company_id,
                cause_category=cause,
                agent_id=target_agent,
                now_ns=ctx.now_ns,
            )
            # Only signal runner when this specific agent has active run_id(s);
            # passing [] would invoke request_interrupt(None) on unrelated agents.
            if interrupted:
                pause_interrupt = (ctx.company_id, interrupted, cause)
    events.publish_event(
        ctx.conn,
        ctx.company_id,
        topic="company:pause_activated",
        producer_domain="core",
        actor_id=ctx.actor.principal_id,
        resource_ref=f"pause:{pause_row['pause_id']}",
        payload={
            "pause_id": pause_row["pause_id"],
            "scope_ref": scope,
            "cause_category": cause,
            "reason": pause_row["reason"],
            "interrupted_runs": interrupted,
        },
        occurred_at_ns=ctx.now_ns,
    )
    return CoreDispatchResult(
        data={"pause": pause_row, "interrupted_runs": interrupted},
        pause_interrupt_payload=pause_interrupt,
    )


def _handle_pause_release(ctx: CoreDispatchContext) -> CoreDispatchResult:
    released = access.release_pause(
        ctx.conn,
        ctx.company_id,
        pause_id=str(ctx.args["pause_id"]),
        expected_revision=int(ctx.args["expected_revision"]),
        released_by=ctx.actor.principal_id,
        now_ns=ctx.now_ns,
    )
    remaining = access.list_active_pauses(ctx.conn, ctx.company_id)
    events.publish_event(
        ctx.conn,
        ctx.company_id,
        topic="company:pause_released",
        producer_domain="core",
        actor_id=ctx.actor.principal_id,
        resource_ref=f"pause:{released['pause_id']}",
        payload={
            "pause_id": released["pause_id"],
            "remaining_active_pauses": len(remaining),
        },
        occurred_at_ns=ctx.now_ns,
    )
    return CoreDispatchResult(
        data={
            "pause": released,
            "remaining_active_pauses": len(remaining),
        }
    )


def _handle_pause_list(ctx: CoreDispatchContext) -> CoreDispatchResult:
    return CoreDispatchResult(
        data={
            "active": access.list_active_pauses(ctx.conn, ctx.company_id),
            "history": access.list_pauses(ctx.conn, ctx.company_id),
        }
    )


def _handle_channel_create(ctx: CoreDispatchContext) -> CoreDispatchResult:
    ch = interactions.ensure_channel(
        ctx.conn,
        ctx.company_id,
        channel_id=str(ctx.args["channel_id"]),
        kind=str(ctx.args["kind"]),
        name=str(ctx.args["name"]),
        created_by=ctx.actor.principal_id,
        visibility=str(ctx.args.get("visibility") or "company"),
        members=ctx.args.get("members") or (),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"channel": ch})


def _handle_channel_list(ctx: CoreDispatchContext) -> CoreDispatchResult:
    channels = interactions.list_channels(ctx.conn, ctx.company_id)
    if ctx.actor.kind == "agent":
        channels = [
            c
            for c in channels
            if str(c["visibility"]) != "members"
            or ctx.actor.principal_id in (c.get("members") or ())
        ]
    return CoreDispatchResult(data={"channels": channels})


def _assert_agent_channel_member(
    conn: sqlite3.Connection, company_id: str, actor: CallerPrincipal, channel_id: str
) -> None:
    if actor.kind != "agent":
        return
    ch_row = conn.execute(
        "SELECT visibility, members_json FROM channel WHERE company_id = ? AND channel_id = ?",
        (company_id, channel_id),
    ).fetchone()
    if (
        ch_row is not None
        and str(ch_row["visibility"]) == "members"
        and actor.principal_id not in json.loads(ch_row["members_json"] or "[]")
    ):
        raise AuthorizationRefused(
            f"Agent is not a member of private channel '{channel_id}'"
        )


def _handle_channel_post(ctx: CoreDispatchContext) -> CoreDispatchResult:
    ch_id = str(ctx.args["channel_id"])
    _assert_agent_channel_member(ctx.conn, ctx.company_id, ctx.actor, ch_id)
    run_ctx = (
        inbox.get_active_run_context(ctx.conn, ctx.company_id, ctx.actor.run_id)
        if ctx.actor.kind == "agent" and ctx.actor.run_id
        else None
    )
    msg = interactions.post_message(
        ctx.conn,
        ctx.company_id,
        channel_id=ch_id,
        sender_id=ctx.actor.principal_id,
        body=str(ctx.args["body"]),
        reply_to_id=ctx.args.get("reply_to_id"),
        artifact_id=ctx.args.get("artifact_id"),
        mentions=ctx.args.get("mentions") or (),
        correlation_id=(
            str(run_ctx["correlation_id"]) if run_ctx is not None else None
        ),
        causation_id=(str(run_ctx["event_id"]) if run_ctx is not None else None),
        loop_depth=(int(run_ctx["loop_depth"]) if run_ctx is not None else 0),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"message": msg})


def _handle_channel_read(ctx: CoreDispatchContext) -> CoreDispatchResult:
    ch_id = ctx.args.get("channel_id")
    allowed_channel_ids: list[str] | None = None
    if ctx.actor.kind == "agent" and ch_id:
        _assert_agent_channel_member(ctx.conn, ctx.company_id, ctx.actor, str(ch_id))
    elif ctx.actor.kind == "agent" and not ch_id:
        allowed_channel_ids = [
            str(c["channel_id"])
            for c in interactions.list_channels(ctx.conn, ctx.company_id)
            if str(c["visibility"]) != "members"
            or ctx.actor.principal_id in (c.get("members") or ())
        ]
    msgs = interactions.list_messages(
        ctx.conn,
        ctx.company_id,
        channel_id=ch_id,
        allowed_channel_ids=allowed_channel_ids,
        limit=int(ctx.args.get("limit") or 50),
    )
    return CoreDispatchResult(data={"messages": msgs})


def _handle_artifact_publish(ctx: CoreDispatchContext) -> CoreDispatchResult:
    art_kind = str(ctx.args["kind"]).strip().lower()
    if art_kind == "skill":
        raise DomainRefused(
            "Shared skills must be proposed via skill.propose rather than artifact.publish"
        )
    desk_raw = ctx.principal.get("desk_path")
    desk_root = (
        desk_fs.resolve_desk_root(ctx.store_dir, str(desk_raw)) if desk_raw else None
    )
    art = interactions.publish_artifact(
        ctx.conn,
        ctx.company_id,
        author_id=ctx.actor.principal_id,
        title=str(ctx.args["title"]),
        kind=art_kind,
        content=str(ctx.args["content"]),
        channel_id=ctx.args.get("channel_id"),
        visibility=str(ctx.args.get("visibility") or "project"),
        published_from_desk_hash=ctx.args.get("published_from_desk_hash"),
        artifact_dir=ctx.artifact_dir,
        scrub_fn=ctx.vault.scrub_text,
        desk_root=desk_root,
        store_dir=ctx.store_dir,
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"artifact": art})


def _handle_artifact_read(ctx: CoreDispatchContext) -> CoreDispatchResult:
    art = interactions.get_artifact(
        ctx.conn,
        ctx.company_id,
        str(ctx.args["artifact_id"]),
        artifact_dir=ctx.artifact_dir,
    )
    if not ctx.can_read_artifact(ctx.company_id, ctx.actor, art, ctx.now_ns):
        raise AuthorizationRefused(
            f"Principal '{ctx.actor.principal_id}' is not authorized to read artifact '{art['artifact_id']}'"
        )
    return CoreDispatchResult(data={"artifact": art})


def _handle_artifact_list(ctx: CoreDispatchContext) -> CoreDispatchResult:
    all_arts = interactions.list_artifacts(ctx.conn, ctx.company_id)
    visible_arts = [
        art
        for art in all_arts
        if ctx.can_read_artifact(ctx.company_id, ctx.actor, art, ctx.now_ns)
    ]
    return CoreDispatchResult(data={"artifacts": visible_arts})


def _handle_artifact_transfer(ctx: CoreDispatchContext) -> CoreDispatchResult:
    art = interactions.transfer_artifact(
        ctx.conn,
        ctx.company_id,
        artifact_id=str(ctx.args["artifact_id"]),
        actor_id=ctx.actor.principal_id,
        new_custodian_id=str(ctx.args["new_custodian_id"]),
        expected_owner_epoch=int(ctx.args["expected_owner_epoch"]),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"artifact": art})


def _handle_approval_create(ctx: CoreDispatchContext) -> CoreDispatchResult:
    payload = dict(ctx.args.get("payload") or {})
    for key in (
        "action_pattern",
        "resource_pattern",
        "ttl_seconds",
        "justification",
        "summary",
        "deferred_action",
        "deferred_args",
    ):
        if key in ctx.args and key not in payload:
            payload[key] = ctx.args[key]
    run_ctx = (
        inbox.get_active_run_context(ctx.conn, ctx.company_id, ctx.actor.run_id)
        if ctx.actor.kind == "agent" and ctx.actor.run_id
        else None
    )
    derived_origin_thread_key: str | None = None
    if run_ctx is not None and ctx.actor.run_id:
        derived_origin_thread_key = desk_fs.derive_thread_key(
            topic=str(run_ctx["topic"]),
            resource_ref=str(run_ctx["resource_ref"]),
            payload=run_ctx["payload"],
            run_id=ctx.actor.run_id,
        )
    apr = interactions.create_approval(
        ctx.conn,
        ctx.company_id,
        approval_kind=str(ctx.args["approval_kind"]),
        requester_id=ctx.actor.principal_id,
        payload=payload,
        origin_thread_key=derived_origin_thread_key,
        correlation_id=(
            str(run_ctx["correlation_id"]) if run_ctx is not None else None
        ),
        causation_id=(str(run_ctx["event_id"]) if run_ctx is not None else None),
        loop_depth=(int(run_ctx["loop_depth"]) if run_ctx is not None else 0),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"approval": apr})


def _handle_approval_decide(ctx: CoreDispatchContext) -> CoreDispatchResult:
    apr = interactions.decide_approval(
        ctx.conn,
        ctx.company_id,
        approval_id=str(ctx.args["approval_id"]),
        expected_revision=int(ctx.args["expected_revision"]),
        decider_id=ctx.actor.principal_id,
        decision=str(ctx.args["decision"]),
        resolution=ctx.args.get("resolution"),
        ttl_seconds=ctx.args.get("ttl_seconds"),
        artifact_dir=ctx.artifact_dir,
        now_ns=ctx.now_ns,
    )
    sync_list: list[str] = []
    if apr.get("resolution") and apr["resolution"].get("grant_id"):
        sync_list.append(str(apr["requester_id"]))
    if (
        apr.get("resolution")
        and isinstance(apr["resolution"].get("artifact_id"), str)
        and str(apr["resolution"]["artifact_id"]).startswith("skill:")
    ):
        for ag in access.list_principals(
            ctx.conn, ctx.company_id, kind="agent", status="active"
        ):
            pid = str(ag["principal_id"])
            if pid not in sync_list:
                sync_list.append(pid)
    return CoreDispatchResult(data={"approval": apr}, sync_principals=tuple(sync_list))


def _handle_approval_list(ctx: CoreDispatchContext) -> CoreDispatchResult:
    all_approvals = interactions.list_approvals(
        ctx.conn,
        ctx.company_id,
        status=ctx.args.get("status"),
        approval_kind=ctx.args.get("approval_kind"),
    )
    return CoreDispatchResult(
        data={"approvals": filter_approvals_for_actor(ctx.actor, all_approvals)}
    )


def _handle_timer_create(ctx: CoreDispatchContext) -> CoreDispatchResult:
    owner_id = (
        str(ctx.args["owner_id"]).strip()
        if ctx.args.get("owner_id") is not None
        and str(ctx.args.get("owner_id")).strip()
        else ctx.resolve_timer_owner(ctx.company_id, ctx.actor, ctx.args)
    )
    raw_iv_ns = ctx.args.get("interval_ns")
    raw_iv_sec = ctx.args.get("interval_seconds")
    resolved_iv: int | None = None
    if raw_iv_ns is not None:
        resolved_iv = int(raw_iv_ns)
    elif raw_iv_sec is not None:
        resolved_iv = int(raw_iv_sec) * 1_000_000_000
    inferred_kind = str(
        ctx.args.get("timer_kind")
        or ("schedule" if resolved_iv is not None else "follow_up")
    )
    tmr = timers.create_timer(
        ctx.conn,
        ctx.company_id,
        owner_id=owner_id,
        timer_kind=inferred_kind,
        label=str(ctx.args["label"]),
        created_by=ctx.actor.principal_id,
        due_at_ns=(
            int(ctx.args["due_at_ns"])
            if ctx.args.get("due_at_ns") is not None
            else None
        ),
        delay_seconds=(
            int(ctx.args["delay_seconds"])
            if ctx.args.get("delay_seconds") is not None
            else None
        ),
        interval_ns=resolved_iv,
        payload=ctx.args.get("payload"),
        note=ctx.args.get("note"),
        timer_id=ctx.args.get("timer_id"),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"timer": tmr})


def _handle_timer_cancel(ctx: CoreDispatchContext) -> CoreDispatchResult:
    tmr = timers.cancel_timer(
        ctx.conn,
        ctx.company_id,
        str(ctx.args["timer_id"]),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"timer": tmr})


def _handle_timer_list(ctx: CoreDispatchContext) -> CoreDispatchResult:
    req_owner = str(ctx.args.get("owner_id") or "").strip() or None
    if ctx.actor.kind == "agent":
        can_manage_all = access.evaluate_grant(
            ctx.conn,
            ctx.company_id,
            ctx.actor.principal_id,
            "timer.create",
            "timer:*",
            now_ns=ctx.now_ns,
        )
        if req_owner and req_owner != ctx.actor.principal_id:
            if not (
                can_manage_all
                or access.evaluate_grant(
                    ctx.conn,
                    ctx.company_id,
                    ctx.actor.principal_id,
                    "timer.create",
                    f"timer:{req_owner}",
                    now_ns=ctx.now_ns,
                )
            ):
                raise AuthorizationRefused(
                    f"Principal '{ctx.actor.principal_id}' is not authorized to list timers for '{req_owner}'"
                )
            list_owner: str | None = req_owner
        elif req_owner:
            list_owner = req_owner
        elif can_manage_all:
            list_owner = None
        else:
            list_owner = ctx.actor.principal_id
    else:
        list_owner = req_owner
    return CoreDispatchResult(
        data={
            "timers": timers.list_timers(
                ctx.conn,
                ctx.company_id,
                owner_id=list_owner,
                status=ctx.args.get("status"),
                timer_kind=ctx.args.get("timer_kind"),
            )
        }
    )


def _handle_subscription_upsert(ctx: CoreDispatchContext) -> CoreDispatchResult:
    sub_agent = (
        str(ctx.args["agent_id"]).strip()
        if ctx.args.get("agent_id") is not None
        and str(ctx.args.get("agent_id")).strip()
        else ctx.resolve_subscription_agent(ctx.company_id, ctx.actor, ctx.args)
    )
    sub = events.upsert_subscription(
        ctx.conn,
        ctx.company_id,
        agent_id=sub_agent,
        label=str(ctx.args["label"]),
        topic_pattern=str(ctx.args["topic_pattern"]),
        created_by=ctx.actor.principal_id,
        subscription_id=ctx.args.get("subscription_id"),
        resource_filter=ctx.args.get("resource_filter"),
        enabled=bool(ctx.args.get("enabled", True)),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"subscription": sub})


def _handle_subscription_disable(ctx: CoreDispatchContext) -> CoreDispatchResult:
    sub = events.disable_subscription(
        ctx.conn,
        ctx.company_id,
        str(ctx.args["subscription_id"]),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"subscription": sub})


def _handle_subscription_list(ctx: CoreDispatchContext) -> CoreDispatchResult:
    req_agent = str(ctx.args.get("agent_id") or "").strip() or None
    if ctx.actor.kind == "agent":
        can_manage_all_subs = access.evaluate_grant(
            ctx.conn,
            ctx.company_id,
            ctx.actor.principal_id,
            "subscription.upsert",
            "subscription:*",
            now_ns=ctx.now_ns,
        )
        if req_agent and req_agent != ctx.actor.principal_id:
            if not (
                can_manage_all_subs
                or access.evaluate_grant(
                    ctx.conn,
                    ctx.company_id,
                    ctx.actor.principal_id,
                    "subscription.upsert",
                    f"subscription:{req_agent}",
                    now_ns=ctx.now_ns,
                )
            ):
                raise AuthorizationRefused(
                    f"Principal '{ctx.actor.principal_id}' is not authorized to list subscriptions for '{req_agent}'"
                )
            list_agent: str | None = req_agent
        elif req_agent:
            list_agent = req_agent
        elif can_manage_all_subs:
            list_agent = None
        else:
            list_agent = ctx.actor.principal_id
    else:
        list_agent = req_agent
    return CoreDispatchResult(
        data={
            "subscriptions": events.list_subscriptions(
                ctx.conn,
                ctx.company_id,
                agent_id=list_agent,
            )
        }
    )


def _handle_desk_deferred(ctx: CoreDispatchContext) -> CoreDispatchResult:
    desk_raw = ctx.principal.get("desk_path")
    if not desk_raw:
        raise DomainRefused("Caller principal has no assigned private Desk")
    desk_root = desk_fs.resolve_desk_root(ctx.store_dir, str(desk_raw))
    if ctx.action == "desk.read":
        if "path" not in ctx.args or not isinstance(ctx.args["path"], str):
            raise DomainRefused("desk.read requires string path")
    elif ctx.action == "desk.write":
        if "path" not in ctx.args or not isinstance(ctx.args["path"], str):
            raise DomainRefused("desk.write requires string path")
        if "content" not in ctx.args or not isinstance(ctx.args["content"], str):
            raise DomainRefused("desk.write requires string content")
    elif ctx.action == "desk.delete":
        if "path" not in ctx.args or not isinstance(ctx.args["path"], str):
            raise DomainRefused("desk.delete requires string path")
    elif ctx.action == "desk.search":
        if "query" not in ctx.args or not isinstance(ctx.args["query"], str):
            raise DomainRefused("desk.search requires string query")
    return CoreDispatchResult(deferred_kind="desk", desk_root=desk_root)


def _handle_desk_rollback_memory(ctx: CoreDispatchContext) -> CoreDispatchResult:
    if ctx.actor.kind != "board":
        raise AuthorizationRefused(
            "Only Board principals may execute desk.rollback_memory"
        )
    target_agent_id = str(ctx.args.get("agent_id") or "").strip()
    if not target_agent_id:
        raise DomainRefused("desk.rollback_memory requires non-empty agent_id")
    version_id = git_helper.validate_git_ref(
        str(ctx.args.get("version_id") or "").strip(), label="version_id"
    )
    _ = version_id
    reason = str(ctx.args.get("reason") or "").strip()
    if not reason:
        raise DomainRefused("desk.rollback_memory requires a non-empty reason")
    target = access.get_principal(ctx.conn, ctx.company_id, target_agent_id)
    if target["kind"] != "agent":
        raise DomainRefused(f"Target principal '{target_agent_id}' is not an agent")
    desk_raw = str(target.get("desk_path") or "").strip()
    if not desk_raw:
        raise DomainRefused(f"Agent '{target_agent_id}' has no assigned private Desk")
    running = inbox.list_inbox(
        ctx.conn, ctx.company_id, agent_id=target_agent_id, states=("running",)
    )
    if running:
        raise ConflictRefused(
            f"Cannot roll back Desk memory for '{target_agent_id}' while a shift is actively running"
        )
    in_flight_rb = ctx.conn.execute(
        """SELECT 1 FROM gateway_call
            WHERE company_id = ?
              AND action = 'desk.rollback_memory'
              AND resource_ref = ?
              AND effect_state = 'prepared'
            LIMIT 1""",
        (ctx.company_id, f"desk:{target_agent_id}"),
    ).fetchone()
    if in_flight_rb is not None:
        raise ConflictRefused(
            f"A Desk memory rollback is already in progress for '{target_agent_id}'"
        )
    desk_root = desk_fs.resolve_desk_root(
        ctx.store_dir, desk_raw, principal_id=target_agent_id
    )
    return CoreDispatchResult(deferred_kind="desk", desk_root=desk_root)


def _handle_skill_propose(ctx: CoreDispatchContext) -> CoreDispatchResult:
    desk_raw = ctx.principal.get("desk_path")
    desk_root = (
        desk_fs.resolve_desk_root(ctx.store_dir, str(desk_raw)) if desk_raw else None
    )
    run_ctx = (
        inbox.get_active_run_context(ctx.conn, ctx.company_id, ctx.actor.run_id)
        if ctx.actor.kind == "agent" and ctx.actor.run_id
        else None
    )
    apr = interactions.propose_skill_artifact(
        ctx.conn,
        ctx.company_id,
        requester_id=ctx.actor.principal_id,
        slug=str(ctx.args["slug"]),
        delta_kind=str(ctx.args["delta_kind"]),
        audience_scope=str(ctx.args["audience_scope"]),
        channel_id=ctx.args.get("channel_id"),
        title=str(ctx.args["title"]),
        description=str(ctx.args["description"]),
        instructions=str(ctx.args.get("instructions") or ""),
        source_episode_refs=ctx.args.get("source_episode_refs") or (),
        negative_triggers=ctx.args.get("negative_triggers") or (),
        falsification_criteria=ctx.args.get("falsification_criteria") or (),
        scrub_fn=ctx.vault.scrub_text,
        desk_root=desk_root,
        store_dir=ctx.store_dir,
        correlation_id=(
            str(run_ctx["correlation_id"]) if run_ctx is not None else None
        ),
        causation_id=(str(run_ctx["event_id"]) if run_ctx is not None else None),
        loop_depth=(int(run_ctx["loop_depth"]) if run_ctx is not None else 0),
        now_ns=ctx.now_ns,
    )
    return CoreDispatchResult(data={"approval": apr})


def _handle_skill_rollback(ctx: CoreDispatchContext) -> CoreDispatchResult:
    rb = interactions.rollback_skill_artifact(
        ctx.conn,
        ctx.company_id,
        slug=str(ctx.args["slug"]),
        expected_revision=int(ctx.args["expected_revision"]),
        actor_id=ctx.actor.principal_id,
        reason=str(ctx.args["reason"]),
        now_ns=ctx.now_ns,
    )
    sync_ids = tuple(
        str(ag["principal_id"])
        for ag in access.list_principals(
            ctx.conn, ctx.company_id, kind="agent", status="active"
        )
    )
    return CoreDispatchResult(data=rb, sync_principals=sync_ids)


def _handle_domain_projection_deferred(ctx: CoreDispatchContext) -> CoreDispatchResult:
    _ = str(ctx.args["domain_name"])
    _ = str(ctx.args["projection_id"])
    return CoreDispatchResult(deferred_kind="domain_projection")


def _handle_ledger_read(ctx: CoreDispatchContext) -> CoreDispatchResult:
    return CoreDispatchResult(
        data={
            "balances": ledger.read_account_balances(ctx.conn, ctx.company_id),
            "entries": ledger.list_journal_entries(
                ctx.conn, ctx.company_id, limit=int(ctx.args.get("limit") or 100)
            ),
        }
    )


def _handle_reconcile_outbox_deferred(_ctx: CoreDispatchContext) -> CoreDispatchResult:
    return CoreDispatchResult(deferred_kind="reconcile_outbox")


CORE_ACTION_HANDLERS: dict[str, CoreHandler] = {
    "company.status": _handle_company_status,
    "principal.list": _handle_principal_list,
    "principal.hire": _handle_principal_hire,
    "principal.role_change": _handle_principal_role_change,
    "principal.retire": _handle_principal_retire,
    "principal.update_runtime_binding": _handle_principal_update_runtime_binding,
    "role.create": _handle_role_create,
    "role.list": _handle_role_list,
    "grant.issue": _handle_grant_issue,
    "grant.revoke": _handle_grant_revoke,
    "pause.activate": _handle_pause_activate,
    "pause.release": _handle_pause_release,
    "pause.list": _handle_pause_list,
    "channel.create": _handle_channel_create,
    "channel.list": _handle_channel_list,
    "channel.post": _handle_channel_post,
    "channel.read": _handle_channel_read,
    "artifact.publish": _handle_artifact_publish,
    "artifact.read": _handle_artifact_read,
    "artifact.list": _handle_artifact_list,
    "artifact.transfer": _handle_artifact_transfer,
    "approval.create": _handle_approval_create,
    "approval.decide": _handle_approval_decide,
    "approval.list": _handle_approval_list,
    "timer.create": _handle_timer_create,
    "timer.cancel": _handle_timer_cancel,
    "timer.list": _handle_timer_list,
    "subscription.upsert": _handle_subscription_upsert,
    "subscription.disable": _handle_subscription_disable,
    "subscription.list": _handle_subscription_list,
    "desk.read": _handle_desk_deferred,
    "desk.write": _handle_desk_deferred,
    "desk.list": _handle_desk_deferred,
    "desk.delete": _handle_desk_deferred,
    "desk.search": _handle_desk_deferred,
    "desk.rollback_memory": _handle_desk_rollback_memory,
    "skill.propose": _handle_skill_propose,
    "skill.rollback": _handle_skill_rollback,
    "domain.projection.read": _handle_domain_projection_deferred,
    "ledger.read": _handle_ledger_read,
    "reconcile.outbox": _handle_reconcile_outbox_deferred,
}

__all__ = [
    "CORE_ACTION_HANDLERS",
    "CoreDispatchContext",
    "CoreDispatchResult",
    "CoreHandler",
]

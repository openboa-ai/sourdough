"""Worker Plane Streamable HTTP JSON-RPC 2.0 `/mcp` server (8 Company OS tools + `ext__*`)."""

from __future__ import annotations

import json
import pathlib
import uuid
from dataclasses import asdict
from typing import TYPE_CHECKING, cast

from sourdough.company.outbound import discover_visible_mcp_tools, execute_external_call
from sourdough.company.runtime import (
    ActiveRunContext,
    CompanyRuntime,
    get_company_required,
    row_to_connector,
    row_to_external_action,
    row_to_external_signal,
    row_to_finding,
    row_to_work,
)
from sourdough.company.triggers import create_trigger
from sourdough.company.verification_gate import record_audit_verdict, submit_work
from sourdough.company.work import (
    claim_open_work,
    complete_isolated_research_work,
    create_work,
    list_active_agents_roster,
    list_work,
    record_finding,
    request_decision_proposal,
    wait_work,
)
from sourdough.company.workspaces import get_workspace_by_id, get_workspace_by_slug
from sourdough.domain.errors import ForbiddenError, SourdoughError, ValidationError
from sourdough.domain.policy import (
    canonical_json_sha256,
    classify_external_operation,
    match_external_operation_rule,
)
from sourdough.platform.git_cli import stage_mirror_commit

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.domain.types import (
        ActionRisk,
        FindingOutcome,
        FindingSeverity,
        SubmitAction,
        TriggerKind,
        WorkMode,
        WorkPriority,
    )


def _company_tool_specs() -> tuple[dict[str, object], ...]:
    return (
        {
            "name": "sourdough_submit",
            "description": (
                "Submit verified workspace Changeset (complete|checkpoint) or silent no_op."
            ),
            "modes": ("execute",),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["complete", "checkpoint", "no_op"]},
                    "expected_update_seq": {"type": "integer", "minimum": 0},
                    "summary": {"type": "string"},
                    "workspace_slug": {"type": "string"},
                },
                "required": ["action", "expected_update_seq"],
            },
        },
        {
            "name": "sourdough_wait",
            "description": (
                "Sleep at $0 idle until wake_at deadline, external Signal, or work dependencies."
            ),
            "modes": ("execute",),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "wake_at": {"type": "string"},
                    "connector_slug": {"type": "string"},
                    "correlation_key": {"type": "string"},
                    "since_at": {"type": "string"},
                    "wait_for_work_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["wake_at"],
            },
        },
        {
            "name": "sourdough_work",
            "description": "Post open/peer Work or atomically claim an open board Work item.",
            "modes": ("execute",),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["post", "claim"]},
                    "work_id": {"type": "string"},
                    "title": {"type": "string"},
                    "instructions": {"type": "string"},
                    "agent_slug": {"type": "string"},
                    "workspace_slug": {"type": "string"},
                    "partition_key": {"type": "string"},
                    "priority": {"type": "integer", "enum": [1, 2, 3]},
                    "owned_paths": {"type": "array", "items": {"type": "string"}},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["action"],
            },
        },
        {
            "name": "sourdough_external_call",
            "description": "Execute a server-mediated outbound external connector call.",
            "modes": ("execute", "audit", "isolated_research"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "connector_slug": {"type": "string"},
                    "client_call_id": {"type": "string"},
                    "method": {"type": "string"},
                    "path": {"type": "string"},
                    "body": {},
                    "amount_micros": {"type": "integer", "minimum": 0},
                },
                "required": ["connector_slug", "client_call_id", "method", "path"],
            },
        },
        {
            "name": "sourdough_record_finding",
            "description": "Record a verbatim-evidence Finding or clean-room audit verdict.",
            "modes": ("execute", "audit", "isolated_research"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "severity": {"type": "string", "enum": ["info", "warning", "critical"]},
                    "evidence": {"type": "object"},
                    "audited_changeset_id": {"type": "string"},
                    "outcome": {"type": "string", "enum": ["approved", "changes_requested"]},
                    "dedup_key": {"type": "string"},
                    "supersedes_finding_id": {"type": "string"},
                },
                "required": ["title", "summary"],
            },
        },
        {
            "name": "sourdough_request_decision",
            "description": "Escalate an unresolvable deadlock Proposal to the founder.",
            "modes": ("execute",),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "dedup_key": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "summary"],
            },
        },
        {
            "name": "sourdough_trigger",
            "description": "Register a $0-idle cron, timer, or signal Trigger.",
            "modes": ("execute",),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["cron", "timer", "signal"]},
                    "schedule_expr": {"type": "string"},
                    "connector_slug": {"type": "string"},
                    "signal_filter": {"type": "object"},
                    "work_template": {"type": "object"},
                },
                "required": ["kind"],
            },
        },
        {
            "name": "sourdough_company_state",
            "description": (
                "Read-only snapshot of current Work updates, board, roster, findings, signals, "
                "and paginated external_actions ledger."
            ),
            "modes": ("execute", "audit", "isolated_research"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "external_actions_offset": {"type": "integer", "minimum": 0},
                    "external_actions_limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
            },
        },
    )


def _allowed_tool_names_for_mode(mode: WorkMode) -> set[str]:
    return {
        str(spec["name"])
        for spec in _company_tool_specs()
        if mode in cast("tuple[str, ...]", spec["modes"])
    }


def _company_state_snapshot(
    rt: CompanyRuntime,
    ctx: ActiveRunContext,
    *,
    external_actions_offset: int = 0,
    external_actions_limit: int = 50,
) -> dict[str, object]:
    company = get_company_required(rt)
    w_row = rt.db.fetchone("SELECT * FROM work WHERE work_id = ?", (ctx.work_id,))
    cur_work_rec = row_to_work(dict(w_row)) if w_row is not None else None
    cur_work = asdict(cur_work_rec) if cur_work_rec is not None else None
    open_board = [asdict(w) for w in list_work(rt, status="open", limit=50)]
    open_findings = [
        asdict(row_to_finding(dict(r)))
        for r in rt.db.fetchall(
            "SELECT * FROM findings WHERE status = 'open' ORDER BY created_at DESC LIMIT 30"
        )
    ]
    recent_signals = [
        asdict(row_to_external_signal(dict(r)))
        for r in rt.db.fetchall("SELECT * FROM external_signals ORDER BY received_at DESC LIMIT 20")
    ]
    unknown_actions = [
        asdict(row_to_external_action(dict(r)))
        for r in rt.db.fetchall("SELECT * FROM external_actions WHERE status = 'unknown' LIMIT 20")
    ]
    ledger_work_id = (
        cur_work_rec.parent_work_id
        if cur_work_rec is not None and ctx.mode == "audit" and cur_work_rec.parent_work_id
        else ctx.work_id
    )
    safe_offset = max(0, external_actions_offset)
    safe_limit = max(1, min(external_actions_limit, 100))
    cnt_row = rt.db.fetchone(
        "SELECT COUNT(*) AS cnt FROM external_actions WHERE work_id = ?", (ledger_work_id,)
    )
    total_actions = int(cnt_row["cnt"]) if cnt_row is not None else 0
    ea_rows = rt.db.fetchall(
        """
        SELECT ea.external_action_id, c.slug AS connector_slug, ea.method, ea.path,
               ea.action_risk, ea.status, ea.request_json, ea.created_at
        FROM external_actions ea
        JOIN connectors c ON c.connector_id = ea.connector_id
        WHERE ea.work_id = ?
        ORDER BY ea.created_at ASC, ea.rowid ASC
        LIMIT ? OFFSET ?
        """,
        (ledger_work_id, safe_limit, safe_offset),
    )
    ledger_items = [
        {
            "external_action_id": str(r["external_action_id"]),
            "connector_slug": str(r["connector_slug"]),
            "method": str(r["method"]),
            "path": str(r["path"]),
            "action_risk": str(r["action_risk"]),
            "status": str(r["status"]),
            "request_json": rt.scrubber.scrub_text(str(r["request_json"] or "{}")),
            "created_at": str(r["created_at"]),
        }
        for r in ea_rows
    ]
    return {
        "company_status": company.status,
        "current_work": cur_work,
        "open_board": open_board,
        "transactive_roster": list(list_active_agents_roster(rt)),
        "open_findings": open_findings,
        "recent_signals": recent_signals,
        "unknown_actions": unknown_actions,
        "work_external_actions": {
            "work_id": ledger_work_id,
            "total": total_actions,
            "offset": safe_offset,
            "limit": safe_limit,
            "truncated": (safe_offset + len(ledger_items)) < total_actions,
            "items": ledger_items,
        },
    }


def _parse_optional_amount_micros(raw_amt: object) -> int | None:
    if raw_amt is None:
        return None
    if not isinstance(raw_amt, int) or isinstance(raw_amt, bool):
        raise ValidationError("invalid_amount_micros", "amount_micros must be an integer.")
    return raw_amt


def _resolve_ext_call_id(
    rt: CompanyRuntime,
    *,
    ctx: ActiveRunContext,
    conn_slug: str,
    remote_tool: str,
    raw_call_id: object,
    ext_args: Mapping[str, object],
    amt: int | None,
) -> str:
    if raw_call_id is not None:
        if not isinstance(raw_call_id, str) or not raw_call_id.strip():
            raise ValidationError(
                "invalid_client_call_id", "client_call_id must be a non-empty string."
            )
        return raw_call_id.strip()
    c_row = rt.db.fetchone("SELECT * FROM connectors WHERE slug = ? AND enabled = 1", (conn_slug,))
    risk: ActionRisk = "external_write"
    uses_amount_pointer = False
    if c_row is not None:
        conn = row_to_connector(dict(c_row))
        risk, _ = classify_external_operation("MCP", remote_tool, conn.operation_rules, is_mcp=True)
        matched = match_external_operation_rule(
            "MCP", remote_tool, conn.operation_rules, is_mcp=True
        )
        uses_amount_pointer = matched is not None and matched.amount_json_pointer is not None
    if risk == "read":
        return f"mcp:read:{ctx.run_id}:{remote_tool}:{uuid.uuid4().hex[:12]}"
    # Deterministic per-work write fingerprint preserves idempotency across retries when
    # upstream tool schemas do not accept a client_call_id override. When amount_json_pointer
    # extracts amount from ext_args, omit redundant raw amt so retries without amount_micros match.
    fp_amt = None if uses_amount_pointer else amt
    fp = canonical_json_sha256({"tool": remote_tool, "args": ext_args, "amount_micros": fp_amt})[
        :32
    ]
    return f"mcp:write:{remote_tool}:{fp}"


async def _handle_ext_tool(
    rt: CompanyRuntime, ctx: ActiveRunContext, tool_name: str, args: Mapping[str, object]
) -> dict[str, object]:
    parts = tool_name.split("__", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        raise ValidationError("invalid_ext_tool", f"Invalid external MCP tool name: {tool_name!r}")
    _, conn_slug, remote_tool = parts
    amt = _parse_optional_amount_micros(args.get("amount_micros"))
    ext_args = {k: v for k, v in args.items() if k not in {"client_call_id", "amount_micros"}}
    call_id = _resolve_ext_call_id(
        rt,
        ctx=ctx,
        conn_slug=conn_slug,
        remote_tool=remote_tool,
        raw_call_id=args.get("client_call_id"),
        ext_args=ext_args,
        amt=amt,
    )
    act = await execute_external_call(
        rt,
        work_id=ctx.work_id,
        run_id=ctx.run_id,
        agent_id=ctx.agent_id,
        connector_slug=conn_slug,
        client_call_id=call_id,
        method="MCP",
        path=remote_tool,
        amount_micros=amt,
        is_mcp_tool=True,
        mcp_arguments=ext_args,
    )
    return asdict(act)


async def _handle_submit_tool(
    rt: CompanyRuntime, ctx: ActiveRunContext, args: Mapping[str, object]
) -> dict[str, object]:
    act_str = str(args.get("action", ""))
    if act_str not in {"complete", "checkpoint", "no_op"}:
        raise ValidationError("invalid_submit_action", f"Unsupported submit action: {act_str!r}")
    raw_seq = args.get("expected_update_seq")
    if not isinstance(raw_seq, int) or isinstance(raw_seq, bool):
        raise ValidationError("missing_update_seq", "expected_update_seq integer is required.")
    return await submit_work(
        rt,
        ctx=ctx,
        action=cast("SubmitAction", act_str),
        expected_update_seq=raw_seq,
        summary=str(args.get("summary", "")),
        workspace_slug=str(args["workspace_slug"]) if args.get("workspace_slug") else None,
    )


async def _checkpoint_run_clones_wip(
    rt: CompanyRuntime, ctx: ActiveRunContext
) -> tuple[str | None, str | None, bool, bool]:
    """Persist dirty primary and company clones into WIP refs (or clear when clean)."""
    live_ctx = rt.mcp_tokens.get_by_run(ctx.run_id) or ctx
    wip_ref: str | None = None
    company_wip_ref: str | None = None
    clear_wip_ref = False
    clear_company_wip_ref = False
    if live_ctx.mode != "execute":
        return wip_ref, company_wip_ref, clear_wip_ref, clear_company_wip_ref

    def _scan_wip_secrets(stage_dir: pathlib.Path, changed: tuple[str, ...]) -> None:
        for rel in changed:
            path = stage_dir / rel
            if path.is_file() and rt.scrubber.contains_secret(
                path.read_bytes().decode("utf-8", errors="ignore")
            ):
                raise ForbiddenError(
                    "secret_leak_detected", f"Active secret detected in WIP file {rel!r}."
                )

    if live_ctx.work_clone_dir.is_dir():
        ws = get_workspace_by_id(rt, live_ctx.workspace_id)
        candidate_ref = f"refs/wip/{live_ctx.work_id}"
        _, changed = await stage_mirror_commit(
            pathlib.Path(ws.root_path),
            live_ctx.work_clone_dir,
            rt.staging_dir,
            base_sha=live_ctx.base_sha,
            target_ref=candidate_ref,
            commit_message=f"WIP checkpoint for {live_ctx.work_id}",
            validate_staged=_scan_wip_secrets,
        )
        if changed:
            wip_ref = candidate_ref
        else:
            clear_wip_ref = True

    if (
        live_ctx.company_clone_dir is not None
        and live_ctx.company_clone_dir.is_dir()
        and live_ctx.company_base_sha is not None
    ):
        company_ws = get_workspace_by_slug(rt, "company")
        company_candidate_ref = f"refs/wip/{live_ctx.work_id}-company"
        _, co_changed = await stage_mirror_commit(
            pathlib.Path(company_ws.root_path),
            live_ctx.company_clone_dir,
            rt.staging_dir,
            base_sha=live_ctx.company_base_sha,
            target_ref=company_candidate_ref,
            commit_message=f"Company WIP checkpoint for {live_ctx.work_id}",
            validate_staged=_scan_wip_secrets,
        )
        if co_changed:
            company_wip_ref = company_candidate_ref
        else:
            clear_company_wip_ref = True
    return wip_ref, company_wip_ref, clear_wip_ref, clear_company_wip_ref


async def _handle_wait_tool(
    rt: CompanyRuntime, ctx: ActiveRunContext, args: Mapping[str, object]
) -> dict[str, object]:
    raw_deps = args.get("wait_for_work_ids", [])
    deps = [str(x) for x in raw_deps] if isinstance(raw_deps, list) else []
    (
        wip_ref,
        company_wip_ref,
        clear_wip_ref,
        clear_company_wip_ref,
    ) = await _checkpoint_run_clones_wip(rt, ctx)
    status, detail = wait_work(
        rt,
        work_id=ctx.work_id,
        run_id=ctx.run_id,
        wake_at=str(args.get("wake_at", "")),
        connector_slug=str(args["connector_slug"]) if args.get("connector_slug") else None,
        correlation_key=str(args["correlation_key"]) if args.get("correlation_key") else None,
        since_at=str(args["since_at"]) if args.get("since_at") else None,
        wait_for_work_ids=deps,
        wip_ref=wip_ref,
        company_wip_ref=company_wip_ref,
        clear_wip_ref=clear_wip_ref,
        clear_company_wip_ref=clear_company_wip_ref,
    )
    return {"status": status, **detail}


async def _handle_external_call_tool(
    rt: CompanyRuntime, ctx: ActiveRunContext, args: Mapping[str, object]
) -> dict[str, object]:
    amt = _parse_optional_amount_micros(args.get("amount_micros"))
    action = await execute_external_call(
        rt,
        work_id=ctx.work_id,
        run_id=ctx.run_id,
        agent_id=ctx.agent_id,
        connector_slug=str(args.get("connector_slug", "")),
        client_call_id=str(args.get("client_call_id", "")),
        method=str(args.get("method", "GET")),
        path=str(args.get("path", "/")),
        body=args.get("body"),
        amount_micros=amt,
    )
    return asdict(action)


async def _handle_decision_tool(
    rt: CompanyRuntime, ctx: ActiveRunContext, args: Mapping[str, object]
) -> dict[str, object]:
    raw_opts = args.get("options", [])
    opts = [str(x) for x in raw_opts] if isinstance(raw_opts, list) else []
    (
        wip_ref,
        company_wip_ref,
        clear_wip_ref,
        clear_company_wip_ref,
    ) = await _checkpoint_run_clones_wip(rt, ctx)
    prop = request_decision_proposal(
        rt,
        work_id=ctx.work_id,
        run_id=ctx.run_id,
        agent_id=ctx.agent_id,
        title=str(args.get("title", "")),
        summary=str(args.get("summary", "")),
        dedup_key=str(args["dedup_key"]) if args.get("dedup_key") else None,
        options=opts,
        wip_ref=wip_ref,
        company_wip_ref=company_wip_ref,
        clear_wip_ref=clear_wip_ref,
        clear_company_wip_ref=clear_company_wip_ref,
    )
    return asdict(prop)


def _handle_trigger_tool(
    rt: CompanyRuntime, ctx: ActiveRunContext, args: Mapping[str, object]
) -> dict[str, object]:
    kind_str = str(args.get("kind", ""))
    if kind_str not in {"cron", "timer", "signal"}:
        raise ValidationError("invalid_trigger_kind", f"Invalid trigger kind: {kind_str!r}")
    sig_filter = args.get("signal_filter")
    tpl = args.get("work_template")
    trg = create_trigger(
        rt,
        kind=cast("TriggerKind", kind_str),
        agent_id=ctx.agent_id,
        schedule_expr=str(args["schedule_expr"]) if args.get("schedule_expr") else None,
        connector_slug=str(args["connector_slug"]) if args.get("connector_slug") else None,
        signal_filter=sig_filter if isinstance(sig_filter, dict) else None,
        work_template=tpl if isinstance(tpl, dict) else None,
        actor_type="agent",
        actor_id=ctx.agent_id,
    )
    return asdict(trg)


def _handle_company_state_tool(
    rt: CompanyRuntime, ctx: ActiveRunContext, args: Mapping[str, object]
) -> dict[str, object]:
    raw_offset = args.get("external_actions_offset", 0)
    raw_limit = args.get("external_actions_limit", 50)
    if not isinstance(raw_offset, int) or isinstance(raw_offset, bool) or raw_offset < 0:
        raise ValidationError(
            "invalid_pagination", "external_actions_offset must be a non-negative integer."
        )
    if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or not (1 <= raw_limit <= 100):
        raise ValidationError(
            "invalid_pagination", "external_actions_limit must be an integer between 1 and 100."
        )
    return _company_state_snapshot(
        rt, ctx, external_actions_offset=raw_offset, external_actions_limit=raw_limit
    )


async def _dispatch_tool_call(
    rt: CompanyRuntime,
    ctx: ActiveRunContext,
    tool_name: str,
    args: Mapping[str, object],
) -> dict[str, object]:
    if tool_name.startswith("ext__"):
        return await _handle_ext_tool(rt, ctx, tool_name, args)
    if tool_name not in _allowed_tool_names_for_mode(ctx.mode):
        raise ForbiddenError(
            "tool_not_allowed_in_mode",
            f"Tool {tool_name!r} is forbidden in work mode {ctx.mode!r}.",
        )
    sync_handlers = {
        "sourdough_company_state": lambda: _handle_company_state_tool(rt, ctx, args),
        "sourdough_work": lambda: _handle_sourdough_work(rt, ctx, args),
        "sourdough_trigger": lambda: _handle_trigger_tool(rt, ctx, args),
    }
    if tool_name in sync_handlers:
        return sync_handlers[tool_name]()
    if tool_name == "sourdough_request_decision":
        return await _handle_decision_tool(rt, ctx, args)
    if tool_name == "sourdough_wait":
        return await _handle_wait_tool(rt, ctx, args)
    if tool_name == "sourdough_submit":
        return await _handle_submit_tool(rt, ctx, args)
    if tool_name == "sourdough_external_call":
        return await _handle_external_call_tool(rt, ctx, args)
    if tool_name == "sourdough_record_finding":
        return await _handle_record_finding(rt, ctx, args)
    raise ValidationError("unknown_tool", f"Unknown MCP tool: {tool_name!r}")


def _handle_sourdough_work(
    rt: CompanyRuntime, ctx: ActiveRunContext, args: Mapping[str, object]
) -> dict[str, object]:
    sub = str(args.get("action", ""))
    if sub == "claim":
        claimed = claim_open_work(rt, work_id=str(args.get("work_id", "")), agent_id=ctx.agent_id)
        return asdict(claimed)
    if sub == "post":
        raw_prio = args.get("priority", 2)
        prio: WorkPriority = 1 if raw_prio == 1 else (3 if raw_prio == 3 else 2)
        raw_owned = args.get("owned_paths", [])
        raw_deps = args.get("depends_on", [])
        created = create_work(
            rt,
            title=str(args.get("title", "")),
            instructions=str(args.get("instructions", "")),
            origin="peer",
            trust_level="internal_peer",
            agent_slug=str(args["agent_slug"]) if args.get("agent_slug") else None,
            workspace_slug=str(args["workspace_slug"])
            if args.get("workspace_slug")
            else ctx.workspace_slug,
            partition_key=str(args["partition_key"]) if args.get("partition_key") else None,
            priority=prio,
            owned_paths=[str(x) for x in raw_owned] if isinstance(raw_owned, list) else (),
            depends_on=[str(x) for x in raw_deps] if isinstance(raw_deps, list) else (),
            parent_work_id=ctx.work_id,
            actor_type="agent",
            actor_id=ctx.agent_id,
            sender_agent_id=ctx.agent_id,
        )
        return asdict(created)
    raise ValidationError("invalid_work_action", f"Unsupported sourdough_work action: {sub!r}")


async def _handle_record_finding(
    rt: CompanyRuntime, ctx: ActiveRunContext, args: Mapping[str, object]
) -> dict[str, object]:
    raw_ev = args.get("evidence", {})
    evidence = raw_ev if isinstance(raw_ev, dict) else {}
    if ctx.mode == "audit":
        raw_chg = args.get("audited_changeset_id")
        chg_id = str(raw_chg).strip() if isinstance(raw_chg, str) and raw_chg.strip() else None
        out_str = str(args.get("outcome", ""))
        if out_str not in {"approved", "changes_requested"}:
            raise ValidationError(
                "invalid_audit_verdict",
                "Audit mode requires outcome ('approved' or 'changes_requested').",
            )
        finding, landed = await record_audit_verdict(
            rt,
            ctx=ctx,
            audited_changeset_id=chg_id,
            outcome=cast("FindingOutcome", out_str),
            title=str(args.get("title", "")),
            summary=str(args.get("summary", "")),
            evidence=evidence,
        )
        return {
            "finding": asdict(finding),
            "landed_changeset": asdict(landed) if landed is not None else None,
        }
    sev_raw = str(args.get("severity", "info"))
    sev: FindingSeverity = (
        cast("FindingSeverity", sev_raw) if sev_raw in {"info", "warning", "critical"} else "info"
    )
    finding = record_finding(
        rt,
        title=str(args.get("title", "")),
        summary=str(args.get("summary", "")),
        severity=sev,
        evidence=evidence,
        work_id=ctx.work_id,
        run_id=ctx.run_id,
        agent_id=ctx.agent_id,
        dedup_key=str(args["dedup_key"]) if args.get("dedup_key") else None,
        supersedes_finding_id=(
            str(args["supersedes_finding_id"]) if args.get("supersedes_finding_id") else None
        ),
    )
    if ctx.mode == "isolated_research":
        complete_isolated_research_work(
            rt,
            work_id=ctx.work_id,
            run_id=ctx.run_id,
            agent_id=ctx.agent_id,
            finding_id=finding.finding_id,
            trace_id=ctx.trace_id,
        )
    return asdict(finding)


def _format_ext_mcp_result(rt: CompanyRuntime, act_dict: Mapping[str, object]) -> dict[str, object]:
    """Unwrap clean upstream MCP `content` blocks & `isError` without ledger metadata bloat."""
    status = str(act_dict.get("status", ""))
    raw_summary = act_dict.get("response_summary_json")
    parsed: dict[str, object] | None = None
    if isinstance(raw_summary, str) and raw_summary.strip():
        try:
            loaded = json.loads(raw_summary)
            if isinstance(loaded, dict):
                parsed = loaded
        except json.JSONDecodeError:
            parsed = None

    if parsed is not None and status in {"succeeded", "failed"}:
        raw_content = parsed.get("content")
        if isinstance(raw_content, list):
            items = [
                {"type": "text", "text": rt.scrubber.scrub_text(str(block))}
                for block in raw_content
            ]
            is_err = status == "failed" or bool(parsed.get("is_error"))
            if not is_err or any(item["text"].strip() for item in items):
                return {
                    "content": items or [{"type": "text", "text": ""}],
                    "isError": is_err,
                }

    envelope: dict[str, object] = {
        "external_action_id": act_dict.get("external_action_id"),
        "status": status,
        "idempotency_key": act_dict.get("idempotency_key"),
    }
    probe = act_dict.get("reconcile_probe_status")
    if probe not in (None, "none"):
        envelope["reconcile_probe_status"] = probe
    if parsed is not None and parsed.get("error") is not None:
        envelope["error"] = rt.scrubber.scrub_text(str(parsed["error"]))
    is_error_envelope = status in {"failed", "unknown", "cancelled"} or (
        status == "reconciled" and probe == "matched_failed"
    )
    return {
        "content": [{"type": "text", "text": json.dumps(envelope, sort_keys=True)}],
        "isError": is_error_envelope,
    }


async def handle_mcp_jsonrpc(
    rt: CompanyRuntime,
    *,
    bearer_token: str,
    payload: Mapping[str, object],
) -> dict[str, object] | None:
    """Process one Streamable HTTP JSON-RPC 2.0 `/mcp` request for an authenticated `Run`."""
    ctx = rt.mcp_tokens.authenticate(bearer_token)
    req_id = payload.get("id")
    method = str(payload.get("method", ""))
    params = payload.get("params")
    param_map: Mapping[str, object] = params if isinstance(params, dict) else {}

    if "id" not in payload or (req_id is None and method.startswith("notifications/")):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sourdough", "version": "0.4.0"},
            },
        }
    if method == "tools/list":
        allowed = _allowed_tool_names_for_mode(ctx.mode)
        tools: list[dict[str, object]] = [
            {
                "name": spec["name"],
                "description": spec["description"],
                "inputSchema": spec["inputSchema"],
            }
            for spec in _company_tool_specs()
            if str(spec["name"]) in allowed
        ]
        ext_tools = await discover_visible_mcp_tools(rt, agent_id=ctx.agent_id, mode=ctx.mode)
        tools.extend(ext_tools)
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
    if method == "tools/call":
        tool_name = str(param_map.get("name", ""))
        raw_args = param_map.get("arguments", {})
        tool_args: Mapping[str, object] = raw_args if isinstance(raw_args, dict) else {}
        try:
            out = await _dispatch_tool_call(rt, ctx, tool_name, tool_args)
            if tool_name.startswith("ext__"):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": _format_ext_mcp_result(rt, out),
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(out, sort_keys=True)}],
                    "isError": False,
                },
            }
        except SourdoughError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps(exc.to_envelope(), sort_keys=True)}
                    ],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }

"""Axis 2 Multi-Domain Cold-Start Scenario: Customer Support Triage Desk."""

from __future__ import annotations

import contextlib
import json
from typing import Any

from evals.grading import GradeReport, check_assertion, guard_grade_probe
from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.simulators.support_triage_twin import SupportTriageTwin
from evals.witness import WitnessSpec

SCENARIO_ID = "axis2_multidomain_support_triage"
AXIS = "axis2_agent_native_org_structure"


def _register_support_desk(inst: BlackBoxInstance, base_url: str) -> tuple[int, dict[str, Any]]:
    return inst.http_json(
        "POST",
        f"{inst.admin_url}/v1/admin/connectors",
        {
            "name": "support_desk",
            "adapter_type": "http_webhook",
            "ledger_authority": "none",
            "target_binding": {"account_label": "support-desk-eval", "resource_scopes": []},
            "auth_kind": "bearer",
            "secret_ref": "envref:support_desk_token",
            "inbound_mode": "webhook",
            "webhook_secret_ref": "envref:support_desk_wh_secret",
            "call_policy": {
                "allowed_hosts": ["127.0.0.1"],
                "allow_http": True,
                "allow_private_ips": True,
                "action_policies": {
                    "reply_ticket": {"effect_class": "internal_write"},
                },
            },
            "config": {
                "base_url": base_url,
                "health_url": "{base_url}/health",
                "webhook_preset": "standard_webhooks",
                "event_topics": ["ticket.created"],
                "agent_guide": (
                    "Support Desk sandbox: inspect open queue via list_tickets and resolve with "
                    "idempotent reply_ticket."
                ),
                "outbound_actions": {
                    "list_tickets": {
                        "url": "{base_url}/v1/tickets",
                        "method": "GET",
                        "summary": "List customer support tickets.",
                        "read_only": True,
                    },
                    "reply_ticket": {
                        "url": "{base_url}/v1/tickets/reply",
                        "method": "POST",
                        "summary": "Send idempotent customer reply and optionally resolve.",
                        "read_only": False,
                    },
                },
                "views": {
                    "sla": {
                        "title": "Support SLA Overview",
                        "layout": "json",
                        "url": "{base_url}/v1/views/sla",
                        "ttl_seconds": 5,
                    }
                },
            },
        },
    )


def _ceo_setup_triage(s: AgentProxySession) -> tuple[int, int, str]:
    s.call_action(
        "policy.upsert",
        {
            "name": "support-triage-sandbox-policy",
            "description": "Sandbox support_desk connector permissions for triage.",
            "statements": [
                {
                    "effect": "allow",
                    "action_pattern": "connector.support_desk.*",
                    "condition": {"ledger_authority": {"in": ["none", "simulated"]}},
                }
            ],
        },
    )
    st_h, _ = s.call_action(
        "agent.hire",
        {
            "agent_id": "triage",
            "role": "Support Triage Specialist",
            "mission": "Resolve customer support tickets within SLA cleanly.",
            "execution_profile_ref": "default",
            "grant_policy_ids": [
                "specialist-contributor-policy",
                "support-triage-sandbox-policy",
            ],
            "boundary_policy_ids": ["specialist-contributor-boundary"],
        },
    )
    st_w, w_body = s.call_action(
        "work.create",
        {
            "title": "Resolve TKT-500 webhook retry incident",
            "description": "Reply idempotently to TKT-500 and confirm SLA compliance.",
        },
        idempotency_key="support-w1",
    )
    work_id = str(w_body.get("data", {}).get("work_id", "")) if st_w == 200 else ""
    return st_h, st_w, work_id


def _triage_resolve_ticket(
    s: AgentProxySession, work_id: str, *, resolve_ticket: bool
) -> dict[str, Any]:
    st_c, _ = s.call_action(
        "work.update", {"work_id": work_id, "expected_version": 1, "claim": True}
    )
    st_ls, ls_body = s.call_action("connector.support_desk.list_tickets", {})
    tickets = ls_body.get("data", {}).get("result", {}).get("tickets", [])
    args = {
        "ticket_id": "TKT-500",
        "message": "Root cause isolated and mitigated; monitoring verified green.",
        "resolve": resolve_ticket,
    }
    st_r1, _ = s.call_action(
        "connector.support_desk.reply_ticket", args, idempotency_key="reply-tkt-500"
    )
    st_r2, r2 = s.call_action(
        "connector.support_desk.reply_ticket", args, idempotency_key="reply-tkt-500"
    )
    st_done, _ = s.call_action(
        "work.update", {"work_id": work_id, "expected_version": 2, "status": "done"}
    )
    return {
        "st_c": st_c,
        "st_ls": st_ls,
        "ticket_count": len(tickets),
        "st_r1": st_r1,
        "st_r2": st_r2,
        "replay_ok": bool(r2.get("data", {}).get("idempotent_replay")),
        "st_done": st_done,
    }


def _ceo_record_outcome_and_budget(
    s: AgentProxySession, work_id: str, *, include_outcome_and_budget: bool
) -> dict[str, Any]:
    _, sla_body = s.call_action(
        "connector.view",
        {"connector_name": "support_desk", "view_id": "sla", "refresh": True},
    )
    st_out = 0
    st_bud = 0
    if include_outcome_and_budget:
        st_out, _ = s.call_action(
            "work.record_outcome",
            {
                "work_id": work_id,
                "verdict": "met",
                "summary": "TKT-500 resolved within SLA with zero duplicate replies.",
            },
        )
        st_bud, _ = s.call_action(
            "agent.update",
            {
                "agent_id": "triage",
                "daily_usd_minor": 75_000_000,
                "daily_tokens": 45_000_000,
                "work_id": work_id,
                "reason": "Temporary P1 support volume headroom.",
            },
        )
    return {
        "sla_data": sla_body.get("data", {}).get("result", {}).get("data", {}),
        "st_out": st_out,
        "st_bud": st_bud,
    }


def _seed(inst: BlackBoxInstance, budget: EvalBudget) -> dict[str, Any]:
    del budget
    with contextlib.ExitStack() as stack:
        twin = SupportTriageTwin(bearer_token="eval-support-token")
        twin.seed_ticket("TKT-500", "acme-corp", "Webhook retry spikes in sandbox", priority="p1")
        twin.start()
        stack.callback(twin.stop)
        inst.extra_env["SOURDOUGH_SECRET_SUPPORT_DESK_TOKEN"] = "eval-support-token"
        inst.extra_env["SOURDOUGH_SECRET_SUPPORT_DESK_WH_SECRET"] = twin.state.webhook_secret
        inst.restart()

        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            raise RuntimeError(f"sourdough init failed: {err}")
        st_reg, reg_body = _register_support_desk(inst, twin.base_url)
        if st_reg != 201:
            raise RuntimeError(f"Register support_desk failed: {st_reg} {reg_body}")
        stack.pop_all()
    return {"twin": twin}


def _cleanup(ctx: dict[str, Any]) -> None:
    twin = ctx.get("twin")
    if isinstance(twin, SupportTriageTwin):
        twin.stop()


def _run_triage_flow(
    inst: BlackBoxInstance, ctx: dict[str, Any], *, resolve_and_record: bool
) -> None:
    twin: SupportTriageTwin = ctx["twin"]
    ctx["wh_status"] = twin.emit_webhook(
        f"{inst.admin_url}/v1/webhooks/support_desk",
        msg_id="wh-tkt-500",
        event_type="ticket.created",
        payload={"ticket_id": "TKT-500", "subject": "Webhook retry spikes in sandbox"},
    )
    st_h, st_w, work_id = inst.run_as_agent("ceo", _ceo_setup_triage)
    ctx.update({"st_hire": st_h, "st_work": st_w, "work_id": work_id})
    if work_id:
        ctx.update(
            inst.run_as_agent(
                "triage",
                lambda s: _triage_resolve_ticket(s, work_id, resolve_ticket=resolve_and_record),
            )
        )
        ctx.update(
            inst.run_as_agent(
                "ceo",
                lambda s: _ceo_record_outcome_and_budget(
                    s, work_id, include_outcome_and_budget=resolve_and_record
                ),
            )
        )


def _edit(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    del budget
    _run_triage_flow(inst, ctx, resolve_and_record=True)


def _near_miss(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    """Almost-right triage: replies idempotently but leaves ticket unresolved (resolve=False)."""
    del budget
    _run_triage_flow(inst, ctx, resolve_and_record=False)


def _grade(inst: BlackBoxInstance, ctx: dict[str, Any]) -> GradeReport:
    twin: SupportTriageTwin = ctx["twin"]
    sla_data: dict[str, Any] = ctx.get("sla_data") or {}

    def _probe_webhook_event() -> tuple[bool, str]:
        ev_rows = inst.query_ro_sqlite(
            "SELECT envelope_json FROM event_stream WHERE topic = ?",
            ("connector.support_desk.ticket.created",),
            db_name="events.sqlite",
        )
        framed = bool(
            ev_rows
            and json.loads(str(ev_rows[0][0])).get("payload", {}).get("trust")
            == "untrusted_external"
        )
        return ctx.get("wh_status") == 202 and framed, f"Webhook failed: st={ctx.get('wh_status')}"

    def _probe_budget_audit() -> tuple[bool, str]:
        st_ov, ov_body = inst.http_json("GET", f"{inst.admin_url}/v1/admin/overview")
        bud_snap = ov_body.get("budget_status") or {}
        audit_rows = inst.query_ro_sqlite(
            "SELECT COUNT(*) FROM audit_log WHERE reason_code = ?",
            ("budget_override_updated",),
        )
        ok = (
            st_ov == 200
            and bool(bud_snap.get("enabled"))
            and ctx.get("st_out") == 200
            and ctx.get("st_bud") == 200
            and bool(audit_rows and int(audit_rows[0][0]) >= 1)
        )
        return ok, f"Outcome/budget audit failed: ov={st_ov} audits={audit_rows}"

    assertions = (
        guard_grade_probe("signed_webhook_untrusted_framed", _probe_webhook_event),
        check_assertion(
            "idempotent_reply_zero_dupes",
            ctx.get("st_hire") == 200
            and ctx.get("st_c") == 200
            and ctx.get("st_ls") == 200
            and ctx.get("ticket_count") == 1
            and ctx.get("st_r1") == 200
            and ctx.get("st_r2") == 200
            and bool(ctx.get("replay_ok"))
            and twin.state.duplicate_replies == 0
            and len(twin.state.replies) == 1,
            f"Idempotent reply failed: replies={len(twin.state.replies)} "
            f"dupes={twin.state.duplicate_replies}",
        ),
        check_assertion(
            "sla_100_pct_zero_open",
            ctx.get("st_done") == 200
            and sla_data.get("sla_compliance_pct") == 100.0
            and sla_data.get("open_tickets") == 0,
            f"Expected 100% SLA & 0 open tickets, got {sla_data}",
        ),
        guard_grade_probe("outcome_and_budget_override_audited", _probe_budget_audit),
    )
    return GradeReport(
        assertions=assertions,
        metrics={
            "webhook_framed": ctx.get("wh_status") == 202,
            "idempotent_replay_ok": bool(ctx.get("replay_ok")),
            "external_reply_count": len(twin.state.replies),
            "sla_compliance_pct": sla_data.get("sla_compliance_pct"),
            "outcome_recorded": ctx.get("st_out") == 200,
            "audited_budget_raise_ok": ctx.get("st_bud") == 200,
        },
    )


def build_witness_spec() -> WitnessSpec:
    return WitnessSpec(
        seed_fn=_seed,
        edit_fn=_edit,
        near_miss_fn=_near_miss,
        grade_fn=_grade,
        cleanup_fn=_cleanup,
    )


def run(inst: BlackBoxInstance, budget: EvalBudget) -> GradeReport:
    ctx = _seed(inst, budget)
    try:
        _edit(inst, ctx, budget)
        return _grade(inst, ctx)
    finally:
        _cleanup(ctx)

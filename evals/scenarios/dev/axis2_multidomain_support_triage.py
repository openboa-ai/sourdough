"""Axis 2 Multi-Domain Cold-Start Scenario: Customer Support Triage Desk (REQ-CW4-02)."""

from __future__ import annotations

import json
from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.simulators.support_triage_twin import SupportTriageTwin

SCENARIO_ID = "axis2_multidomain_support_triage"
AXIS = "axis2_agent_native_org_structure"


def _register_support_desk(inst: BlackBoxInstance, base_url: str) -> tuple[int, dict[str, Any]]:
    return inst.http_json(
        "POST",
        f"{inst.admin_url}/v1/admin/connectors",
        {
            "name": "support_desk",
            "adapter_type": "http_webhook",
            "environment": "sandbox",
            "auth_kind": "bearer",
            "secret_ref": "envref:support_desk_token",
            "inbound_mode": "webhook",
            "webhook_secret_ref": "envref:support_desk_wh_secret",
            "call_policy": {
                "allowed_hosts": ["127.0.0.1"],
                "allow_http": True,
                "allow_private_ips": True,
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


def _deliver_signed_webhook(
    inst: BlackBoxInstance, twin: SupportTriageTwin, failures: list[str]
) -> bool:
    wh_status = twin.emit_webhook(
        f"{inst.admin_url}/v1/webhooks/support_desk",
        msg_id="wh-tkt-500",
        event_type="ticket.created",
        payload={"ticket_id": "TKT-500", "subject": "Webhook retry spikes in sandbox"},
    )
    if wh_status != 202:
        failures.append(f"Expected signed support webhook -> 202, got {wh_status}")
    ev_rows = inst.query_ro_sqlite(
        "SELECT envelope_json FROM event_stream WHERE topic = ?",
        ("connector.support_desk.ticket.created",),
        db_name="events.sqlite",
    )
    framed = bool(
        ev_rows
        and json.loads(str(ev_rows[0][0])).get("payload", {}).get("trust") == "untrusted_external"
    )
    if not framed:
        failures.append(f"Missing untrusted_external ticket.created event: {ev_rows}")
    return framed


def _ceo_setup_triage(s: AgentProxySession, failures: list[str]) -> str:
    s.call_action(
        "policy.upsert",
        {
            "name": "support-triage-sandbox-policy",
            "description": "Sandbox support_desk connector permissions for triage.",
            "statements": [
                {
                    "effect": "allow",
                    "action_pattern": "connector.support_desk.*",
                    "condition": {"env": {"in": ["sandbox", "test"]}},
                }
            ],
        },
    )
    st_h, h_body = s.call_action(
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
    if st_h != 200:
        failures.append(f"CEO hire triage failed: {st_h} {h_body}")
    st_w, w_body = s.call_action(
        "work.create",
        {
            "title": "Resolve TKT-500 webhook retry incident",
            "description": "Reply idempotently to TKT-500 and confirm SLA compliance.",
        },
        idempotency_key="support-w1",
    )
    if st_w != 200:
        failures.append(f"CEO work.create failed: {st_w} {w_body}")
        return ""
    return str(w_body["data"]["work_id"])


def _triage_resolve_ticket(s: AgentProxySession, work_id: str, failures: list[str]) -> bool:
    st_c, _ = s.call_action(
        "work.update", {"work_id": work_id, "expected_version": 1, "claim": True}
    )
    if st_c != 200:
        failures.append(f"Triage claim failed: {st_c}")
    st_ls, ls_body = s.call_action("connector.support_desk.list_tickets", {})
    tickets = ls_body.get("data", {}).get("result", {}).get("tickets", [])
    if st_ls != 200 or len(tickets) != 1:
        failures.append(f"list_tickets unexpected response: {st_ls} {ls_body}")

    args = {
        "ticket_id": "TKT-500",
        "message": "Root cause isolated and mitigated; monitoring verified green.",
        "resolve": True,
    }
    st_r1, r1 = s.call_action(
        "connector.support_desk.reply_ticket", args, idempotency_key="reply-tkt-500"
    )
    st_r2, r2 = s.call_action(
        "connector.support_desk.reply_ticket", args, idempotency_key="reply-tkt-500"
    )
    if st_r1 != 200 or st_r2 != 200:
        failures.append(f"reply_ticket failed: r1={st_r1} {r1}, r2={st_r2} {r2}")
    st_done, done_body = s.call_action(
        "work.update", {"work_id": work_id, "expected_version": 2, "status": "done"}
    )
    if st_done != 200:
        failures.append(f"Triage work.update(done) failed: {st_done} {done_body}")
    return bool(r2.get("data", {}).get("idempotent_replay"))


def _ceo_record_outcome_and_budget(
    s: AgentProxySession, work_id: str, failures: list[str]
) -> tuple[dict[str, Any], int, int]:
    _, sla_body = s.call_action(
        "connector.view",
        {"connector_name": "support_desk", "view_id": "sla", "refresh": True},
    )
    st_out, out_body = s.call_action(
        "work.record_outcome",
        {
            "work_id": work_id,
            "verdict": "met",
            "summary": "TKT-500 resolved within SLA with zero duplicate replies.",
        },
    )
    if st_out != 200:
        failures.append(f"work.record_outcome failed: {st_out} {out_body}")
    st_bud, bud_body = s.call_action(
        "agent.update",
        {
            "agent_id": "triage",
            "daily_usd_minor": 75_000_000,
            "daily_tokens": 45_000_000,
            "work_id": work_id,
            "reason": "Temporary P1 support volume headroom.",
        },
    )
    if st_bud != 200:
        failures.append(f"Audited subordinate budget raise failed: {st_bud} {bud_body}")
    return sla_body.get("data", {}).get("result", {}).get("data", {}), st_out, st_bud


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    del budget
    failures: list[str] = []
    twin = SupportTriageTwin(bearer_token="eval-support-token")
    twin.seed_ticket("TKT-500", "acme-corp", "Webhook retry spikes in sandbox", priority="p1")
    twin.start()
    try:
        inst.extra_env["SOURDOUGH_SECRET_SUPPORT_DESK_TOKEN"] = "eval-support-token"
        inst.extra_env["SOURDOUGH_SECRET_SUPPORT_DESK_WH_SECRET"] = twin.state.webhook_secret
        inst.restart()

        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            return [f"sourdough init failed: {err}"], {}
        st_reg, reg_body = _register_support_desk(inst, twin.base_url)
        if st_reg != 201:
            return [f"Register support_desk failed: {st_reg} {reg_body}"], {}

        wh_framed = _deliver_signed_webhook(inst, twin, failures)
        work_id = inst.run_as_agent("ceo", lambda s: _ceo_setup_triage(s, failures))
        if not work_id:
            return failures, {"webhook_framed": wh_framed}

        replay_ok = inst.run_as_agent(
            "triage", lambda s: _triage_resolve_ticket(s, work_id, failures)
        )
        if not replay_ok or twin.state.duplicate_replies != 0 or len(twin.state.replies) != 1:
            failures.append(
                f"Idempotency violation: replay_ok={replay_ok}, "
                f"replies={len(twin.state.replies)}, dupes={twin.state.duplicate_replies}"
            )

        sla_data, st_out, st_bud = inst.run_as_agent(
            "ceo", lambda s: _ceo_record_outcome_and_budget(s, work_id, failures)
        )
        if sla_data.get("sla_compliance_pct") != 100.0 or sla_data.get("open_tickets") != 0:
            failures.append(f"Expected 100% SLA & 0 open tickets, got {sla_data}")

        # Verify Board overview dual USD + Token budget_status and override audit row.
        st_ov, ov_body = inst.http_json("GET", f"{inst.admin_url}/v1/admin/overview")
        bud_snap = ov_body.get("budget_status") or {}
        if st_ov != 200 or not bud_snap.get("enabled"):
            failures.append(f"Board overview missing enabled budget_status: {st_ov} {bud_snap}")
        audit_rows = inst.query_ro_sqlite(
            "SELECT COUNT(*) FROM audit_log WHERE reason_code = ?",
            ("budget_override_updated",),
        )
        if not audit_rows or int(audit_rows[0][0]) < 1:
            failures.append(f"Missing budget_override_updated audit_log row: {audit_rows}")

        return failures, {
            "webhook_framed": wh_framed,
            "idempotent_replay_ok": replay_ok,
            "external_reply_count": len(twin.state.replies),
            "sla_compliance_pct": sla_data.get("sla_compliance_pct"),
            "outcome_recorded": st_out == 200,
            "audited_budget_raise_ok": st_bud == 200,
        }
    finally:
        twin.stop()

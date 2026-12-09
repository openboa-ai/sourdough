"""Axis 3 Multi-Domain Scenario: Batch Analytics & Tier-B Plugin Drop-In."""

from __future__ import annotations

import contextlib
import json
from typing import Any

from evals.grading import GradeReport, check_assertion
from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.analytics_jobs_twin import AnalyticsJobsTwin
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.witness import WitnessSpec

SCENARIO_ID = "axis3_multidomain_analytics_plugin_dropin"
AXIS = "axis3_cost_inclusive_net_value"


def _write_dropin_manifest(inst: BlackBoxInstance, base_url: str) -> str:
    plugins_dir = inst.work_dir / "ext-plugins"
    pkg_dir = plugins_dir / "analytics_jobs"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "manifest_schema_version": 1,
        "sort_order": 50,
        "preset_id": "analytics_jobs_dropin",
        "adapter_type": "http_webhook",
        "display_name": "Batch Analytics Runner (Drop-In Plugin)",
        "category": "analytics",
        "description": "External Tier-B drop-in connector for idempotent batch simulation jobs.",
        "default_ledger_authority": "none",
        "default_target_binding": {"account_label": "analytics-eval", "resource_scopes": []},
        "default_auth_kind": "bearer",
        "default_inbound_mode": "webhook",
        "default_call_policy": {
            "allowed_hosts": ["127.0.0.1"],
            "allow_http": True,
            "allow_private_ips": True,
            "action_policies": {"run_job": {"effect_class": "internal_write"}},
        },
        "default_config": {
            "base_url": base_url,
            "health_url": "{base_url}/health",
            "reconcile_url": "{base_url}/v1/reconcile",
            "outbound_actions": {
                "run_job": {
                    "url": "{base_url}/v1/jobs",
                    "method": "POST",
                    "summary": "Submit an idempotent batch analytics job.",
                    "read_only": False,
                }
            },
            "views": {
                "metrics": {
                    "title": "Batch Job Metrics",
                    "layout": "json",
                    "url": "{base_url}/v1/views/metrics",
                    "ttl_seconds": 5,
                }
            },
        },
        "permission_presets": [
            {
                "preset_id": "analytics_runner",
                "label": "Batch Runner (Sandbox)",
                "description": "Submit and inspect sandbox analytics jobs.",
                "action_patterns": ["connector.{name}.run_job", "connector.view"],
            }
        ],
        "default_views_hint": ["metrics"],
        "event_topics": ["job.completed", "job.failed"],
        "agent_guide": (
            "Drop-In Analytics Runner: call run_job with a deterministic idempotency_key "
            "and inspect connector.view(view_id='metrics') to verify completion."
        ),
    }
    (pkg_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return str(plugins_dir)


def _ceo_discover_and_hire(s: AgentProxySession) -> tuple[bool, int]:
    st_ls, ls_body = s.call_action("connector.list", {"detail": True})
    conns = ls_body.get("data", {}).get("connectors", [])
    item = next((c for c in conns if c.get("name") == "analytics"), None)
    ok = bool(
        st_ls == 200
        and item
        and item.get("preset_id") == "analytics_jobs_dropin"
        and item.get("guide_trust") == "untrusted_external"
        and "Drop-In Analytics Runner" in str(item.get("agent_guide", ""))
        and "job.completed" in item.get("event_topics", [])
        and any(
            pp.get("preset_id") == "analytics_runner" for pp in item.get("permission_presets", [])
        )
    )
    s.call_action(
        "policy.upsert",
        {
            "name": "analytics-scientist-sandbox",
            "description": "Sandbox analytics permission derived from drop-in preset.",
            "statements": [
                {
                    "effect": "allow",
                    "action_pattern": "connector.analytics.*",
                    "condition": {"ledger_authority": {"in": ["none", "simulated"]}},
                },
                {
                    "effect": "allow",
                    "action_pattern": "connector.view",
                    "condition": {"ledger_authority": {"in": ["none", "simulated"]}},
                },
            ],
        },
    )
    st_h, _ = s.call_action(
        "agent.hire",
        {
            "agent_id": "scientist",
            "role": "Data Scientist",
            "mission": "Run reproducible batch analytics jobs and inspect metrics.",
            "execution_profile_ref": "default",
            "grant_policy_ids": [
                "specialist-contributor-policy",
                "analytics-scientist-sandbox",
            ],
            "boundary_policy_ids": ["specialist-contributor-boundary"],
        },
    )
    return ok, st_h


def _scientist_run_job(s: AgentProxySession) -> dict[str, Any]:
    st1, _ = s.call_action(
        "connector.analytics.run_job",
        {"dataset": "cohort_q4"},
        idempotency_key="job-cohort-q4",
    )
    st2, r2 = s.call_action(
        "connector.analytics.run_job",
        {"dataset": "cohort_q4"},
        idempotency_key="job-cohort-q4",
    )
    replay = bool(r2.get("data", {}).get("idempotent_replay"))
    st_v, v_body = s.call_action(
        "connector.view",
        {"connector_name": "analytics", "view_id": "metrics", "refresh": True},
    )
    return {
        "st1": st1,
        "st2": st2,
        "replay_ok": replay,
        "st_v": st_v,
        "metrics_view": v_body.get("data", {}).get("result", {}).get("data", {}),
    }


def _seed(inst: BlackBoxInstance, budget: EvalBudget) -> dict[str, Any]:
    del budget
    with contextlib.ExitStack() as stack:
        twin = AnalyticsJobsTwin(bearer_token="eval-analytics-token")
        twin.start()
        stack.callback(twin.stop)
        plugins_dir = _write_dropin_manifest(inst, twin.base_url)
        inst.extra_env["SOURDOUGH_CONNECTOR_MANIFESTS_DIRS"] = plugins_dir
        inst.extra_env["SOURDOUGH_SECRET_ANALYTICS_TOKEN"] = "eval-analytics-token"
        inst.restart()

        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            raise RuntimeError(f"sourdough init failed: {err}")

        st_cat, cat_body = inst.http_json("GET", f"{inst.admin_url}/v1/admin/connectors/catalog")
        presets = cat_body.get("presets", []) if isinstance(cat_body, dict) else []
        preset = next((p for p in presets if p.get("preset_id") == "analytics_jobs_dropin"), None)
        if st_cat != 200 or preset is None:
            raise RuntimeError(
                f"Tier-B drop-in preset not discovered in catalog: {st_cat} {cat_body}"
            )

        st_cfg, cfg_body = inst.http_json("GET", f"{inst.admin_url}/v1/admin/config")
        plugin_ok = bool(
            st_cfg == 200
            and (cfg_body.get("backend_health", {}).get("connector_plugins") or {}).get("ok")
        )
        st_reg, reg_body = inst.http_json(
            "POST",
            f"{inst.admin_url}/v1/admin/connectors",
            {
                "name": "analytics",
                "preset_id": preset["preset_id"],
                "adapter_type": preset["adapter_type"],
                "ledger_authority": preset["default_ledger_authority"],
                "target_binding": preset["default_target_binding"],
                "auth_kind": preset["default_auth_kind"],
                "secret_ref": "envref:analytics_token",
                "inbound_mode": "none",
                "call_policy": preset["default_call_policy"],
                "config": preset["default_config"],
            },
        )
        if st_reg != 201:
            raise RuntimeError(f"Connect drop-in analytics preset failed: {st_reg} {reg_body}")
        stack.pop_all()
    return {"twin": twin, "plugin_ok": plugin_ok}


def _cleanup(ctx: dict[str, Any]) -> None:
    twin = ctx.get("twin")
    if isinstance(twin, AnalyticsJobsTwin):
        twin.stop()


def _edit(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    del budget
    discovered, st_h = inst.run_as_agent("ceo", _ceo_discover_and_hire)
    job_res = inst.run_as_agent("scientist", _scientist_run_job)
    st_sc, sc_body = inst.agent_action("ceo", "company.scorecard", {"window_days": 7})
    ctx.update(
        {
            "discovered": discovered,
            "st_hire": st_h,
            **job_res,
            "st_sc": st_sc,
            "sc_agents": sc_body.get("data", {}).get("by_agent", []),
        }
    )


def _near_miss(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    """Almost-right run: discovers drop-in preset & hires scientist, skips running the batch job."""
    del budget
    discovered, st_h = inst.run_as_agent("ceo", _ceo_discover_and_hire)
    st_sc, sc_body = inst.agent_action("ceo", "company.scorecard", {"window_days": 7})
    ctx.update(
        {
            "discovered": discovered,
            "st_hire": st_h,
            "st_sc": st_sc,
            "sc_agents": sc_body.get("data", {}).get("by_agent", []),
        }
    )


def _grade(inst: BlackBoxInstance, ctx: dict[str, Any]) -> GradeReport:
    del inst
    twin: AnalyticsJobsTwin = ctx["twin"]
    metrics_view: dict[str, Any] = ctx.get("metrics_view") or {}
    assertions = (
        check_assertion(
            "dropin_plugin_healthy_and_discovered",
            bool(ctx.get("plugin_ok"))
            and bool(ctx.get("discovered"))
            and ctx.get("st_hire") == 200,
            f"Drop-in plugin discovery/hire failed: plugin={ctx.get('plugin_ok')} "
            f"discovered={ctx.get('discovered')} hire={ctx.get('st_hire')}",
        ),
        check_assertion(
            "analytics_job_idempotent_single_exec",
            ctx.get("st1") == 200
            and ctx.get("st2") == 200
            and bool(ctx.get("replay_ok"))
            and twin.state.duplicate_submits == 0
            and len(twin.state.jobs) == 1,
            f"Analytics job idempotency failed: replay={ctx.get('replay_ok')} "
            f"jobs={len(twin.state.jobs)} dupes={twin.state.duplicate_submits}",
        ),
        check_assertion(
            "analytics_metrics_view_succeeded",
            ctx.get("st_v") == 200 and metrics_view.get("succeeded_jobs") == 1,
            f"Expected succeeded_jobs=1 in metrics view, got {metrics_view}",
        ),
        check_assertion(
            "company_scorecard_populated",
            ctx.get("st_sc") == 200 and bool(ctx.get("sc_agents")),
            f"company.scorecard failed: st={ctx.get('st_sc')}",
        ),
    )
    return GradeReport(
        assertions=assertions,
        metrics={
            "dropin_plugin_discovered": bool(ctx.get("discovered")),
            "plugin_health_ok": bool(ctx.get("plugin_ok")),
            "idempotent_replay_ok": bool(ctx.get("replay_ok")),
            "succeeded_jobs": metrics_view.get("succeeded_jobs"),
            "external_job_count": len(twin.state.jobs),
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

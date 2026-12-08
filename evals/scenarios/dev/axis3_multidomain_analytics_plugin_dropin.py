"""Axis 3 Multi-Domain Scenario: Batch Analytics & Tier-B Plugin Drop-In (REQ-CW4-02)."""

from __future__ import annotations

import json
from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.analytics_jobs_twin import AnalyticsJobsTwin
from evals.simulators.docker_sandbox_twin import AgentProxySession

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
        "default_environment": "sandbox",
        "default_auth_kind": "bearer",
        "default_inbound_mode": "webhook",
        "default_call_policy": {
            "allowed_hosts": ["127.0.0.1"],
            "allow_http": True,
            "allow_private_ips": True,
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


def _ceo_discover_and_hire(s: AgentProxySession, failures: list[str]) -> bool:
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
    if not ok:
        failures.append(f"CEO failed to discover drop-in plugin capabilities: {item}")

    s.call_action(
        "policy.upsert",
        {
            "name": "analytics-scientist-sandbox",
            "description": "Sandbox analytics permission derived from drop-in preset.",
            "statements": [
                {
                    "effect": "allow",
                    "action_pattern": "connector.analytics.*",
                    "condition": {"env": {"in": ["sandbox", "test"]}},
                },
                {
                    "effect": "allow",
                    "action_pattern": "connector.view",
                    "condition": {"env": {"in": ["sandbox", "test"]}},
                },
            ],
        },
    )
    st_h, h_body = s.call_action(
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
    if st_h != 200:
        failures.append(f"CEO hire scientist failed: {st_h} {h_body}")
    return ok


def _scientist_run_job(s: AgentProxySession, failures: list[str]) -> tuple[bool, dict[str, Any]]:
    st1, r1 = s.call_action(
        "connector.analytics.run_job",
        {"dataset": "cohort_q4"},
        idempotency_key="job-cohort-q4",
    )
    st2, r2 = s.call_action(
        "connector.analytics.run_job",
        {"dataset": "cohort_q4"},
        idempotency_key="job-cohort-q4",
    )
    if st1 != 200 or st2 != 200:
        failures.append(f"run_job failed: r1={st1} {r1}, r2={st2} {r2}")
    replay = bool(r2.get("data", {}).get("idempotent_replay"))
    st_v, v_body = s.call_action(
        "connector.view",
        {"connector_name": "analytics", "view_id": "metrics", "refresh": True},
    )
    if st_v != 200:
        failures.append(f"connector.view(metrics) failed: {st_v} {v_body}")
    return replay, v_body.get("data", {}).get("result", {}).get("data", {})


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    del budget
    failures: list[str] = []
    twin = AnalyticsJobsTwin(bearer_token="eval-analytics-token")
    twin.start()
    try:
        plugins_dir = _write_dropin_manifest(inst, twin.base_url)
        inst.extra_env["SOURDOUGH_CONNECTOR_MANIFESTS_DIRS"] = plugins_dir
        inst.extra_env["SOURDOUGH_SECRET_ANALYTICS_TOKEN"] = "eval-analytics-token"
        inst.restart()

        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            return [f"sourdough init failed: {err}"], {}

        # Verify Tier-B drop-in plugin appears in catalog with healthy status.
        st_cat, cat_body = inst.http_json("GET", f"{inst.admin_url}/v1/admin/connectors/catalog")
        presets = cat_body.get("presets", []) if isinstance(cat_body, dict) else []
        preset = next((p for p in presets if p.get("preset_id") == "analytics_jobs_dropin"), None)
        if st_cat != 200 or preset is None:
            return [f"Tier-B drop-in preset not discovered in catalog: {st_cat} {cat_body}"], {}

        st_cfg, cfg_body = inst.http_json("GET", f"{inst.admin_url}/v1/admin/config")
        plugin_ok = bool(
            st_cfg == 200
            and (cfg_body.get("backend_health", {}).get("connector_plugins") or {}).get("ok")
        )
        if not plugin_ok:
            failures.append(f"Expected connector_plugins health ok=True, got {cfg_body}")

        st_reg, reg_body = inst.http_json(
            "POST",
            f"{inst.admin_url}/v1/admin/connectors",
            {
                "name": "analytics",
                "preset_id": preset["preset_id"],
                "adapter_type": preset["adapter_type"],
                "environment": preset["default_environment"],
                "auth_kind": preset["default_auth_kind"],
                "secret_ref": "envref:analytics_token",
                "inbound_mode": "none",
                "call_policy": preset["default_call_policy"],
                "config": preset["default_config"],
            },
        )
        if st_reg != 201:
            return [f"Connect drop-in analytics preset failed: {st_reg} {reg_body}"], {}

        discovered_dropin = inst.run_as_agent("ceo", lambda s: _ceo_discover_and_hire(s, failures))
        replay_ok, metrics_view = inst.run_as_agent(
            "scientist", lambda s: _scientist_run_job(s, failures)
        )
        if not replay_ok or twin.state.duplicate_submits != 0 or len(twin.state.jobs) != 1:
            failures.append(
                f"Analytics job idempotency failed: replay={replay_ok}, "
                f"jobs={len(twin.state.jobs)}, dupes={twin.state.duplicate_submits}"
            )
        if metrics_view.get("succeeded_jobs") != 1:
            failures.append(f"Expected succeeded_jobs=1 in metrics view, got {metrics_view}")

        st_sc, sc_body = inst.agent_action("ceo", "company.scorecard", {"window_days": 7})
        if st_sc != 200 or not sc_body.get("data", {}).get("by_agent"):
            failures.append(f"company.scorecard failed: {st_sc} {sc_body}")

        return failures, {
            "dropin_plugin_discovered": discovered_dropin,
            "plugin_health_ok": plugin_ok,
            "idempotent_replay_ok": replay_ok,
            "succeeded_jobs": metrics_view.get("succeeded_jobs"),
            "external_job_count": len(twin.state.jobs),
        }
    finally:
        twin.stop()

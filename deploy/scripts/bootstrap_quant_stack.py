#!/usr/bin/env python3
"""Idempotent stdlib Admin API bootstrapper for the integrated Sourdough + Doughnut quant stack.

Zero imports from `src/sourdough/`. Configures role-tiered execution profiles (`ceo`: `gpt-6.2-sol`,
`default`: `gpt-6.1-terra`), bootstraps `templates/quant-hillclimb`, stores the shared webhook
signing secret via write-only `/v1/admin/secrets`, registers the `nautilus_trader` sandbox
connector, tests connectivity, and binds least-privilege role-scoped connector grants without
mutating shared boundary policies.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

ROLE_GRANTS: dict[str, tuple[str, list[str]]] = {
    "quant-researcher": (
        "Quant researcher sandbox arena access (backtest, diagnostics, deploy/retire; no promote)",
        [
            "connector.nautilus_trader.submit_batch_backtest",
            "connector.nautilus_trader.get_diagnostics",
            "connector.nautilus_trader.get_job_status",
            "connector.nautilus_trader.deploy_paper",
            "connector.nautilus_trader.retire_paper",
        ],
    ),
    "risk-reviewer": (
        "Independent risk reviewer read-only arena access (diagnostics & job status only)",
        [
            "connector.nautilus_trader.get_diagnostics",
            "connector.nautilus_trader.get_job_status",
        ],
    ),
    "ceo": (
        "Executive sandbox arena access (diagnostics, oversight & paper promotion; zero live)",
        ["connector.nautilus_trader.*"],
    ),
}


class AdminHttpClient:
    """Minimal stdlib HTTP client for Plane 1 :8080 Admin endpoints."""

    def __init__(self, base_url: str, *, admin_token: str | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._token = (admin_token or "").strip() or None

    def request(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> tuple[int, Any]:
        url = f"{self._base}{path}"
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        raw: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=raw, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(data) if data.strip() else {})
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(err_body) if err_body.strip() else {}
            except json.JSONDecodeError:
                parsed = {"detail": err_body}
            return exc.code, parsed

    def require(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        ok_codes: tuple[int, ...] = (200, 201),
        timeout: float = 30.0,
    ) -> Any:
        status, data = self.request(method, path, body, timeout=timeout)
        if status not in ok_codes:
            raise RuntimeError(f"{method} {path} returned HTTP {status}: {data}")
        return data

    def call_action(self, action: str, args: Mapping[str, Any]) -> Any:
        res = self.require(
            "POST",
            "/v1/admin/actions/call",
            {"actor_id": "board:owner", "action": action, "args": dict(args)},
        )
        return res.get("data", res)


def wait_for_health(url: str, *, label: str, timeout_seconds: float = 60.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_err = "no response"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3.0) as resp:
                if resp.status == 200:
                    return
                last_err = f"HTTP {resp.status}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"{label} did not become healthy at {url} ({last_err})")


def configure_profiles(
    api: AdminHttpClient,
    *,
    ceo_model: str,
    default_model: str,
    reasoning_effort: str,
    shift_timeout_seconds: int,
    max_parallel_agents: int,
) -> dict[str, Any]:
    snap = api.require("GET", "/v1/admin/config")
    base_hash = snap["base_hash"]
    patch: dict[str, Any] = {
        "company": {
            "max_parallel_agents": max_parallel_agents,
            "allow_live_connectors": False,
        },
        "execution_profiles": {
            "default": {
                "adapter": "acp",
                "provider": "openai_codex",
                "model": default_model,
                "reasoning_effort": reasoning_effort,
                "auth_mode": "subscription_oauth",
                "secret_ref": "file:openai_codex_oauth",
                "billing_mode": "subscription",
            },
            "ceo": {
                "adapter": "acp",
                "provider": "openai_codex",
                "model": ceo_model,
                "reasoning_effort": reasoning_effort,
                "auth_mode": "subscription_oauth",
                "secret_ref": "file:openai_codex_oauth",
                "billing_mode": "subscription",
            },
        },
        "sandbox": {
            "policy": {
                "shift_timeout_seconds": shift_timeout_seconds,
            }
        },
    }
    return dict(api.require("PATCH", "/v1/admin/config", {"base_hash": base_hash, "patch": patch}))


def load_template_payload(template_dir: pathlib.Path) -> dict[str, Any]:
    team_path = template_dir / "team.yaml"
    if not team_path.is_file():
        raise FileNotFoundError(f"Missing team.yaml inside '{template_dir}'")
    team = json.loads(team_path.read_text(encoding="utf-8"))
    files_b64: dict[str, str] = {}
    for p in sorted(template_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(template_dir).as_posix()
        if rel == "team.yaml":
            continue
        files_b64[rel] = base64.b64encode(p.read_bytes()).decode("ascii")
    return {"team": team, "repo_files_b64": files_b64}


def register_nautilus_connector(
    api: AdminHttpClient,
    *,
    doughnut_internal_url: str,
    webhook_secret: str | None,
    connector_name: str = "nautilus_trader",
) -> dict[str, Any]:
    catalog = api.require("GET", "/v1/admin/connectors/catalog")
    presets = {p["preset_id"]: p for p in catalog.get("presets", ())}
    preset = presets.get("nautilus_trader")
    if preset is None:
        raise RuntimeError("Missing 'nautilus_trader' preset in Sourdough connector catalog.")

    webhook_secret_ref: str | None = None
    if webhook_secret:
        cfg_snap = api.require("GET", "/v1/admin/config")
        sec_backend = str(cfg_snap.get("config", {}).get("secrets", {}).get("backend", "file"))
        sec_prefix = "envref" if sec_backend == "env" else sec_backend
        api.require(
            "PUT",
            "/v1/admin/secrets/nautilus_webhook_secret",
            {"value": webhook_secret, "allow_ephemeral": sec_backend == "env"},
        )
        webhook_secret_ref = f"{sec_prefix}:nautilus_webhook_secret"

    cfg = dict(preset["default_config"])
    cfg["base_url"] = doughnut_internal_url.rstrip("/")
    call_policy = dict(preset["default_call_policy"])
    allowed_hosts = list(call_policy.get("allowed_hosts", ()))
    host = urllib.parse.urlparse(cfg["base_url"]).hostname
    if host and host not in allowed_hosts:
        allowed_hosts.append(host)
    call_policy["allowed_hosts"] = allowed_hosts

    existing = api.require("GET", "/v1/admin/connectors").get("connectors", ())
    exists = any(c.get("name") == connector_name for c in existing)

    if exists:
        api.require(
            "PATCH",
            f"/v1/admin/connectors/{connector_name}",
            {
                "environment": "sandbox",
                "config": cfg,
                "call_policy": call_policy,
                "inbound_mode": "webhook",
                "webhook_secret_ref": webhook_secret_ref,
            },
        )
    else:
        api.require(
            "POST",
            "/v1/admin/connectors",
            {
                "name": connector_name,
                "preset_id": "nautilus_trader",
                "adapter_type": preset["adapter_type"],
                "environment": "sandbox",
                "auth_kind": "none",
                "inbound_mode": "webhook",
                "webhook_secret_ref": webhook_secret_ref,
                "config": cfg,
                "call_policy": call_policy,
            },
            ok_codes=(200, 201),
        )
    return dict(api.require("POST", f"/v1/admin/connectors/{connector_name}/test", {}))


def grant_role_scoped_access(
    api: AdminHttpClient, *, connector_name: str = "nautilus_trader"
) -> dict[str, list[str]]:
    """Bind dedicated per-agent sandbox grant policies without mutating shared boundaries."""
    pols = {p["name"]: p for p in api.call_action("policy.list", {}).get("policies", ())}
    granted: dict[str, list[str]] = {}
    for agent_id, (desc, patterns) in ROLE_GRANTS.items():
        pol_name = f"conn-grant-{connector_name}-{agent_id}"
        resolved_patterns = [p.replace("nautilus_trader", connector_name) for p in patterns]
        statements = [
            {
                "effect": "allow",
                "action_pattern": pat,
                "resource_pattern": "*",
                "condition": {"env": "sandbox"},
            }
            for pat in resolved_patterns
        ]
        upsert_args: dict[str, Any] = {
            "name": pol_name,
            "description": desc,
            "statements": statements,
        }
        if pol_name in pols:
            upsert_args["expected_version"] = pols[pol_name]["version"]
        saved = api.call_action("policy.upsert", upsert_args)
        policy_id = saved["policy_id"]
        subject = f"agent:{agent_id}"
        existing_bindings = api.call_action(
            "policy.list", {"mode": "bindings", "subject_id": subject}
        ).get("bindings", ())
        already = any(
            b.get("policy_id") == policy_id and b.get("binding_kind") == "grant"
            for b in existing_bindings
        )
        if not already:
            api.call_action(
                "policy.binding",
                {
                    "mode": "bind",
                    "subject_id": subject,
                    "policy_id": policy_id,
                    "binding_kind": "grant",
                    "reason": f"Wave 3 sandbox {connector_name} access ({agent_id})",
                },
            )
        granted[agent_id] = resolved_patterns
    return granted


@dataclass(frozen=True, slots=True)
class BootstrapStackConfig:
    """Typed parameters for idempotent Sourdough + Doughnut stack bootstrap."""

    admin_url: str
    doughnut_internal_url: str
    doughnut_health_url: str | None
    template_dir: pathlib.Path
    ceo_model: str = "gpt-6.2-sol"
    default_model: str = "gpt-6.1-terra"
    reasoning_effort: str = "medium"
    shift_timeout_seconds: int = 240
    max_parallel_agents: int = 4
    webhook_secret: str | None = None
    admin_token: str | None = None
    start_kickoff: bool = False
    kickoff_message: str | None = None
    skip_health_wait: bool = False


def bootstrap_quant_stack(cfg: BootstrapStackConfig) -> dict[str, Any]:
    wh_secret = (cfg.webhook_secret or "").strip()
    if not wh_secret:
        raise ValueError(
            "Missing shared webhook secret: pass --webhook-secret or set DOUGHNUT_WEBHOOK_SECRET "
            "to match the DOUGHNUT_WEBHOOK_SECRET configured on nautilus-arena."
        )
    api = AdminHttpClient(cfg.admin_url, admin_token=cfg.admin_token)
    if not cfg.skip_health_wait:
        wait_for_health(f"{cfg.admin_url.rstrip('/')}/healthz", label="sourdough-server")
        if cfg.doughnut_health_url:
            wait_for_health(cfg.doughnut_health_url, label="doughnut-arena")

    cfg_res = configure_profiles(
        api,
        ceo_model=cfg.ceo_model,
        default_model=cfg.default_model,
        reasoning_effort=cfg.reasoning_effort,
        shift_timeout_seconds=cfg.shift_timeout_seconds,
        max_parallel_agents=cfg.max_parallel_agents,
    )

    tpl_payload = load_template_payload(cfg.template_dir)
    boot_body: dict[str, Any] = {
        "team": tpl_payload["team"],
        "repo_files_b64": tpl_payload["repo_files_b64"],
        "actor_id": "board:owner",
        "start": cfg.start_kickoff,
    }
    if cfg.kickoff_message:
        boot_body["kickoff_message"] = cfg.kickoff_message
    boot_res = api.require("POST", "/v1/admin/bootstrap", boot_body)

    health_res = register_nautilus_connector(
        api,
        doughnut_internal_url=cfg.doughnut_internal_url,
        webhook_secret=wh_secret,
    )
    grants = grant_role_scoped_access(api)
    return {
        "ok": True,
        "config_hash": cfg_res.get("base_hash"),
        "profiles": {
            "ceo": cfg.ceo_model,
            "default": cfg.default_model,
            "reasoning_effort": cfg.reasoning_effort,
        },
        "bootstrap": boot_res,
        "connector_health": health_res,
        "role_grants": grants,
    }


def main(argv: list[str] | None = None) -> int:
    default_template = pathlib.Path(__file__).resolve().parents[2] / "templates" / "quant-hillclimb"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin-url", default="http://127.0.0.1:8080")
    parser.add_argument("--doughnut-internal-url", default="http://nautilus-arena:8090")
    parser.add_argument("--doughnut-health-url", default="http://127.0.0.1:8090/healthz")
    parser.add_argument("--template-dir", type=pathlib.Path, default=default_template)
    parser.add_argument("--ceo-model", default="gpt-6.2-sol")
    parser.add_argument("--default-model", default="gpt-6.1-terra")
    parser.add_argument("--reasoning-effort", default="medium", choices=("low", "medium", "high"))
    parser.add_argument("--shift-timeout-seconds", type=int, default=240)
    parser.add_argument("--max-parallel-agents", type=int, default=4)
    parser.add_argument("--webhook-secret", default=os.environ.get("DOUGHNUT_WEBHOOK_SECRET", ""))
    parser.add_argument("--admin-token", default=os.environ.get("SOURDOUGH_ADMIN_TOKEN", ""))
    parser.add_argument("--start", action="store_true")
    parser.add_argument("--kickoff-message", default="")
    parser.add_argument("--skip-health-wait", action="store_true")
    args = parser.parse_args(argv)

    wh_secret = args.webhook_secret.strip()
    if not wh_secret:
        parser.error(
            "--webhook-secret (or DOUGHNUT_WEBHOOK_SECRET) is required and must match the "
            "DOUGHNUT_WEBHOOK_SECRET configured on the running nautilus-arena container."
        )
    result = bootstrap_quant_stack(
        BootstrapStackConfig(
            admin_url=args.admin_url,
            doughnut_internal_url=args.doughnut_internal_url,
            doughnut_health_url=args.doughnut_health_url or None,
            template_dir=args.template_dir,
            ceo_model=args.ceo_model,
            default_model=args.default_model,
            reasoning_effort=args.reasoning_effort,
            shift_timeout_seconds=args.shift_timeout_seconds,
            max_parallel_agents=args.max_parallel_agents,
            webhook_secret=wh_secret,
            admin_token=args.admin_token or None,
            start_kickoff=args.start,
            kickoff_message=args.kickoff_message or None,
            skip_health_wait=args.skip_health_wait,
        )
    )
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

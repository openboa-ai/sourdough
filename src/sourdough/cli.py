"""L3 Headless `sourdough` CLI talking strictly to loopback Control Plane `/api/v1/*`."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import re
import sys
import urllib.parse
from typing import TYPE_CHECKING, Final

import httpx

from sourdough.domain.errors import SourdoughError, ValidationError
from sourdough.platform.host_files import read_host_token
from sourdough.server import (
    add_server_run_args,
    coerce_sandbox_mode,
    parse_codex_config_flags,
    serve_company,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_SAFE_PATH_SEG_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]{1,128}\Z")


def _safe_path_seg(raw: str, label: str) -> str:
    if raw in {"", ".", ".."} or not _SAFE_PATH_SEG_RE.fullmatch(raw):
        raise ValidationError("invalid_identifier", f"Invalid {label} identifier: {raw!r}")
    return urllib.parse.quote(raw, safe="")


def _resolve_company_dir(explicit: pathlib.Path | None) -> pathlib.Path:
    if explicit is not None:
        return explicit
    return pathlib.Path(os.environ.get("SOURDOUGH_COMPANY_DIR", ".sourdough-node"))


def _resolve_port(explicit: int | None, *, allow_zero: bool = False) -> int:
    min_port = 0 if allow_zero else 1
    if explicit is not None:
        val = explicit
    else:
        raw = os.environ.get("SOURDOUGH_PORT", "4310").strip()
        try:
            val = int(raw)
        except ValueError as exc:
            raise ValidationError(
                "invalid_port", f"SOURDOUGH_PORT must be an integer: {raw!r}"
            ) from exc
    if isinstance(val, bool) or not (min_port <= val <= 65535):
        raise ValidationError("invalid_port", f"Port must be in {min_port}..65535: {val}")
    return val


def _api_request(
    *,
    company_dir: pathlib.Path,
    port: int,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
    params: dict[str, str] | None = None,
) -> object:
    token = read_host_token(company_dir.resolve())
    url = f"http://127.0.0.1:{port}{path}"
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(timeout=120.0, trust_env=False) as client:
        resp = client.request(method, url, headers=headers, json=payload, params=params)
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:500]}")
    return resp.json() if resp.content else {}


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sourdough", description="Sourdough Sovereign Company CLI.")
    p.add_argument("--company-dir", type=pathlib.Path, default=None)
    p.add_argument("--port", type=int, default=None)
    sub = p.add_subparsers(dest="cmd", required=True)

    up = sub.add_parser("up", help="Boot local Sovereign Company node.")
    up.add_argument("--company-dir", type=pathlib.Path, default=argparse.SUPPRESS)
    up.add_argument("--port", type=int, default=argparse.SUPPRESS)
    add_server_run_args(up)

    init = sub.add_parser("init", help="Initialize company workspace & SQLite state.")
    init.add_argument("--name", required=True)
    init.add_argument("--charter", type=pathlib.Path, default=None)
    init.add_argument("--checks", type=pathlib.Path, default=None)

    sub.add_parser("briefing", help="Fetch $0-LLM Briefing & Presence.")
    pol = sub.add_parser("policy", help="Manage company autonomy policy.")
    pol_sub = pol.add_subparsers(dest="subcmd", required=True)
    pol_set = pol_sub.add_parser("set", help="Replace company policy from a JSON file.")
    pol_set.add_argument("policy_file", type=pathlib.Path)
    pause = sub.add_parser("pause", help="Engage serialized 0ms company kill switch.")
    pause.add_argument("--reason", default="Founder paused via CLI")
    sub.add_parser("resume", help="Resume paused company.")
    sub.add_parser("audit", help="Read recent audit trail.")

    ag = sub.add_parser("agent", help="Manage company agents.")
    ag_sub = ag.add_subparsers(dest="subcmd", required=True)
    ag_sub.add_parser("list")
    ag_add = ag_sub.add_parser("add")
    ag_add.add_argument("--slug", required=True)
    ag_add.add_argument("--name", default=None)
    ag_add.add_argument(
        "--harness", choices=("codex", "claude", "gemini", "scripted"), required=True
    )
    ag_add.add_argument("--model", required=True)
    ag_add.add_argument("--role-summary", default="")
    ag_add.add_argument("--writable", action="append", default=[])
    ag_add.add_argument("--allow-connector", action="append", default=None)
    ag_add.add_argument("--daily-budget-micros", type=int, default=None)

    tk = sub.add_parser("task", help="Manage company tasks.")
    tk_sub = tk.add_subparsers(dest="subcmd", required=True)
    tk_list = tk_sub.add_parser("list")
    tk_list.add_argument("--status", default=None)
    tk_show = tk_sub.add_parser("show")
    tk_show.add_argument("task_id")
    tk_create = tk_sub.add_parser("create")
    tk_create.add_argument("--agent", required=True)
    tk_create.add_argument("--title", required=True)
    tk_create.add_argument("--instructions", required=True)
    tk_create.add_argument(
        "--mode", choices=("standard", "review", "blind_research"), default="standard"
    )
    tk_create.add_argument("--priority", type=int, choices=(1, 2, 3), default=2)
    tk_create.add_argument("--target-sha", default=None)
    tk_steer = tk_sub.add_parser("steer")
    tk_steer.add_argument("task_id")
    tk_steer.add_argument("--note", required=True)
    tk_cancel = tk_sub.add_parser("cancel")
    tk_cancel.add_argument("task_id")
    tk_undo = tk_sub.add_parser("undo")
    tk_undo.add_argument("task_id")
    tk_undo.add_argument("--reason", default="Founder CLI undo")

    pr = sub.add_parser("proposal", help="Review and resolve Human Stop proposals.")
    pr_sub = pr.add_subparsers(dest="subcmd", required=True)
    pr_list = pr_sub.add_parser("list")
    pr_list.add_argument("--status", default=None)
    pr_res = pr_sub.add_parser("resolve")
    pr_res.add_argument("proposal_id")
    pr_res.add_argument(
        "--action", choices=("approve", "steer", "reject", "reconcile"), required=True
    )
    pr_res.add_argument("--sha", required=True)
    pr_res.add_argument("--note", default="")
    pr_res.add_argument("--reconcile-outcome", choices=("succeeded", "failed"), default=None)

    sc = sub.add_parser("secret", help="Manage encrypted host-only secrets.")
    sc_sub = sc.add_subparsers(dest="subcmd", required=True)
    sc_sub.add_parser("list")
    sc_set = sc_sub.add_parser("set")
    sc_set.add_argument("--slug", required=True)
    sc_set.add_argument("--scope", choices=("connector", "llm_provider"), required=True)
    sc_rev = sc_sub.add_parser("revoke")
    sc_rev.add_argument("secret_id")

    cn = sub.add_parser("connector", help="Manage outbound gateway connectors.")
    cn_sub = cn.add_subparsers(dest="subcmd", required=True)
    cn_sub.add_parser("list")
    cn_add = cn_sub.add_parser("add")
    cn_add.add_argument("--slug", required=True)
    cn_add.add_argument("--kind", choices=("http", "mcp"), default="http")
    cn_add.add_argument("--base-url", required=True)
    cn_add.add_argument("--allow-host", action="append", required=True)
    cn_add.add_argument("--allow-method", action="append", default=[])
    cn_add.add_argument("--allow-path", action="append", default=[])
    cn_add.add_argument("--allow-tool", action="append", default=[])
    cn_add.add_argument("--operation-rules", type=pathlib.Path, default=None)
    cn_add.add_argument("--secret-id", default=None)
    return p


def _dispatch_core(ns: argparse.Namespace) -> object:
    cdir, port = ns.company_dir, ns.port
    if ns.cmd == "init":
        charter = ns.charter.read_text(encoding="utf-8") if ns.charter else f"# {ns.name}\n"
        body: dict[str, object] = {"name": ns.name, "charter_md": charter}
        if ns.checks is not None:
            body["checks_json"] = ns.checks.read_text(encoding="utf-8")
        return _api_request(
            company_dir=cdir, port=port, method="POST", path="/api/v1/company/init", payload=body
        )
    if ns.cmd == "briefing":
        return _api_request(company_dir=cdir, port=port, method="GET", path="/api/v1/briefing")
    if ns.cmd == "policy":
        parsed = json.loads(ns.policy_file.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValidationError("invalid_policy", "Policy JSON file must contain a JSON object.")
        return _api_request(
            company_dir=cdir,
            port=port,
            method="PUT",
            path="/api/v1/company/policy",
            payload=parsed,
        )
    if ns.cmd == "pause":
        return _api_request(
            company_dir=cdir,
            port=port,
            method="POST",
            path="/api/v1/company/pause",
            payload={"reason": ns.reason},
        )
    if ns.cmd == "resume":
        return _api_request(
            company_dir=cdir, port=port, method="POST", path="/api/v1/company/resume"
        )
    if ns.cmd == "audit":
        return _api_request(company_dir=cdir, port=port, method="GET", path="/api/v1/audit")
    raise RuntimeError(f"Unknown command: {ns.cmd}")


def _dispatch_task(ns: argparse.Namespace) -> object:
    cdir, port = ns.company_dir, ns.port
    if ns.subcmd == "list":
        params = {"status": ns.status} if ns.status else None
        return _api_request(
            company_dir=cdir, port=port, method="GET", path="/api/v1/tasks", params=params
        )
    if ns.subcmd == "show":
        tid = _safe_path_seg(ns.task_id, "task_id")
        return _api_request(company_dir=cdir, port=port, method="GET", path=f"/api/v1/tasks/{tid}")
    if ns.subcmd == "create":
        body: dict[str, object] = {
            "agent_slug": ns.agent,
            "title": ns.title,
            "instructions": ns.instructions,
            "mode": ns.mode,
            "priority": ns.priority,
        }
        if ns.target_sha:
            body["target_sha"] = ns.target_sha
        return _api_request(
            company_dir=cdir, port=port, method="POST", path="/api/v1/tasks", payload=body
        )
    if ns.subcmd == "steer":
        tid = _safe_path_seg(ns.task_id, "task_id")
        return _api_request(
            company_dir=cdir,
            port=port,
            method="POST",
            path=f"/api/v1/tasks/{tid}/steer",
            payload={"note": ns.note},
        )
    if ns.subcmd == "cancel":
        tid = _safe_path_seg(ns.task_id, "task_id")
        return _api_request(
            company_dir=cdir, port=port, method="POST", path=f"/api/v1/tasks/{tid}/cancel"
        )
    tid = _safe_path_seg(ns.task_id, "task_id")
    return _api_request(
        company_dir=cdir,
        port=port,
        method="POST",
        path=f"/api/v1/tasks/{tid}/undo",
        payload={"reason": ns.reason},
    )


def _dispatch_agent_or_proposal(ns: argparse.Namespace) -> object:
    cdir, port = ns.company_dir, ns.port
    if ns.cmd == "agent":
        if ns.subcmd == "list":
            return _api_request(company_dir=cdir, port=port, method="GET", path="/api/v1/agents")
        body: dict[str, object] = {
            "slug": ns.slug,
            "name": ns.name or ns.slug,
            "harness": ns.harness,
            "model": ns.model,
            "role_summary": ns.role_summary,
            "writable_path_globs": list(ns.writable),
        }
        if ns.allow_connector is not None:
            body["allowed_connectors"] = list(ns.allow_connector)
        if ns.daily_budget_micros is not None:
            body["daily_budget_micros"] = ns.daily_budget_micros
        return _api_request(
            company_dir=cdir, port=port, method="POST", path="/api/v1/agents", payload=body
        )
    if ns.subcmd == "list":
        params = {"status": ns.status} if ns.status else None
        return _api_request(
            company_dir=cdir, port=port, method="GET", path="/api/v1/proposals", params=params
        )
    body = {"action": ns.action, "expected_payload_sha256": ns.sha, "resolution_note": ns.note}
    if ns.reconcile_outcome:
        body["reconcile_outcome"] = ns.reconcile_outcome
    pid = _safe_path_seg(ns.proposal_id, "proposal_id")
    return _api_request(
        company_dir=cdir,
        port=port,
        method="POST",
        path=f"/api/v1/proposals/{pid}/resolve",
        payload=body,
    )


def _dispatch_secret(ns: argparse.Namespace) -> object:
    cdir, port = ns.company_dir, ns.port
    if ns.subcmd == "list":
        return _api_request(company_dir=cdir, port=port, method="GET", path="/api/v1/secrets")
    if ns.subcmd == "revoke":
        sid = _safe_path_seg(ns.secret_id, "secret_id")
        return _api_request(
            company_dir=cdir,
            port=port,
            method="POST",
            path=f"/api/v1/secrets/{sid}/revoke",
        )
    plaintext = sys.stdin.read().rstrip("\r\n")
    return _api_request(
        company_dir=cdir,
        port=port,
        method="POST",
        path="/api/v1/secrets",
        payload={"slug": ns.slug, "scope": ns.scope, "plaintext": plaintext},
    )


def _dispatch_connector(ns: argparse.Namespace) -> object:
    cdir, port = ns.company_dir, ns.port
    if ns.subcmd == "list":
        return _api_request(company_dir=cdir, port=port, method="GET", path="/api/v1/connectors")
    body: dict[str, object] = {
        "slug": ns.slug,
        "kind": ns.kind,
        "base_url": ns.base_url,
        "allowed_hosts": list(ns.allow_host),
    }
    if ns.allow_method:
        body["allowed_methods"] = list(ns.allow_method)
    if ns.allow_path:
        body["allowed_paths"] = list(ns.allow_path)
    if ns.allow_tool:
        body["allowed_tools"] = list(ns.allow_tool)
    if ns.operation_rules is not None:
        rules = json.loads(ns.operation_rules.read_text(encoding="utf-8"))
        if not isinstance(rules, list):
            raise ValidationError(
                "invalid_connector_rule", "Operation rules file must contain a JSON array."
            )
        body["operation_rules"] = rules
    if ns.secret_id:
        body["secret_id"] = ns.secret_id
    return _api_request(
        company_dir=cdir, port=port, method="POST", path="/api/v1/connectors", payload=body
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Execute one headless `sourdough` CLI command and return process exit code."""
    ns = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        ns.company_dir = _resolve_company_dir(ns.company_dir)
        ns.port = _resolve_port(ns.port, allow_zero=(ns.cmd == "up"))
        if ns.cmd == "up":
            mode = coerce_sandbox_mode(str(ns.sandbox))
            overrides = parse_codex_config_flags(list(ns.codex_config))
            asyncio.run(
                serve_company(
                    ns.company_dir,
                    control_port=ns.port,
                    worker_host=ns.worker_host,
                    worker_port=ns.worker_port,
                    sandbox_mode=mode,
                    oci_image=ns.oci_image,
                    oci_internal_network=ns.oci_network,
                    worker_user=ns.worker_user,
                    allow_dev_loopback=bool(ns.allow_dev_loopback),
                    allow_private_hosts=bool(ns.allow_private_hosts),
                    codex_config_overrides=overrides,
                    log_level=str(ns.log_level),
                )
            )
            return 0
        if ns.cmd in {"init", "briefing", "policy", "pause", "resume", "audit"}:
            out = _dispatch_core(ns)
        elif ns.cmd == "task":
            out = _dispatch_task(ns)
        elif ns.cmd in {"agent", "proposal"}:
            out = _dispatch_agent_or_proposal(ns)
        elif ns.cmd == "secret":
            out = _dispatch_secret(ns)
        else:
            out = _dispatch_connector(ns)
    except (SourdoughError, RuntimeError, OSError, httpx.HTTPError, ValueError) as exc:
        sys.stderr.write(f"sourdough error: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(out, indent=2, sort_keys=True) + "\n")
    return 0


__all__ = ("main",)

if __name__ == "__main__":
    raise SystemExit(main())

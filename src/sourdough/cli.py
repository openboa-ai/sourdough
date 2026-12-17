"""Thin headless operator CLI (`sourdough`) over the loopback `/api/v1` REST API."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import pathlib
import sys
from typing import TYPE_CHECKING

import httpx

from sourdough.server import build_server_parser, run_server_args

if TYPE_CHECKING:
    from collections.abc import Sequence


def _read_host_token(company_dir: pathlib.Path, explicit_token: str | None) -> str:
    if explicit_token:
        return explicit_token.strip()
    env_tok = os.environ.get("SOURDOUGH_HOST_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tok_file = company_dir / "host.token"
    if not tok_file.is_file():
        raise SystemExit(f"Missing host token at {tok_file}; run `sourdough up` first.")
    return tok_file.read_text(encoding="utf-8").strip()


def _api_request(
    *,
    base_url: str,
    token: str,
    method: str,
    path: str,
    body: object | None = None,
) -> object:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        resp = client.request(method, path, headers=headers, json=body)
    if resp.status_code >= 400:
        sys.stderr.write(f"HTTP {resp.status_code}: {resp.text}\n")
        raise SystemExit(1)
    return resp.json()


def _write_json(data: object) -> int:
    sys.stdout.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return 0


def _parse_kv_options(items: Sequence[str]) -> dict[str, object]:
    out: dict[str, object] = {}
    for raw in items:
        key, sep, val = raw.partition("=")
        if not sep or not key.strip():
            raise SystemExit(f"Invalid --harness-option (expected KEY=JSON): {raw!r}")
        try:
            out[key.strip()] = json.loads(val)
        except json.JSONDecodeError:
            out[key.strip()] = val
    return out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sourdough", description="Sourdough Company OS CLI.")
    parser.add_argument("--company-dir", default=".", help="Sovereign Node directory.")
    parser.add_argument("--url", default="http://127.0.0.1:4310", help="Control Plane URL.")
    parser.add_argument("--token", default=None, help="Override Control Plane Bearer token.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize singleton company.")
    p_init.add_argument("--name", required=True)
    p_init.add_argument("--charter", default=None)

    p_pol = sub.add_parser("policy", help="Policy commands.")
    pol_sub = p_pol.add_subparsers(dest="subcommand", required=True)
    p_pol_set = pol_sub.add_parser("set")
    p_pol_set.add_argument("policy_file")

    p_ws = sub.add_parser("workspace", help="Workspace commands.")
    ws_sub = p_ws.add_subparsers(dest="subcommand", required=True)
    p_ws_att = ws_sub.add_parser("attach")
    p_ws_att.add_argument("--slug", required=True)
    p_ws_att.add_argument("--path", required=True)
    p_ws_att.add_argument("--branch", default="main")

    p_ag = sub.add_parser("agent", help="Agent commands.")
    ag_sub = p_ag.add_subparsers(dest="subcommand", required=True)
    p_ag_add = ag_sub.add_parser("add")
    p_ag_add.add_argument("--slug", required=True)
    p_ag_add.add_argument("--name", default=None)
    p_ag_add.add_argument("--mandate", required=True)
    p_ag_add.add_argument("--harness", required=True)
    p_ag_add.add_argument("--model", required=True)
    p_ag_add.add_argument("--harness-option", action="append", default=[])
    p_ag_add.add_argument("--writable-path", action="append", default=[])
    p_ag_add.add_argument("--allow-connector", action="append", default=None)
    p_ag_add.add_argument("--daily-budget-micros", type=int, default=10_000_000)
    p_ag_add.add_argument("--max-concurrent-runs", type=int, default=2)

    p_wk = sub.add_parser("work", help="Work commands.")
    wk_sub = p_wk.add_subparsers(dest="subcommand", required=True)
    p_wk_cr = wk_sub.add_parser("create")
    p_wk_cr.add_argument("--agent", default=None)
    p_wk_cr.add_argument("--workspace", default=None)
    p_wk_cr.add_argument("--partition", default=None)
    p_wk_cr.add_argument("--priority", type=int, choices=(1, 2, 3), default=2)
    p_wk_cr.add_argument("--title", required=True)
    p_wk_cr.add_argument("--instructions", required=True)
    p_wk_st = wk_sub.add_parser("steer")
    p_wk_st.add_argument("work_id")
    p_wk_st.add_argument("--note", required=True)
    p_wk_cn = wk_sub.add_parser("cancel")
    p_wk_cn.add_argument("work_id")
    p_wk_cn.add_argument("--reason", default="Cancelled by founder")

    p_cs = sub.add_parser("changeset", help="Changeset commands.")
    cs_sub = p_cs.add_subparsers(dest="subcommand", required=True)
    p_cs_un = cs_sub.add_parser("undo")
    p_cs_un.add_argument("changeset_id")
    p_cs_un.add_argument("--reason", default="Founder 1-click undo")

    p_sg = sub.add_parser("signal", help="Signal commands.")
    sg_sub = p_sg.add_subparsers(dest="subcommand", required=True)
    p_sg_sd = sg_sub.add_parser("send")
    p_sg_sd.add_argument("--connector", required=True)
    p_sg_sd.add_argument("--event-id", required=True)
    p_sg_sd.add_argument("--correlation-key", default=None)
    p_sg_sd.add_argument("--payload", required=True)

    sub.add_parser("briefing", help="Fetch $0-LLM founder briefing.")

    p_pr = sub.add_parser("proposal", help="Proposal commands.")
    pr_sub = p_pr.add_subparsers(dest="subcommand", required=True)
    p_pr_rs = pr_sub.add_parser("resolve")
    p_pr_rs.add_argument("proposal_id")
    p_pr_rs.add_argument(
        "--action", choices=("approve", "steer", "reject", "reconcile"), required=True
    )
    p_pr_rs.add_argument("--sha", required=True)
    p_pr_rs.add_argument("--note", default="")
    p_pr_rs.add_argument("--outcome", choices=("succeeded", "failed"), default=None)

    p_sc = sub.add_parser("secret", help="Secret commands.")
    sc_sub = p_sc.add_subparsers(dest="subcommand", required=True)
    p_sc_st = sc_sub.add_parser("set")
    p_sc_st.add_argument("--slug", required=True)
    p_sc_st.add_argument("--scope", choices=("connector", "llm_provider"), required=True)
    p_sc_st.add_argument("--value", default=None)

    p_cn = sub.add_parser("connector", help="Connector commands.")
    cn_sub = p_cn.add_subparsers(dest="subcommand", required=True)
    p_cn_ad = cn_sub.add_parser("add")
    p_cn_ad.add_argument("--slug", required=True)
    p_cn_ad.add_argument("--kind", choices=("http", "mcp"), default="http")
    p_cn_ad.add_argument("--base-url", required=True)
    p_cn_ad.add_argument("--allow-host", action="append", default=[])
    p_cn_ad.add_argument("--allow-method", action="append", default=[])
    p_cn_ad.add_argument("--allow-path", action="append", default=[])
    p_cn_ad.add_argument("--allow-tool", action="append", default=[])
    p_cn_ad.add_argument("--operation-rules", default=None)
    p_cn_ad.add_argument("--reconcile-rules", default=None)

    p_pa = sub.add_parser("pause", help="0ms Company Pause.")
    p_pa.add_argument("--reason", default="Founder pause")
    sub.add_parser("resume", help="Resume paused company.")
    return parser


def _dispatch_core(ns: argparse.Namespace, base_url: str, token: str) -> object:
    cmd = str(ns.command)
    if cmd == "init":
        charter = (
            pathlib.Path(str(ns.charter)).read_text(encoding="utf-8")
            if ns.charter
            else "# Company Charter\n"
        )
        return _api_request(
            base_url=base_url,
            token=token,
            method="POST",
            path="/api/v1/company/init",
            body={"name": ns.name, "charter_md": charter},
        )
    if cmd == "policy":
        policy = json.loads(pathlib.Path(str(ns.policy_file)).read_text(encoding="utf-8"))
        return _api_request(
            base_url=base_url,
            token=token,
            method="PUT",
            path="/api/v1/company/policy",
            body={"policy": policy},
        )
    if cmd == "workspace":
        return _api_request(
            base_url=base_url,
            token=token,
            method="POST",
            path="/api/v1/workspaces",
            body={"slug": ns.slug, "root_path": ns.path, "default_branch": ns.branch},
        )
    if cmd == "briefing":
        return _api_request(base_url=base_url, token=token, method="GET", path="/api/v1/briefing")
    if cmd == "pause":
        return _api_request(
            base_url=base_url,
            token=token,
            method="POST",
            path="/api/v1/company/pause",
            body={"reason": ns.reason},
        )
    return _api_request(
        base_url=base_url, token=token, method="POST", path="/api/v1/company/resume"
    )


def _dispatch_ops(ns: argparse.Namespace, base_url: str, token: str) -> object:
    cmd = str(ns.command)
    if cmd == "agent":
        return _api_request(
            base_url=base_url,
            token=token,
            method="POST",
            path="/api/v1/agents",
            body={
                "slug": ns.slug,
                "name": ns.name or ns.slug,
                "mandate": ns.mandate,
                "harness": ns.harness,
                "model": ns.model,
                "harness_options": _parse_kv_options(ns.harness_option),
                "writable_paths": ns.writable_path,
                "allowed_connectors": ns.allow_connector,
                "daily_budget_micros": ns.daily_budget_micros,
                "max_concurrent_runs": ns.max_concurrent_runs,
            },
        )
    if cmd == "work":
        if ns.subcommand == "create":
            return _api_request(
                base_url=base_url,
                token=token,
                method="POST",
                path="/api/v1/work",
                body={
                    "title": ns.title,
                    "instructions": ns.instructions,
                    "agent_slug": ns.agent,
                    "workspace_slug": ns.workspace,
                    "partition_key": ns.partition,
                    "priority": ns.priority,
                },
            )
        if ns.subcommand == "steer":
            return _api_request(
                base_url=base_url,
                token=token,
                method="POST",
                path=f"/api/v1/work/{ns.work_id}/steer",
                body={"note": ns.note},
            )
        return _api_request(
            base_url=base_url,
            token=token,
            method="POST",
            path=f"/api/v1/work/{ns.work_id}/cancel",
            body={"reason": ns.reason},
        )
    if cmd == "changeset":
        return _api_request(
            base_url=base_url,
            token=token,
            method="POST",
            path=f"/api/v1/changesets/{ns.changeset_id}/undo",
            body={"reason": ns.reason},
        )
    if cmd == "proposal":
        return _api_request(
            base_url=base_url,
            token=token,
            method="POST",
            path=f"/api/v1/proposals/{ns.proposal_id}/resolve",
            body={
                "action": ns.action,
                "expected_payload_sha256": ns.sha,
                "resolution_note": ns.note,
                "reconcile_outcome": ns.outcome,
            },
        )
    return _dispatch_external(ns, base_url, token)


def _dispatch_external(ns: argparse.Namespace, base_url: str, token: str) -> object:
    cmd = str(ns.command)
    if cmd == "signal":
        payload = json.loads(pathlib.Path(str(ns.payload)).read_text(encoding="utf-8"))
        return _api_request(
            base_url=base_url,
            token=token,
            method="POST",
            path="/api/v1/signals",
            body={
                "connector_slug": ns.connector,
                "external_event_id": ns.event_id,
                "correlation_key": ns.correlation_key,
                "payload": payload,
            },
        )
    if cmd == "secret":
        if ns.value is not None:
            plaintext = str(ns.value)
        elif not sys.stdin.isatty():
            plaintext = sys.stdin.read().rstrip("\r\n")
        else:
            plaintext = getpass.getpass("Secret value: ")
        return _api_request(
            base_url=base_url,
            token=token,
            method="POST",
            path="/api/v1/secrets",
            body={"slug": ns.slug, "scope": ns.scope, "plaintext": plaintext},
        )
    op_rules = (
        json.loads(pathlib.Path(str(ns.operation_rules)).read_text(encoding="utf-8"))
        if ns.operation_rules
        else []
    )
    rec_rules = (
        json.loads(pathlib.Path(str(ns.reconcile_rules)).read_text(encoding="utf-8"))
        if ns.reconcile_rules
        else []
    )
    return _api_request(
        base_url=base_url,
        token=token,
        method="POST",
        path="/api/v1/connectors",
        body={
            "slug": ns.slug,
            "kind": ns.kind,
            "base_url": ns.base_url,
            "allowed_hosts": ns.allow_host,
            "allowed_methods": ns.allow_method,
            "allowed_paths": ns.allow_path,
            "allowed_tools": ns.allow_tool,
            "operation_rules": op_rules,
            "reconcile_rules": rec_rules,
        },
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `sourdough`."""
    args = list(argv) if argv is not None else sys.argv[1:]
    if args and args[0] == "up":
        ns_up = build_server_parser().parse_args(args[1:])
        return run_server_args(ns_up)
    ns = _build_parser().parse_args(args)
    token = _read_host_token(pathlib.Path(str(ns.company_dir)), ns.token)
    if str(ns.command) in {"init", "policy", "workspace", "briefing", "pause", "resume"}:
        result = _dispatch_core(ns, str(ns.url), token)
    else:
        result = _dispatch_ops(ns, str(ns.url), token)
    return _write_json(result)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

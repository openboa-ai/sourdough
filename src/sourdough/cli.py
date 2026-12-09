"""Thin operator CLI talking strictly over :8080 Admin API (zero direct SQLite)."""

from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import sys
from collections.abc import Sequence
from typing import Any

import httpx

from sourdough.company.admin import load_template_bundle, write_export_bundle
from sourdough.foundation.errors import SourdoughError


def _admin_url(override: str | None) -> str:
    return (override or os.environ.get("SOURDOUGH_ADMIN_URL", "http://127.0.0.1:8080")).rstrip("/")


def _auth_headers(token_override: str | None = None) -> dict[str, str]:
    token = (token_override or os.environ.get("SOURDOUGH_ADMIN_TOKEN") or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _format_error_response(resp: httpx.Response) -> str:
    """Format RFC 9457 application/problem+json errors cleanly while preserving details."""
    try:
        parsed = resp.json()
    except ValueError:
        return resp.text
    if isinstance(parsed, dict) and ("detail" in parsed or "title" in parsed):
        err_obj: dict[str, Any] = {
            "ok": False,
            "status": resp.status_code,
            "code": parsed.get("code") or parsed.get("title") or "error",
            "detail": parsed.get("detail") or parsed.get("title") or resp.text,
        }
        if parsed.get("hint"):
            err_obj["hint"] = parsed["hint"]
        if parsed.get("trace_id"):
            err_obj["trace_id"] = parsed["trace_id"]
        return json.dumps(err_obj)
    return resp.text


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sourdough", description="Sourdough operator CLI.")
    parser.add_argument("--admin-url", default=None, help="Admin ingress base URL (:8080).")
    parser.add_argument(
        "--admin-token", default=None, help="Bearer token (defaults to SOURDOUGH_ADMIN_TOKEN)."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("health", help="Check Control Plane /healthz.")
    sub.add_parser("status", help="Inspect company status.")

    init_p = sub.add_parser("init", help="Idempotent Day-0 company bootstrap via :8080.")
    init_p.add_argument("--template", default="templates/founding", help="External template dir.")
    init_p.add_argument("--charter", default=None, help="Optional custom CHARTER.md path.")
    init_p.add_argument(
        "--start", action="store_true", help="Create founding kickoff initiative for CEO."
    )

    exp_p = sub.add_parser("export", help="Export secret-free portable team bundle via :8080.")
    exp_p.add_argument("--out", required=True, help="Output directory for portable team bundle.")

    pause_p = sub.add_parser("pause", help="Engage external Operational Pause (Kill Switch).")
    pause_p.add_argument("scope", help="company:all | agent:<id> | connector:<name>")
    pause_p.add_argument("--reason", default="Operator pause")

    res_p = sub.add_parser("resume", help="Resume an Operational Pause scope.")
    res_p.add_argument("scope", help="company:all | agent:<id> | connector:<name>")

    cfg = sub.add_parser("config", help="Read or patch RuntimeConfig.")
    cfg_sub = cfg.add_subparsers(dest="cfg_cmd", required=True)
    cfg_sub.add_parser("get", help="Fetch RuntimeConfig, base_hash, and JSON Schema.")
    cfg_patch = cfg_sub.add_parser("patch", help="Apply CAS-guarded RFC 7396 config patch.")
    cfg_patch.add_argument("--base-hash", required=True)
    cfg_patch.add_argument("--json", dest="patch_json", required=True)
    cfg_patch.add_argument("--replace-paths", default="")

    call_p = sub.add_parser("call", help="Invoke an ActionGateway action as Board.")
    call_p.add_argument("action")
    call_p.add_argument("--json", dest="args_json", default="{}")
    call_p.add_argument("--dry-run", action="store_true")
    return parser


def _execute(
    ns: argparse.Namespace, client: httpx.Client, base: str, headers: dict[str, str]
) -> httpx.Response:
    if ns.command == "health":
        return client.get(f"{base}/healthz", headers=headers)
    if ns.command == "status":
        return client.get(f"{base}/v1/admin/status", headers=headers)
    if ns.command == "init":
        charter = pathlib.Path(ns.charter) if ns.charter else None
        team_spec, repo_files = load_template_bundle(
            pathlib.Path(ns.template), charter_path=charter
        )
        files_b64 = {k: base64.b64encode(v).decode("ascii") for k, v in repo_files.items()}
        return client.post(
            f"{base}/v1/admin/bootstrap",
            headers=headers,
            json={"team": team_spec, "repo_files_b64": files_b64, "start": bool(ns.start)},
        )
    if ns.command == "export":
        return client.post(f"{base}/v1/admin/export", headers=headers)
    if ns.command == "pause":
        return client.post(
            f"{base}/v1/admin/pause",
            headers=headers,
            json={"scope": ns.scope, "reason": ns.reason},
        )
    if ns.command == "resume":
        return client.delete(f"{base}/v1/admin/pause/{ns.scope}", headers=headers)
    if ns.command == "config" and ns.cfg_cmd == "get":
        return client.get(f"{base}/v1/admin/config", headers=headers)
    if ns.command == "config" and ns.cfg_cmd == "patch":
        replace = [p.strip() for p in str(ns.replace_paths).split(",") if p.strip()]
        body: dict[str, Any] = {
            "base_hash": ns.base_hash,
            "patch": json.loads(ns.patch_json),
            "replace_paths": replace,
        }
        return client.patch(f"{base}/v1/admin/config", headers=headers, json=body)
    if ns.command == "call":
        return client.post(
            f"{base}/v1/admin/actions/call",
            headers=headers,
            json={
                "action": ns.action,
                "args": json.loads(ns.args_json),
                "dry_run": bool(ns.dry_run),
            },
        )
    raise ValueError(f"Unsupported command: {ns.command}")


def main(argv: Sequence[str] | None = None, *, client: httpx.Client | None = None) -> int:
    parser = _build_parser()
    try:
        ns = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    base = _admin_url(ns.admin_url)
    headers = _auth_headers(ns.admin_token)
    own_client = client is None
    http = client or httpx.Client(timeout=30.0)
    try:
        resp = _execute(ns, http, base, headers)
    except (httpx.HTTPError, SourdoughError, OSError, ValueError, KeyError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    finally:
        if own_client:
            http.close()

    if resp.status_code >= 400:
        print(_format_error_response(resp), file=sys.stderr)
        return 1
    if ns.command == "export":
        exported = resp.json()
        written = write_export_bundle(pathlib.Path(ns.out), exported)
        print(json.dumps({"ok": True, "out": ns.out, "files": written}))
        return 0
    print(resp.text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

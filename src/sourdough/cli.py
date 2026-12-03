"""Thin operator CLI talking strictly over :8080 Admin API (zero direct SQLite, REQ-API-08)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from typing import Any

import httpx


def _admin_url(override: str | None) -> str:
    return (override or os.environ.get("SOURDOUGH_ADMIN_URL", "http://127.0.0.1:8080")).rstrip("/")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sourdough", description="Sourdough operator CLI.")
    parser.add_argument("--admin-url", default=None, help="Admin ingress base URL (:8080).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("health", help="Check Control Plane /healthz.")
    sub.add_parser("status", help="Inspect company status.")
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


def _execute(ns: argparse.Namespace, client: httpx.Client, base: str) -> httpx.Response:
    if ns.command == "health":
        return client.get(f"{base}/healthz")
    if ns.command == "status":
        return client.get(f"{base}/v1/admin/status")
    if ns.command == "config" and ns.cfg_cmd == "get":
        return client.get(f"{base}/v1/admin/config")
    if ns.command == "config" and ns.cfg_cmd == "patch":
        replace = [p.strip() for p in str(ns.replace_paths).split(",") if p.strip()]
        body: dict[str, Any] = {
            "base_hash": ns.base_hash,
            "patch": json.loads(ns.patch_json),
            "replace_paths": replace,
        }
        return client.patch(f"{base}/v1/admin/config", json=body)
    if ns.command == "call":
        return client.post(
            f"{base}/v1/admin/actions/call",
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
    own_client = client is None
    http = client or httpx.Client(timeout=30.0)
    try:
        resp = _execute(ns, http, base)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    finally:
        if own_client:
            http.close()

    if resp.status_code >= 400:
        print(resp.text, file=sys.stderr)
        return 1
    print(resp.text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

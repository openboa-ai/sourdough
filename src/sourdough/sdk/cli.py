"""Agent-Native `sd` CLI (stdlib-only, pure JSON stdout, structured JSON stderr)."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections.abc import Sequence
from typing import Any

from sourdough.sdk.client import ActionClientError, SourdoughClient
from sourdough.sdk.verify import run_verify


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sd",
        description="Sourdough agent-native action CLI (pure JSON stdout).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_actions = sub.add_parser("actions", help="List authorized actions.")
    p_actions.add_argument("--q", dest="query", default=None, help="Filter by keyword.")
    p_actions.add_argument("--namespace", default=None, help="Filter by action namespace.")

    p_describe = sub.add_parser("describe", help="Show schema for one authorized action.")
    p_describe.add_argument("action", help="Dot-delimited action name.")

    p_call = sub.add_parser("call", help="Invoke an authorized action.")
    p_call.add_argument("action", help="Dot-delimited action name.")
    arg_src = p_call.add_mutually_exclusive_group()
    arg_src.add_argument("--json", dest="json_str", default=None, help="JSON object arguments.")
    arg_src.add_argument("--file", dest="json_file", default=None, help="Path to JSON file.")
    arg_src.add_argument(
        "--stdin", dest="from_stdin", action="store_true", help="Read JSON arguments from stdin."
    )
    p_call.add_argument("--idempotency-key", default=None, help="Caller idempotency key.")
    p_call.add_argument("--dry-run", action="store_true", help="Validate without mutating state.")
    p_call.add_argument(
        "--fields",
        default="",
        help="Comma-separated response fields to project from data.",
    )

    p_verify = sub.add_parser(
        "verify",
        help="Run /repo/.sourdough/checks.json verification checks strictly inside Plane 2.",
    )
    p_verify.add_argument("--branch", default=None, help="Git ref/branch to diff against base.")
    p_verify.add_argument("--base", default="main", help="Base ref for changed-file filtering.")
    p_verify.add_argument("--work-id", default=None, help="Optional WorkItem ID for receipt link.")
    p_verify.add_argument(
        "--post-thread",
        action="store_true",
        help="Post verification receipt summary to the WorkItem thread.",
    )
    p_verify.add_argument("--repo-root", default=None, help="Override repository root path.")
    return parser


def _load_call_args(ns: argparse.Namespace) -> dict[str, Any]:
    raw: str | None = None
    if ns.json_str is not None:
        raw = ns.json_str
    elif ns.json_file is not None:
        try:
            raw = pathlib.Path(ns.json_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise ActionClientError(
                code="validation_error",
                message=f"Could not read --file '{ns.json_file}': {exc}",
                hint="Verify the file path exists inside the sandbox.",
            ) from None
    elif ns.from_stdin:
        raw = sys.stdin.read()

    if raw is None or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ActionClientError(
            code="validation_error",
            message=f"Invalid JSON input: {exc.msg}",
            hint="Pass a valid JSON object via --json, --file, or --stdin.",
        ) from None
    if not isinstance(parsed, dict):
        raise ActionClientError(
            code="validation_error",
            message="Action arguments must be a JSON object.",
            hint="Wrap parameters in a JSON object, e.g. '{\"limit\": 20}'.",
        )
    return parsed


def _dispatch(ns: argparse.Namespace, client: SourdoughClient) -> dict[str, Any]:
    if ns.command == "actions":
        return client.list_actions(query=ns.query, namespace=ns.namespace).to_dict()
    if ns.command == "describe":
        return client.describe(ns.action).to_dict()
    if ns.command == "call":
        args = _load_call_args(ns)
        fields = [f.strip() for f in str(ns.fields).split(",") if f.strip()]
        return client.call(
            ns.action,
            args,
            idempotency_key=ns.idempotency_key,
            dry_run=bool(ns.dry_run),
            fields=fields,
        ).to_dict()
    raise ActionClientError(
        code="validation_error",
        message=f"Unknown subcommand '{ns.command}'.",
        hint="Use one of: actions, describe, call.",
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for `sd` binary returning exit code 0 on success and non-zero on error."""
    parser = _build_parser()
    try:
        ns = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if ns.command == "verify":
            result = run_verify(
                repo_root=ns.repo_root,
                branch=ns.branch,
                base=ns.base,
                work_id=ns.work_id,
                post_thread=bool(ns.post_thread),
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result.get("passed", False) else 1
        client = SourdoughClient()
        result = _dispatch(ns, client)
    except ActionClientError as exc:
        print(json.dumps(exc.to_payload(), ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

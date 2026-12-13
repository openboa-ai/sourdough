"""L6 `sourdough` CLI: single-command local node (`up`) + thin Ed25519-signed API client."""

from __future__ import annotations

import argparse
import getpass
import html
import ipaddress
import json
import os
import pathlib
import shutil
import stat
import sys
import time
import urllib.parse
import webbrowser
from datetime import timedelta
from typing import TYPE_CHECKING, Final

from sourdough.composition.cli_client import (
    CliIdentity,
    SignedApiClient,
    is_loopback_url,
    load_cli_profile,
    load_or_create_cli_identity,
    resolve_step_up_enrollment,
    save_cli_profile,
    write_file_0600,
)
from sourdough.foundation.clock import SystemClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.types import LlmProviderName, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.llm_bindings import (
    DEFAULT_CLI_BINARIES,
    HostLlmBindingStore,
    validate_binding_method,
    validate_provider_name,
)
from sourdough.platform.sovereignty import HostOperatorStore
from sourdough.security.crypto import (
    canonical_pair_signing_payload,
    canonical_recover_signing_payload,
    ed25519_public_from_private,
    random_token_b64u,
    sign_ed25519,
)
from sourdough.server import build_server_app, run_uvicorn_server

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = (
    "CliIdentity",
    "SignedApiClient",
    "load_cli_profile",
    "load_or_create_cli_identity",
    "main",
    "save_cli_profile",
)


def _print_result(data: object, *, as_json: bool) -> None:
    print(
        json.dumps(data, indent=2, sort_keys=True)
        if (as_json or isinstance(data, dict))
        else str(data)
    )


def _resolve_company_id(args: argparse.Namespace, data_dir: pathlib.Path) -> str:
    explicit = getattr(args, "company", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    prof = load_cli_profile(data_dir)
    cid = prof.get("company_id", "").strip()
    if not cid:
        raise SystemExit(
            "No active company selected. Pass --company <id> or run `sourdough company use <id>`."
        )
    return cid


def _is_loopback_host(host: str) -> bool:
    cleaned = host.strip().lower()
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _cmd_up(args: argparse.Namespace, data_dir: pathlib.Path) -> int:
    raw_env = (os.environ.get("ENV") or os.environ.get("SOURDOUGH_ENV") or "development").strip()
    if raw_env == "production":
        raise SystemExit(
            "`sourdough up` is for local development only; "
            "run `sourdough-server` with explicit production isolation flags for ENV=production."
        )
    if raw_env not in {"development", "test"}:
        raise SystemExit(f"Unsupported ENV value: {raw_env!r}")
    ident = load_or_create_cli_identity(data_dir)
    host_store = HostOperatorStore(data_dir)
    host_store.add_operator_key(ident.public_key_b64u)
    bind_host = str(args.host)
    is_loopback = _is_loopback_host(bind_host)
    try:
        has_cli = is_loopback and HostLlmBindingStore(data_dir).has_cli_bindings()
    except SourdoughError as exc:
        raise SystemExit(exc.message) from exc
    allow_cli = bool(args.allow_local_cli_llm) or has_cli
    cfg = RuntimeConfig(
        env="test" if raw_env == "test" else "development",
        data_dir=data_dir,
        host=bind_host,
        port=int(args.port),
        single_company=bool(args.single_company),
        execution_suspended=bool(args.execution_suspended),
        allow_local_dev_stepup=is_loopback,
        allow_local_cli_llm=allow_cli,
    )
    repo_dist = pathlib.Path(__file__).resolve().parents[2] / "apps" / "client" / "dist"
    app, node = build_server_app(cfg, static_client_dir=repo_dist if repo_dist.is_dir() else None)
    print(f"Sourdough Sovereign Node listening on http://{cfg.host}:{cfg.port}")
    run_uvicorn_server(app, cfg, on_exit_signal=node.request_shutdown)
    return 0


def _require_str_arg(value: object, flag: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SystemExit(f"Missing required argument: {flag}")
    return value.strip()


def _write_private_open_launcher(data_dir: pathlib.Path, target_url: str) -> pathlib.Path:
    """Write a mode-0600 HTML redirect inside a mode-0700 dir so tokens never enter argv/stdout."""
    launch_dir = data_dir / "launch"
    if launch_dir.is_symlink():
        raise SystemExit(f"Refusing to use symlinked launch directory: {launch_dir}")
    launch_dir.mkdir(parents=True, exist_ok=True)
    launch_dir.chmod(0o700)
    cutoff = time.time() - 120.0
    for old in launch_dir.glob("open-*.html"):
        try:
            if not old.is_symlink() and old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
        except OSError:
            continue
    launch_file = launch_dir / f"open-{random_token_b64u(12)}.html"
    meta_url = html.escape(target_url, quote=True)
    js_url = json.dumps(target_url).replace("<", "\\u003c")
    launcher_html = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="referrer" content="no-referrer">'
        '<meta http-equiv="Cache-Control" content="no-store">'
        f'<meta http-equiv="refresh" content="0;url={meta_url}">'
        "<title>Opening Sourdough</title></head><body>"
        f"<script>window.location.replace({js_url});</script>"
        "<p>Opening Sourdough…</p></body></html>\n"
    )
    write_file_0600(launch_file, launcher_html)
    return launch_file.resolve()


def _cmd_open(args: argparse.Namespace, data_dir: pathlib.Path) -> int:
    profile = load_cli_profile(data_dir)
    base_url = str(args.url or profile.get("url") or "http://127.0.0.1:4310").rstrip("/")
    parsed = urllib.parse.urlparse(base_url)
    if not is_loopback_url(base_url) or parsed.query or parsed.fragment:
        raise SystemExit("`sourdough open` only mints bootstrap tokens for clean loopback URLs.")
    token = random_token_b64u(32)
    HostOperatorStore(data_dir).mint_bootstrap_token(
        sha256_hex(token), expires_iso=format_utc(SystemClock().now_utc() + timedelta(seconds=60))
    )
    target = f"{base_url}/#bootstrap-token={urllib.parse.quote(token, safe='')}"
    launch_file = _write_private_open_launcher(data_dir, target)
    launch_uri = launch_file.as_uri()
    if args.json:
        payload = {
            "url": base_url,
            "launch_file": str(launch_file),
            "launch_uri": launch_uri,
            "expires_in_seconds": 60,
        }
        _print_result(payload, as_json=True)
    else:
        print(f"{base_url} (private 0600 launcher: {launch_file})")
        if not args.no_browser:
            webbrowser.open(launch_uri)
    return 0


def _cmd_migrate(args: argparse.Namespace, data_dir: pathlib.Path) -> int:
    companies_dir = data_dir / "companies"
    migrated: list[str] = []
    if companies_dir.is_dir():
        for entry in sorted(companies_dir.iterdir()):
            if entry.is_dir() and (entry / "state.db").is_file():
                db = CompanyDatabase(entry)
                db.close()
                migrated.append(entry.name)
    _print_result({"migrated_companies": migrated}, as_json=bool(args.json))
    return 0


_LLM_PROVIDER_ENV_VARS: Final[tuple[tuple[LlmProviderName, str], ...]] = (
    ("anthropic", "ANTHROPIC_API_KEY"),
    ("google", "GEMINI_API_KEY"),
    ("openai", "OPENAI_API_KEY"),
)


def _cmd_llm(args: argparse.Namespace, data_dir: pathlib.Path) -> int:
    store, action = HostLlmBindingStore(data_dir), str(args.llm_cmd)
    try:
        if action == "bind":
            provider = validate_provider_name(str(args.provider))
            method = validate_binding_method(str(args.method))
            if method == "api" and args.binary is not None:
                raise SystemExit("--binary is only valid with --method cli.")
            b = store.bind(provider, method=method, binary=args.binary)
            resolved = shutil.which(b.binary) if b.binary else None
            _print_result(
                {
                    "bindings_file": str(store.path),
                    "provider": b.provider,
                    "method": b.method,
                    "binary": b.binary,
                    "cli_binary_installed": resolved is not None if b.binary else None,
                    "cli_binary_path": resolved,
                },
                as_json=bool(args.json),
            )
            return 0
        if action == "unbind":
            provider = validate_provider_name(str(args.provider))
            _print_result(
                {
                    "bindings_file": str(store.path),
                    "provider": provider,
                    "removed": store.unbind(provider),
                },
                as_json=bool(args.json),
            )
            return 0
        bindings = store.list_bindings()
    except SourdoughError as exc:
        raise SystemExit(exc.message) from exc

    providers_out: dict[str, object] = {}
    for p, env_var in _LLM_PROVIDER_ENV_VARS:
        bound = bindings.get(p)
        resolved = shutil.which(
            bound.binary if (bound and bound.binary) else DEFAULT_CLI_BINARIES[p]
        )
        providers_out[p] = {
            "binding": bound.to_dict() if bound is not None else None,
            "default_cli_binary": DEFAULT_CLI_BINARIES[p],
            "cli_binary_installed": resolved is not None,
            "cli_binary_path": resolved,
            "host_api_key_env": env_var,
            "host_api_key_env_set": bool(os.environ.get(env_var, "").strip()),
        }
    _print_result(
        {
            "bindings_file": str(store.path),
            "has_cli_bindings": any(b.method == "cli" for b in bindings.values()),
            "providers": providers_out,
        },
        as_json=bool(args.json),
    )
    return 0


def _save_active_profile(data_dir: pathlib.Path, *, url: str, company_id: str) -> None:
    prof = load_cli_profile(data_dir)
    prof["company_id"] = company_id
    prof["url"] = url
    save_cli_profile(data_dir, prof)


def _step_up_fields_from_args(
    args: argparse.Namespace,
    client: SignedApiClient,
    data_dir: pathlib.Path,
    *,
    require_owner: bool,
) -> dict[str, object]:
    return resolve_step_up_enrollment(
        base_url=client.base_url,
        data_dir=data_dir,
        requested_kind=str(args.step_up_kind),
        credential_id=args.step_up_credential_id,
        public_key_cose=args.step_up_public_key_cose,
        require_owner_credential=require_owner,
    )


def _cmd_company(args: argparse.Namespace, client: SignedApiClient, data_dir: pathlib.Path) -> int:
    action = str(args.company_cmd)
    if action == "list":
        code, data = client.request_json("GET", "/api/v1/companies", scope="host")
        _print_result(data, as_json=bool(args.json))
        return 0 if code == 200 else 1
    if action == "create":
        body: dict[str, object] = {
            "slug": str(args.slug),
            "name": str(args.name),
            "owner_display_name": str(args.owner_name),
            "owner_device_name": "Local CLI",
            "owner_device_kind": "cli",
            **_step_up_fields_from_args(args, client, data_dir, require_owner=True),
        }
        code, data = client.request_json("POST", "/api/v1/companies", scope="host", json_body=body)
        company_obj = data.get("company")
        if code == 201 and isinstance(company_obj, dict):
            _save_active_profile(
                data_dir, url=client.base_url, company_id=str(company_obj.get("company_id", ""))
            )
        _print_result(data, as_json=bool(args.json))
        return 0 if code == 201 else 1
    if action == "use":
        _save_active_profile(data_dir, url=client.base_url, company_id=str(args.company_id))
        _print_result({"active_company_id": str(args.company_id)}, as_json=bool(args.json))
        return 0
    if action == "import":
        raw = pathlib.Path(str(args.bundle)).read_bytes()
        code, data = client.request_json(
            "POST", "/api/v1/companies/import", scope="host", raw_body=raw
        )
        _print_result(data, as_json=bool(args.json))
        return 0 if code == 201 else 1
    return _cmd_company_instance(args, action, client, data_dir)


def _cmd_company_instance(
    args: argparse.Namespace,
    action: str,
    client: SignedApiClient,
    data_dir: pathlib.Path,
) -> int:
    cid = _resolve_company_id(args, data_dir)
    if action == "status":
        code, data = client.request_json("GET", f"/api/v1/companies/{cid}", scope=cid)
    elif action == "pause":
        code, data = client.request_json(
            "POST",
            f"/api/v1/companies/{cid}/pause",
            scope=cid,
            json_body={"reason": str(args.reason or "CLI pause")},
        )
    elif action == "resume":
        code, data = client.request_json(
            "POST",
            f"/api/v1/companies/{cid}/resume",
            scope=cid,
            json_body={"reason": str(args.reason or "CLI resume")},
            step_up_company_id=cid,
        )
    elif action == "delete":
        code, data = client.request_json(
            "DELETE",
            f"/api/v1/companies/{cid}",
            scope=cid,
            step_up_company_id=cid,
            confirm_slug=str(args.confirm_slug),
        )
    elif action == "export":
        mode = str(args.mode)
        code, raw = client.request_bytes(
            "GET", f"/api/v1/companies/{cid}/export?mode={mode}", scope=cid
        )
        if code == 200:
            out_path = pathlib.Path(str(args.output))
            write_file_0600(out_path, raw)
            data = {"exported": str(out_path), "bytes": len(raw), "mode": mode}
        else:
            data = {"error": raw.decode("utf-8", errors="replace")}
    elif action == "move":
        return _cmd_company_move(args, cid, client, data_dir)
    else:
        raise SystemExit(f"Unsupported company action: {action}")
    _print_result(data, as_json=bool(args.json))
    return 0 if code in {200, 201, 202} else 1


def _fetch_all_items(
    client: SignedApiClient, base_path: str, *, scope: str, max_pages: int = 50
) -> tuple[int, list[dict[str, object]]]:
    """Fetch all cursor-paginated items, failing closed (`502`) if truncated or malformed."""
    out: list[dict[str, object]] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(max_pages):
        q = f"limit=200&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else "limit=200"
        code, payload = client.request_json("GET", f"{base_path}?{q}", scope=scope)
        if code != 200:
            return code, out
        items = payload.get("items")
        if not isinstance(items, list):
            return 502, out
        out.extend(it for it in items if isinstance(it, dict))
        if not payload.get("has_more"):
            return 200, out
        nxt = payload.get("next_cursor")
        if not isinstance(nxt, str) or not nxt or nxt in seen:
            return 502, out
        seen.add(nxt)
        cursor = nxt
    return 502, out


def _inspect_target_handoff(
    target: SignedApiClient, target_cid: str
) -> tuple[bool, list[str], list[str]]:
    """Return `(ok, awaiting_rebind_secret_ids, channel_webhook_urls)` on target node."""
    s_code, secrets = _fetch_all_items(
        target, f"/api/v1/companies/{target_cid}/secrets", scope=target_cid
    )
    c_code, connectors = _fetch_all_items(
        target, f"/api/v1/companies/{target_cid}/connectors", scope=target_cid
    )
    if s_code != 200 or c_code != 200:
        return False, [], []
    rebind = [str(s.get("secret_id", "")) for s in secrets if s.get("status") == "awaiting_rebind"]
    webhooks = [
        f"{target.base_url}/api/v1/companies/{target_cid}/connectors/{c.get('connector_id')}/webhook"
        for c in connectors
        if c.get("kind") == "channel" and c.get("status") != "disabled"
    ]
    return True, rebind, webhooks


def _fail_move(payload: dict[str, object], *, as_json: bool, code: int = 1) -> int:
    _print_result(payload, as_json=as_json)
    return code


def _finalize_moved_target(
    target: SignedApiClient,
    *,
    source_cid: str,
    target_cid: str,
    import_receipt: dict[str, object],
    data_dir: pathlib.Path,
    as_json: bool,
) -> int:
    base: dict[str, object] = {
        "paused_source": source_cid,
        "target": target.base_url,
        "target_company_id": target_cid,
        "import_receipt": import_receipt,
    }
    ok, rebind, webhooks = _inspect_target_handoff(target, target_cid)
    if not ok:
        return _fail_move(
            {**base, "status": "imported_paused_inspection_failed", "target_paused": True},
            as_json=as_json,
        )
    if rebind or webhooks:
        resume_cmd = (
            f"sourdough --url {target.base_url} --company {target_cid} "
            "company resume --reason 'Complete guided move'"
        )
        return _fail_move(
            {
                **base,
                "status": "awaiting_target_handoff",
                "target_paused": True,
                "awaiting_rebind_secret_ids": rebind,
                "webhook_urls_to_update": webhooks,
                "next_steps": [
                    "Rotate awaiting_rebind secrets via POST /secrets/{id}/rotate",
                    "Update inbound channel webhooks to webhook_urls_to_update",
                    f"Resume target: {resume_cmd}",
                ],
            },
            as_json=as_json,
            code=2,
        )
    r_code, r_data = target.request_json(
        "POST",
        f"/api/v1/companies/{target_cid}/resume",
        scope=target_cid,
        json_body={"reason": "Guided move target activation"},
        step_up_company_id=target_cid,
    )
    if r_code != 200:
        return _fail_move(
            {
                **base,
                "status": "imported_paused_resume_failed",
                "target_paused": True,
                "resume_error": r_data,
            },
            as_json=as_json,
        )
    _save_active_profile(data_dir, url=target.base_url, company_id=target_cid)
    return _fail_move(
        {**base, "status": "completed", "target_paused": False}, as_json=as_json, code=0
    )


def _cmd_company_move(
    args: argparse.Namespace,
    cid: str,
    source: SignedApiClient,
    data_dir: pathlib.Path,
    *,
    target_client: SignedApiClient | None = None,
) -> int:
    """Split-brain-safe move: pause source -> check in-flight -> export -> import -> handoff."""
    as_json = bool(args.json)
    p_code, p_data = source.request_json(
        "POST", f"/api/v1/companies/{cid}/pause", scope=cid, json_body={"reason": "Guided move"}
    )
    if p_code != 200:
        return _fail_move(p_data, as_json=as_json)
    a_code, actions = _fetch_all_items(
        source, f"/api/v1/companies/{cid}/external-actions", scope=cid
    )
    in_flight = [
        str(a.get("external_action_id", ""))
        for a in actions
        if a.get("status") in {"executing", "unknown"}
    ]
    if a_code != 200 or in_flight:
        st = "blocked_in_flight_external_actions" if in_flight else "external_actions_check_failed"
        return _fail_move(
            {"status": st, "paused_source": cid, "in_flight_external_action_ids": in_flight},
            as_json=as_json,
        )
    e_code, bundle = source.request_bytes(
        "GET", f"/api/v1/companies/{cid}/export?mode=snapshot", scope=cid
    )
    if e_code != 200:
        return _fail_move({"error": bundle.decode("utf-8", errors="replace")}, as_json=as_json)
    owns_target = target_client is None
    target = target_client or SignedApiClient(base_url=str(args.to), identity=source.identity)
    try:
        i_code, i_data = target.request_json(
            "POST", "/api/v1/companies/import", scope="host", raw_body=bundle
        )
        if i_code != 201:
            return _fail_move(
                {"paused_source": cid, "target": target.base_url, "import_receipt": i_data},
                as_json=as_json,
            )
        return _finalize_moved_target(
            target,
            source_cid=cid,
            target_cid=str(i_data.get("company_id", cid)),
            import_receipt=i_data,
            data_dir=data_dir,
            as_json=as_json,
        )
    finally:
        if owns_target:
            target.close()


def _cmd_raw_api(
    args: argparse.Namespace,
    client: SignedApiClient,
    data_dir: pathlib.Path,
) -> int:
    scope = "host" if str(args.scope) == "host" else _resolve_company_id(args, data_dir)
    req_path = str(args.path)
    if not req_path.startswith("/"):
        raise SystemExit("API path must start with '/'.")
    body_obj: dict[str, object] | None = None
    if args.body:
        try:
            parsed_body = json.loads(args.body)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"Invalid --body JSON: {exc}") from exc
        if not isinstance(parsed_body, dict):
            raise SystemExit("--body must be a JSON object.")
        body_obj = {str(k): v for k, v in parsed_body.items()}
    code, data = client.request_json(
        str(args.method),
        req_path,
        scope=scope,
        json_body=body_obj,
        step_up_company_id=scope if (args.step_up and scope != "host") else None,
    )
    _print_result(data, as_json=bool(args.json))
    return 0 if 200 <= code < 300 else 1


def _cmd_resource_api(
    args: argparse.Namespace,
    client: SignedApiClient,
    data_dir: pathlib.Path,
) -> int:
    cmd = str(args.cmd)
    if cmd == "api":
        return _cmd_raw_api(args, client, data_dir)

    cid = _resolve_company_id(args, data_dir)
    if cmd == "briefing":
        if args.ack:
            code, data = client.request_json(
                "POST", f"/api/v1/companies/{cid}/briefing/ack", scope=cid, json_body={}
            )
        else:
            q = f"?since={urllib.parse.quote(args.since, safe='')}" if args.since else ""
            code, data = client.request_json(
                "GET", f"/api/v1/companies/{cid}/briefing{q}", scope=cid
            )
    elif cmd in {"budget", "metrics", "audit"}:
        code, data = client.request_json("GET", f"/api/v1/companies/{cid}/{cmd}", scope=cid)
    elif cmd == "policy":
        if args.policy_file:
            payload = json.loads(pathlib.Path(str(args.policy_file)).read_text(encoding="utf-8"))
            code, data = client.request_json(
                "PUT",
                f"/api/v1/companies/{cid}/policy",
                scope=cid,
                json_body=payload,
                step_up_company_id=cid,
            )
        else:
            code, data = client.request_json("GET", f"/api/v1/companies/{cid}/policy", scope=cid)
    else:
        return _cmd_domain_subcommand(cmd, args, client, cid, data_dir)
    _print_result(data, as_json=bool(args.json))
    return 0 if 200 <= code < 300 else 1


def _cmd_domain_subcommand(
    cmd: str,
    args: argparse.Namespace,
    client: SignedApiClient,
    cid: str,
    data_dir: pathlib.Path,
) -> int:
    if cmd == "agent":
        sub = str(args.sub)
        if sub == "list":
            code, data = client.request_json("GET", f"/api/v1/companies/{cid}/agents", scope=cid)
        elif sub == "create":
            code, data = client.request_json(
                "POST",
                f"/api/v1/companies/{cid}/agents",
                scope=cid,
                json_body={
                    "slug": _require_str_arg(args.slug, "--slug"),
                    "name": _require_str_arg(args.name, "--name"),
                    "role_summary": str(args.role or ""),
                    "model_preference": str(args.model),
                },
                step_up_company_id=cid,
            )
        else:
            agent_id = _require_str_arg(args.agent_id, "--agent-id")
            code, data = client.request_json(
                "POST", f"/api/v1/companies/{cid}/agents/{agent_id}/{sub}", scope=cid
            )
    elif cmd == "task":
        code, data = _dispatch_task_cli(args, client, cid)
    elif cmd == "proposal":
        code, data = _dispatch_proposal_cli(args, client, cid)
    elif cmd == "member":
        code, data = _dispatch_member_cli(args, client, cid)
    elif cmd == "device":
        code, data = _dispatch_device_cli(args, client, cid)
    elif cmd == "pair":
        code, data = _dispatch_pair_cli(args, client, cid, data_dir)
    elif cmd == "recover":
        code, data = _dispatch_recover_cli(args, client, cid, data_dir)
    else:
        code, data = client.request_json("GET", f"/api/v1/companies/{cid}/{cmd}s", scope=cid)
    _print_result(data, as_json=bool(args.json))
    return 0 if 200 <= code < 300 else 1


def _request_with_conditional_step_up(
    client: SignedApiClient,
    method: str,
    path_and_query: str,
    *,
    company_id: str,
    json_body: dict[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    code, data = client.request_json(
        method,
        path_and_query,
        scope=company_id,
        json_body=json_body,
    )
    err = data.get("error")
    if code == 403 and isinstance(err, dict) and err.get("code") == "step_up_required":
        return client.request_json(
            method,
            path_and_query,
            scope=company_id,
            json_body=json_body,
            step_up_company_id=company_id,
        )
    return code, data


def _dispatch_member_cli(
    args: argparse.Namespace, client: SignedApiClient, cid: str
) -> tuple[int, dict[str, object]]:
    sub = str(args.sub or "list")
    if sub == "list":
        return client.request_json("GET", f"/api/v1/companies/{cid}/members", scope=cid)
    member_id = _require_str_arg(args.member_id, "--member-id")
    if sub == "role":
        role = _require_str_arg(args.role, "--role")
        return client.request_json(
            "PATCH",
            f"/api/v1/companies/{cid}/members/{member_id}",
            scope=cid,
            json_body={"role": role},
            step_up_company_id=cid,
        )
    return client.request_json(
        "DELETE",
        f"/api/v1/companies/{cid}/members/{member_id}",
        scope=cid,
        step_up_company_id=cid,
    )


def _dispatch_device_cli(
    args: argparse.Namespace, client: SignedApiClient, cid: str
) -> tuple[int, dict[str, object]]:
    sub = str(args.sub or "list")
    if sub == "list":
        return client.request_json("GET", f"/api/v1/companies/{cid}/devices", scope=cid)
    device_id = _require_str_arg(args.device_id, "--device-id")
    return _request_with_conditional_step_up(
        client,
        "DELETE",
        f"/api/v1/companies/{cid}/devices/{device_id}",
        company_id=cid,
    )


def _dispatch_task_cli(
    args: argparse.Namespace, client: SignedApiClient, cid: str
) -> tuple[int, dict[str, object]]:
    sub = str(args.sub)
    if sub == "list":
        return client.request_json("GET", f"/api/v1/companies/{cid}/tasks", scope=cid)
    if sub == "create":
        return client.request_json(
            "POST",
            f"/api/v1/companies/{cid}/tasks",
            scope=cid,
            json_body={
                "title": _require_str_arg(args.title, "--title"),
                "description": str(args.description or ""),
                "owner_agent_id": args.agent,
            },
        )
    task_id = _require_str_arg(args.task_id, "--task-id")
    if sub == "steer":
        return client.request_json(
            "POST",
            f"/api/v1/companies/{cid}/tasks/{task_id}/steer",
            scope=cid,
            json_body={"message": _require_str_arg(args.message, "--message")},
        )
    if sub == "undo":
        return _request_with_conditional_step_up(
            client,
            "POST",
            f"/api/v1/companies/{cid}/tasks/{task_id}/undo",
            company_id=cid,
            json_body={"reason": args.reason},
        )
    if sub == "cancel":
        return client.request_json(
            "POST", f"/api/v1/companies/{cid}/tasks/{task_id}/cancel", scope=cid
        )
    return client.request_json("GET", f"/api/v1/companies/{cid}/tasks/{task_id}", scope=cid)


def _dispatch_proposal_cli(
    args: argparse.Namespace, client: SignedApiClient, cid: str
) -> tuple[int, dict[str, object]]:
    sub = str(args.sub)
    if sub == "list":
        return client.request_json("GET", f"/api/v1/companies/{cid}/proposals", scope=cid)
    proposal_id = _require_str_arg(args.proposal_id, "--proposal-id")
    if sub == "show":
        return client.request_json(
            "GET", f"/api/v1/companies/{cid}/proposals/{proposal_id}", scope=cid
        )
    get_code, prop = client.request_json(
        "GET", f"/api/v1/companies/{cid}/proposals/{proposal_id}", scope=cid
    )
    if get_code != 200:
        return get_code, prop
    payload: dict[str, object] = {
        "decision": sub,
        "payload_sha256": str(prop.get("payload_sha256", "")),
        "resolution_note": args.note,
    }
    if sub == "approve":
        return _request_with_conditional_step_up(
            client,
            "POST",
            f"/api/v1/companies/{cid}/proposals/{proposal_id}/resolve",
            company_id=cid,
            json_body=payload,
        )
    return client.request_json(
        "POST",
        f"/api/v1/companies/{cid}/proposals/{proposal_id}/resolve",
        scope=cid,
        json_body=payload,
    )


def _read_private_secret(
    *,
    file_arg: str | None,
    from_stdin: bool,
    label: str,
) -> str:
    """Read a sensitive token/key from stdin or a non-symlink 0600 file (never CLI argv)."""
    if from_stdin or file_arg == "-":
        raw = getpass.getpass(f"{label}: ") if sys.stdin.isatty() else sys.stdin.read()
        value = raw.strip()
        if not value:
            raise SystemExit(f"Empty {label} received from stdin.")
        return value
    if not file_arg:
        raise SystemExit(f"Missing {label} input (use stdin or a 0600 file).")
    p = pathlib.Path(file_arg)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(p), flags)
    except OSError as exc:
        raise SystemExit(f"Cannot safely open {label} file {p}: {exc}") from exc
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SystemExit(f"{label} path {p} must be a regular file.")
        if os.name == "posix" and (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            raise SystemExit(
                f"{label} file {p} must have strict 0600 permissions (no group/other)."
            )
        value = fh.read().strip()
    if not value:
        raise SystemExit(f"{label} file {p} is empty.")
    return value


def _dispatch_pair_cli(
    args: argparse.Namespace,
    client: SignedApiClient,
    cid: str,
    data_dir: pathlib.Path,
) -> tuple[int, dict[str, object]]:
    if args.accept or args.accept_token_file:
        token = _read_private_secret(
            file_arg=args.accept_token_file,
            from_stdin=bool(args.accept),
            label="Pairing invite token",
        )
        step_up_fields = _step_up_fields_from_args(args, client, data_dir, require_owner=False)
        pop = canonical_pair_signing_payload(
            company_id=cid,
            invite_token_sha256=sha256_hex(token),
            new_device_public_key_ed25519=client.identity.public_key_b64u,
        )
        sig = sign_ed25519(client.identity.private_key_b64u, pop)
        pair_body = json.dumps(
            {
                "token": token,
                "device_name": "Paired CLI",
                "device_kind": "cli",
                "new_device_public_key_ed25519": client.identity.public_key_b64u,
                "proof_of_possession_ed25519": sig,
                **step_up_fields,
            },
            sort_keys=True,
        ).encode("utf-8")
        return client.post_unsigned(
            f"/api/v1/companies/{cid}/pair",
            raw_body=pair_body,
            headers={"Content-Type": "application/json"},
        )
    return _request_with_conditional_step_up(
        client,
        "POST",
        f"/api/v1/companies/{cid}/pairing-invites",
        company_id=cid,
        json_body={
            "target_member_id": args.member,
            "invited_role": args.role,
            "invited_display_name": args.display_name,
        },
    )


def _dispatch_recover_cli(
    args: argparse.Namespace,
    client: SignedApiClient,
    cid: str,
    data_dir: pathlib.Path,
) -> tuple[int, dict[str, object]]:
    step_up_fields = _step_up_fields_from_args(args, client, data_dir, require_owner=True)
    rec_priv = _read_private_secret(
        file_arg=str(args.recovery_key),
        from_stdin=False,
        label="Owner recovery key",
    )
    rec_pub = ed25519_public_from_private(rec_priv)
    body = {
        "recovery_public_key_ed25519": rec_pub,
        "target_owner_member_id": str(args.member),
        "new_device_public_key_ed25519": client.identity.public_key_b64u,
        "device_name": "Recovered CLI",
        "device_kind": "cli",
        "revoke_all_other_devices": bool(args.revoke_others),
        **step_up_fields,
    }
    raw = json.dumps(body, sort_keys=True).encode("utf-8")
    ts = str(int(time.time()))
    nonce = random_token_b64u(16)
    payload = canonical_recover_signing_payload(
        company_id=cid,
        target_owner_member_id=str(args.member),
        timestamp_s=ts,
        nonce=nonce,
        body_sha256=sha256_hex(raw),
    )
    sig = sign_ed25519(rec_priv, payload)
    return client.post_unsigned(
        f"/api/v1/companies/{cid}/recover",
        raw_body=raw,
        headers={
            "Content-Type": "application/json",
            "X-Sourdough-Timestamp": ts,
            "X-Sourdough-Nonce": nonce,
            "X-Sourdough-Signature": sig,
        },
    )


def _add_opt_flags(p: argparse.ArgumentParser, *flags: str) -> None:
    for flag in flags:
        p.add_argument(flag, default=None)


def _register_llm_subparser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    common: argparse.ArgumentParser,
) -> None:
    p_llm = sub.add_parser(
        "llm", parents=[common], help="Manage explicit host LLM transport bindings (api|cli)."
    )
    llm_sub = p_llm.add_subparsers(dest="llm_cmd", required=True)
    p_bind = llm_sub.add_parser("bind", parents=[common], help="Bind provider to api or cli.")
    p_bind.add_argument("provider", choices=["anthropic", "google", "openai"])
    p_bind.add_argument("--method", required=True, choices=["api", "cli"])
    p_bind.add_argument("--binary", default=None)
    p_unbind = llm_sub.add_parser("unbind", parents=[common], help="Remove host provider binding.")
    p_unbind.add_argument("provider", choices=["anthropic", "google", "openai"])
    llm_sub.add_parser("status", parents=[common], help="Inspect host LLM bindings and CLI status.")


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", type=pathlib.Path, default=argparse.SUPPRESS)
    for flag in ("--url", "--company"):
        common.add_argument(flag, default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    stepup = argparse.ArgumentParser(add_help=False)
    stepup.add_argument(
        "--step-up-kind", choices=["auto", "webauthn_uv", "local_dev_key", "none"], default="auto"
    )
    _add_opt_flags(stepup, "--step-up-credential-id", "--step-up-public-key-cose")

    parser = argparse.ArgumentParser(
        prog="sourdough", description="Sourdough Sovereign Node CLI.", allow_abbrev=False
    )
    parser.add_argument("--data-dir", type=pathlib.Path, default=pathlib.Path.home() / ".sourdough")
    _add_opt_flags(parser, "--url", "--company")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_up = sub.add_parser("up", parents=[common], help="Start local Sovereign Node + Web UI.")
    p_up.add_argument("--host", default="127.0.0.1")
    p_up.add_argument("--port", type=int, default=4310)
    p_up.add_argument("--single-company", action="store_true")
    p_up.add_argument("--execution-suspended", action="store_true")
    p_up.add_argument("--allow-local-cli-llm", action="store_true")

    p_open = sub.add_parser("open", parents=[common], help="Open local Web UI via 0600 launcher.")
    p_open.add_argument("--no-browser", action="store_true")
    sub.add_parser("migrate", parents=[common], help="Apply additive SQLite migrations.")
    _register_llm_subparser(sub, common)

    p_co = sub.add_parser("company", parents=[common], help="Manage isolated sovereign companies.")
    co_sub = p_co.add_subparsers(dest="company_cmd", required=True)
    co_sub.add_parser("list", parents=[common])
    co_sub.add_parser("status", parents=[common])
    p_cc = co_sub.add_parser("create", parents=[common, stepup])
    p_cc.add_argument("--slug", required=True)
    p_cc.add_argument("--name", required=True)
    p_cc.add_argument("--owner-name", default="Founder")
    co_sub.add_parser("use", parents=[common]).add_argument("company_id")
    co_sub.add_parser("pause", parents=[common]).add_argument("--reason", default="CLI pause")
    co_sub.add_parser("resume", parents=[common]).add_argument("--reason", required=True)
    co_sub.add_parser("delete", parents=[common]).add_argument("--confirm-slug", required=True)
    p_ce = co_sub.add_parser("export", parents=[common])
    p_ce.add_argument("--mode", choices=["declarative", "snapshot"], default="declarative")
    p_ce.add_argument("--output", required=True)
    co_sub.add_parser("import", parents=[common]).add_argument("bundle")
    co_sub.add_parser("move", parents=[common]).add_argument("--to", required=True)

    p_brief = sub.add_parser("briefing", parents=[common], help="View $0-LLM briefing.")
    p_brief.add_argument("--since", default=None)
    p_brief.add_argument("--ack", action="store_true")

    p_agt = sub.add_parser("agent", parents=[common], help="Manage persistent agents.")
    p_agt.add_argument("sub", choices=["list", "create", "pause", "resume", "retire"])
    _add_opt_flags(p_agt, "--agent-id", "--slug", "--name")
    p_agt.add_argument("--role", default="")
    p_agt.add_argument("--model", default="gpt-6-luna")

    p_tsk = sub.add_parser("task", parents=[common], help="Manage tasks.")
    p_tsk.add_argument("sub", choices=["list", "create", "show", "steer", "cancel", "undo"])
    _add_opt_flags(p_tsk, "--task-id", "--title", "--agent", "--message", "--reason")
    p_tsk.add_argument("--description", default="")

    p_prp = sub.add_parser("proposal", parents=[common], help="Inspect/resolve proposals.")
    p_prp.add_argument("sub", choices=["list", "show", "approve", "steer", "reject"])
    _add_opt_flags(p_prp, "--proposal-id", "--note")

    p_pair = sub.add_parser(
        "pair", parents=[common, stepup], help="Create or redeem invites.", allow_abbrev=False
    )
    pair_accept = p_pair.add_mutually_exclusive_group()
    pair_accept.add_argument("--accept", action="store_true", help="Redeem invite from stdin.")
    pair_accept.add_argument("--accept-token-file", default=None, help="Redeem from 0600 file/-.")
    _add_opt_flags(p_pair, "--member", "--role", "--display-name")

    p_rec = sub.add_parser("recover", parents=[common, stepup], help="Recover via recovery key.")
    p_rec.add_argument("--member", required=True)
    p_rec.add_argument("--recovery-key", required=True)
    p_rec.add_argument("--revoke-others", action="store_true")

    sub.add_parser("policy", parents=[common], help="Inspect/set policy.").add_argument(
        "--policy-file", default=None
    )
    p_mem = sub.add_parser("member", parents=[common], help="Manage members.")
    p_mem.add_argument("sub", nargs="?", default="list", choices=["list", "role", "remove"])
    p_mem.add_argument("--member-id", default=None)
    p_mem.add_argument("--role", choices=["owner", "operator", "viewer"], default=None)

    p_dev = sub.add_parser("device", parents=[common], help="Manage paired devices.")
    p_dev.add_argument("sub", nargs="?", default="list", choices=["list", "revoke"])
    p_dev.add_argument("--device-id", default=None)

    for simple in (
        "budget",
        "audit",
        "metrics",
        "session",
        "trigger",
        "finding",
        "connector",
        "secret",
    ):
        sub.add_parser(simple, parents=[common], help=f"Inspect company {simple}s.")

    p_api = sub.add_parser("api", parents=[common], help="Send signed `/api/v1` request.")
    p_api.add_argument("method")
    p_api.add_argument("path")
    p_api.add_argument("--scope", default="company")
    p_api.add_argument("--body", default=None)
    p_api.add_argument("--step-up", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute one `sourdough` CLI command."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    data_dir = pathlib.Path(args.data_dir)
    if args.cmd == "up":
        return _cmd_up(args, data_dir)
    if args.cmd == "open":
        return _cmd_open(args, data_dir)
    if args.cmd == "migrate":
        return _cmd_migrate(args, data_dir)
    if args.cmd == "llm":
        return _cmd_llm(args, data_dir)

    ident = load_or_create_cli_identity(data_dir)
    profile = load_cli_profile(data_dir)
    target_url = str(args.url or profile.get("url") or "http://127.0.0.1:4310")
    client = SignedApiClient(base_url=target_url, identity=ident)
    try:
        if args.cmd == "company":
            return _cmd_company(args, client, data_dir)
        return _cmd_resource_api(args, client, data_dir)
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

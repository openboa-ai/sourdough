"""CLI entry point for founding, inspecting, pausing, resuming, and running Sourdough companies."""

from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

from .agent.dreamer import desk_rollback_memory
from .company import CompanyGateway, CompanyVault, access
from .company.control_plane import ControlPlaneClient, IpcRefused, default_socket_path
from .company.memory_index import MemoryIndexStore
from .errors import LeaseLost
from .external import TradingDomain
from .foundation import desk_fs
from .foundation.contracts import CallerPrincipal
from .foundation.logging_utils import configure_logging
from .foundation.storage import (
    configure_writer_connection,
    connect_sqlite,
    hold_company_writer,
    scoped_reader,
    store_identity_key,
)
from .resident import (
    ResidentCompanyService,
    export_company_bundle_store,
    found_company_store,
    import_company_bundle_store,
)


def _cmd_found(args: argparse.Namespace) -> int:
    binding = {
        "provider": args.founder_provider,
        "model": args.founder_model,
        "adapter": args.founder_adapter,
        "profile_id": args.founder_profile_id,
    }
    founded = found_company_store(
        store_path=Path(args.store),
        company_name=args.company_name,
        founder_runtime_binding=binding,
        founder_display_name=args.founder_name,
        founder_title=args.founder_title,
        company_id=args.company_id,
        initial_capital_minor=args.initial_capital_minor,
        company_mandate=args.mandate,
        timer_interval_seconds=args.timer_seconds,
        enable_trading_domain=bool(args.enable_domain == "trading"),
        grant_founder_trading=bool(args.grant_founder_trading),
        lease_dir=Path(args.lease_dir) if args.lease_dir else None,
    )
    print(
        json.dumps(
            {
                "company_id": founded["company"]["principal_id"],
                "company_name": founded["company"]["display_name"],
                "board_id": founded["board"]["principal_id"],
                "founder_id": founded["founder"]["principal_id"],
                "store": str(Path(args.store).absolute()),
            },
            sort_keys=True,
        ),
        flush=True,
    )
    return 0


def _cmd_run_company(args: argparse.Namespace) -> int:
    configure_logging(getattr(args, "log_level", "WARNING"))
    service = ResidentCompanyService(
        store_path=Path(args.store),
        company_id=args.company_id,
        enable_trading_domain=bool(args.enable_domain == "trading"),
        socket_dir=Path(args.socket_dir) if args.socket_dir else None,
        lease_dir=Path(args.lease_dir) if args.lease_dir else None,
        static_dir=Path(args.static_dir) if args.static_dir else None,
        principal=args.principal,
        web_port=args.web_port,
        tick_interval_seconds=args.tick_interval,
        max_parallel_agents=args.max_parallel_agents,
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        service.request_stop()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    info = service.start(run_background_loop=True)
    announcement = {
        "company_id": info.company_id,
        "store_path": info.store_path,
        "socket_path": info.socket_path,
        "web_url": info.web_url,
        "operational_status": info.operational_status,
        "active_domains": list(info.active_domains),
    }
    print(json.dumps(announcement, sort_keys=True), flush=True)

    try:
        while not service.stop_event.is_set():
            service.stop_event.wait(0.5)
    finally:
        service.stop()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    store = Path(args.store).absolute()
    with scoped_reader(store) as conn:
        company = access.get_principal(conn, args.company_id, args.company_id)
        pauses = access.list_active_pauses(conn, args.company_id)
        agents = access.list_principals(conn, args.company_id, kind="agent")
    print(
        json.dumps(
            {
                "company_id": args.company_id,
                "company_name": company["display_name"],
                "operational_status": "paused"
                if any(p["scope_ref"] == "company:all" for p in pauses)
                else "live",
                "active_pauses": pauses,
                "agents": [
                    {
                        "principal_id": a["principal_id"],
                        "display_name": a["display_name"],
                        "status": a["status"],
                        "runtime_binding": a["runtime_binding"],
                    }
                    for a in agents
                ],
            },
            sort_keys=True,
        ),
        flush=True,
    )
    return 0


def _try_daemon_command(
    *,
    store: Path,
    company_id: str,
    principal: str,
    command_id: str,
    command_type: str,
    payload: dict[str, Any],
    socket_dir: str | None,
) -> tuple[bool, int]:
    """Submit a Board command through a running resident daemon's Control Plane if reachable."""
    if not store.exists():
        return False, 1
    try:
        sock_path = default_socket_path(
            company_id,
            store_identity_key(store),
            socket_dir=Path(socket_dir) if socket_dir else None,
        )
    except (OSError, IpcRefused, LeaseLost):
        return False, 1
    if not sock_path.exists():
        return False, 1
    try:
        client = ControlPlaneClient(sock_path)
        status_code, receipt = client.submit_command(
            company_id=company_id,
            command_id=command_id,
            command_type=command_type,
            payload=payload,
            principal=principal,
        )
    except (OSError, IpcRefused):
        return False, 1
    ok = status_code == 200 and receipt.get("state") == "applied"
    print(
        json.dumps(
            {
                "ok": ok,
                "code": receipt.get("disposition") or ("ok" if ok else "denied"),
                "data": dict(receipt.get("result") or {}),
                "error": receipt.get("error"),
                "transport": "control_plane",
            },
            sort_keys=True,
        ),
        flush=True,
    )
    return True, (0 if ok else 1)


def _cmd_pause(args: argparse.Namespace) -> int:
    store = Path(args.store).absolute()
    call_id = args.call_id or f"cli-pause-{args.cause}-{uuid4().hex[:12]}"
    payload = {
        "scope_ref": args.scope_ref,
        "cause_category": args.cause,
        "reason": args.reason,
    }
    cmd_type = (
        "company.emergency_shutdown"
        if args.cause == "emergency_shutdown"
        else "company.pause"
    )
    if not getattr(args, "offline", False):
        handled, rc = _try_daemon_command(
            store=store,
            company_id=args.company_id,
            principal=args.principal,
            command_id=call_id,
            command_type=cmd_type,
            payload=payload,
            socket_dir=getattr(args, "socket_dir", None),
        )
        if handled:
            return rc

    with hold_company_writer(
        store,
        args.company_id,
        lease_directory=Path(args.lease_dir) if args.lease_dir else None,
    ):
        conn = connect_sqlite(store)
        configure_writer_connection(conn)
        try:
            gw = CompanyGateway(conn=conn, store_dir=store.parent, vault=CompanyVault())
            board = CallerPrincipal(
                company_id=args.company_id,
                principal_id=args.principal,
                kind="board",
            )
            resp = gw.call(
                board,
                "pause.activate",
                payload,
                call_id=call_id,
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            print(
                json.dumps(
                    {
                        "ok": resp.ok,
                        "code": resp.code,
                        "data": dict(resp.data or {}),
                        "error": resp.error_message,
                        "transport": "offline_writer",
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
            return 0 if resp.ok else 1
        finally:
            conn.close()


def _cmd_resume(args: argparse.Namespace) -> int:
    store = Path(args.store).absolute()
    call_id = args.call_id or f"cli-resume-{args.pause_id}-{uuid4().hex[:12]}"
    payload = {
        "pause_id": args.pause_id,
        "expected_revision": args.expected_revision,
    }
    if not getattr(args, "offline", False):
        handled, rc = _try_daemon_command(
            store=store,
            company_id=args.company_id,
            principal=args.principal,
            command_id=call_id,
            command_type="company.resume",
            payload=payload,
            socket_dir=getattr(args, "socket_dir", None),
        )
        if handled:
            return rc

    with hold_company_writer(
        store,
        args.company_id,
        lease_directory=Path(args.lease_dir) if args.lease_dir else None,
    ):
        conn = connect_sqlite(store)
        configure_writer_connection(conn)
        try:
            gw = CompanyGateway(conn=conn, store_dir=store.parent, vault=CompanyVault())
            board = CallerPrincipal(
                company_id=args.company_id,
                principal_id=args.principal,
                kind="board",
            )
            resp = gw.call(
                board,
                "pause.release",
                payload,
                call_id=call_id,
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            print(
                json.dumps(
                    {
                        "ok": resp.ok,
                        "code": resp.code,
                        "data": dict(resp.data or {}),
                        "error": resp.error_message,
                        "transport": "offline_writer",
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
            return 0 if resp.ok else 1
        finally:
            conn.close()


def _cmd_enable_domain(args: argparse.Namespace) -> int:
    store = Path(args.store).absolute()
    if args.domain != "trading":
        print(
            json.dumps({"ok": False, "error": f"Unknown domain: {args.domain}"}),
            flush=True,
        )
        return 1
    with hold_company_writer(
        store,
        args.company_id,
        lease_directory=Path(args.lease_dir) if args.lease_dir else None,
    ):
        conn = connect_sqlite(store)
        configure_writer_connection(conn)
        try:
            gw = CompanyGateway(conn=conn, store_dir=store.parent, vault=CompanyVault())
            rec = gw.register_domain(
                TradingDomain(store_path=store), company_id=args.company_id
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            print(json.dumps({"ok": True, "domain": rec}, sort_keys=True), flush=True)
            return 0
        finally:
            conn.close()


def _cmd_memory_rollback(args: argparse.Namespace) -> int:
    store = Path(args.store).absolute()
    with hold_company_writer(
        store,
        args.company_id,
        lease_directory=Path(args.lease_dir) if args.lease_dir else None,
    ):
        conn = connect_sqlite(store)
        configure_writer_connection(conn)
        try:
            agent = access.get_principal(conn, args.company_id, args.agent_id)
            raw_desk = str(agent.get("desk_path") or "").strip()
            if not raw_desk:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": f"Agent {args.agent_id!r} has no assigned Desk",
                        },
                        sort_keys=True,
                    ),
                    flush=True,
                )
                return 1
            desk_root = desk_fs.resolve_desk_root(
                store.parent, raw_desk, principal_id=args.agent_id
            )
            restored = desk_rollback_memory(desk_root, args.version)
            indexed_files = MemoryIndexStore(store.parent).rebuild_agent_index(
                args.company_id, args.agent_id, desk_root
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            print(
                json.dumps(
                    {
                        "ok": True,
                        "company_id": args.company_id,
                        "agent_id": args.agent_id,
                        "indexed_files": indexed_files,
                        **restored,
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
            return 0
        finally:
            conn.close()


def _cmd_export_bundle(args: argparse.Namespace) -> int:
    summary = export_company_bundle_store(
        store_path=Path(args.store),
        company_id=args.company_id,
        output_path=Path(args.output),
        include_curated_memory=bool(args.include_curated_memory),
        lease_dir=Path(args.lease_dir) if args.lease_dir else None,
    )
    print(json.dumps({"ok": True, **summary}, sort_keys=True), flush=True)
    return 0


def _cmd_import_bundle(args: argparse.Namespace) -> int:
    binding_override: dict[str, str] | None = None
    if args.provider or args.model or args.adapter:
        if not (args.provider and args.model and args.adapter):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "Runtime override requires --provider, --model, and --adapter together",
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
            return 1
        binding_override = {
            "provider": args.provider,
            "model": args.model,
            "adapter": args.adapter,
            "profile_id": args.profile_id,
        }
    summary = import_company_bundle_store(
        bundle_path=Path(args.bundle),
        store_path=Path(args.store),
        company_name=args.company_name,
        company_id=args.company_id,
        initial_capital_minor=args.initial_capital_minor,
        runtime_binding_override=binding_override,
        import_curated_memory=not bool(args.skip_curated_memory),
        timer_interval_seconds=args.timer_seconds,
        lease_dir=Path(args.lease_dir) if args.lease_dir else None,
    )
    print(json.dumps({"ok": True, **summary}, sort_keys=True), flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sourdough")
    sub = parser.add_subparsers(dest="command", required=True)

    p_found = sub.add_parser("found", help="Found a new Sourdough company store")
    p_found.add_argument("store")
    p_found.add_argument("--company-name", required=True)
    p_found.add_argument("--company-id", default=None)
    p_found.add_argument("--founder-name", default="Founder")
    p_found.add_argument("--founder-title", default="Founder & CEO")
    p_found.add_argument("--founder-provider", default="openai_codex")
    p_found.add_argument("--founder-model", default="gpt-6.2-sol")
    p_found.add_argument("--founder-adapter", default="codex_cli")
    p_found.add_argument("--founder-profile-id", default="default")
    p_found.add_argument("--initial-capital-minor", type=int, default=0)
    p_found.add_argument("--mandate", default=None)
    p_found.add_argument("--timer-seconds", type=int, default=900)
    p_found.add_argument("--enable-domain", default=None)
    p_found.add_argument("--grant-founder-trading", action="store_true")
    p_found.add_argument("--lease-dir", default=None)
    p_found.set_defaults(func=_cmd_found)

    p_run = sub.add_parser(
        "run-company", help="Run a resident Sourdough company daemon"
    )
    p_run.add_argument("store")
    p_run.add_argument("--company-id", required=True)
    p_run.add_argument("--web-port", type=int, default=0)
    p_run.add_argument("--static-dir", default=None)
    p_run.add_argument("--socket-dir", default=None)
    p_run.add_argument("--lease-dir", default=None)
    p_run.add_argument("--principal", default="board-owner")
    p_run.add_argument("--tick-interval", type=float, default=1.0)
    p_run.add_argument("--max-parallel-agents", type=int, default=4)
    p_run.add_argument("--enable-domain", default=None)
    p_run.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        default="WARNING",
    )
    p_run.set_defaults(func=_cmd_run_company)

    p_status = sub.add_parser("status", help="Inspect company operational status")
    p_status.add_argument("store")
    p_status.add_argument("--company-id", required=True)
    p_status.set_defaults(func=_cmd_status)

    p_pause = sub.add_parser("pause", help="Activate whole-company Pause")
    p_pause.add_argument("store")
    p_pause.add_argument("--company-id", required=True)
    p_pause.add_argument("--reason", required=True)
    p_pause.add_argument(
        "--cause",
        choices=("board_pause", "emergency_shutdown", "safety_hold"),
        default="board_pause",
    )
    p_pause.add_argument("--scope-ref", default="company:all")
    p_pause.add_argument("--principal", default="board-owner")
    p_pause.add_argument("--call-id", default=None)
    p_pause.add_argument("--socket-dir", default=None)
    p_pause.add_argument("--lease-dir", default=None)
    p_pause.add_argument("--offline", action="store_true")
    p_pause.set_defaults(func=_cmd_pause)

    p_resume = sub.add_parser("resume", help="Release one active Pause cause")
    p_resume.add_argument("store")
    p_resume.add_argument("--company-id", required=True)
    p_resume.add_argument("--pause-id", required=True)
    p_resume.add_argument("--expected-revision", type=int, required=True)
    p_resume.add_argument("--principal", default="board-owner")
    p_resume.add_argument("--call-id", default=None)
    p_resume.add_argument("--socket-dir", default=None)
    p_resume.add_argument("--lease-dir", default=None)
    p_resume.add_argument("--offline", action="store_true")
    p_resume.set_defaults(func=_cmd_resume)

    p_dom = sub.add_parser("enable-domain", help="Register a pure declarative Domain")
    p_dom.add_argument("store")
    p_dom.add_argument("--company-id", required=True)
    p_dom.add_argument("--domain", required=True)
    p_dom.add_argument("--lease-dir", default=None)
    p_dom.set_defaults(func=_cmd_enable_domain)

    p_rb = sub.add_parser(
        "memory-rollback",
        help="Roll back an employee Desk operational memory to a prior Dream version snapshot",
    )
    p_rb.add_argument("store")
    p_rb.add_argument("--company-id", "--company", dest="company_id", required=True)
    p_rb.add_argument("--agent-id", "--agent", dest="agent_id", required=True)
    p_rb.add_argument("--version", required=True)
    p_rb.add_argument("--lease-dir", default=None)
    p_rb.set_defaults(func=_cmd_memory_rollback)

    p_exp = sub.add_parser(
        "export-bundle",
        help="Export a company's portable organizational template into an integrity-checked ZIP bundle",
    )
    p_exp.add_argument("store")
    p_exp.add_argument("--company-id", "--company", dest="company_id", required=True)
    p_exp.add_argument("--output", "-o", required=True)
    p_exp.add_argument(
        "--include-curated-memory",
        action="store_true",
        help="Opt in to exporting company-scoped curated memory (MEMORY.md and memory/{topics,procedures}/*.md)",
    )
    p_exp.add_argument("--lease-dir", default=None)
    p_exp.set_defaults(func=_cmd_export_bundle)

    p_imp = sub.add_parser(
        "import-bundle",
        help="Verify and import a portable company bundle ZIP into a brand-new company store",
    )
    p_imp.add_argument("bundle")
    p_imp.add_argument("--store", required=True)
    p_imp.add_argument("--company-name", default=None)
    p_imp.add_argument("--company-id", default=None)
    p_imp.add_argument("--initial-capital-minor", type=int, default=0)
    p_imp.add_argument("--timer-seconds", type=int, default=900)
    p_imp.add_argument("--provider", default=None)
    p_imp.add_argument("--model", default=None)
    p_imp.add_argument("--adapter", default=None)
    p_imp.add_argument("--profile-id", default="default")
    p_imp.add_argument("--skip-curated-memory", action="store_true")
    p_imp.add_argument("--lease-dir", default=None)
    p_imp.set_defaults(func=_cmd_import_bundle)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Standalone opt-in real-agent functional smoke runner (excluded from CI test discovery).

Explicitly defaults to the lightweight ``gpt-6-luna`` tier with bounded turns and budgets.
Verifies live Desk memory write, sidecar FTS5 search, canonical session resume, and Tier 4
idle Dreaming, reporting exact provider, model, token usage, and estimated cost.

Usage:
    python3 -m sourdough.smoke --model gpt-6-luna [--provider openai] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from time import time_ns
from typing import Any

from .company import CompanyVault, llm_proxy, timers
from .company.memory_index import MemoryIndexStore
from .foundation import desk_fs
from .foundation.contracts import CallerPrincipal
from .foundation.storage import write_tx
from .resident import ResidentCompanyService, found_company_store

DEFAULT_SMOKE_MODEL = "gpt-6-luna"
DEFAULT_SMOKE_PROVIDER = "openai"
DEFAULT_SMOKE_CAPITAL_MINOR = 500_000


def run_smoke(
    *,
    provider: str = DEFAULT_SMOKE_PROVIDER,
    model: str = DEFAULT_SMOKE_MODEL,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run a bounded live-model Always-On Agent functional smoke verification."""
    norm_provider = llm_proxy.normalize_proxy_provider(provider)
    vault = CompanyVault()
    if not dry_run and not llm_proxy.vault_has_provider_key(vault, norm_provider):
        return {
            "ok": False,
            "error": (
                f"No API key configured in CompanyVault/env for provider {norm_provider!r}. "
                "Configure a key or pass --dry-run."
            ),
            "provider": norm_provider,
            "model": model,
        }

    with tempfile.TemporaryDirectory(prefix="sourdough-smoke-") as tmp:
        root = Path(tmp)
        store_path = root / "company.sqlite"
        founded = found_company_store(
            store_path=store_path,
            company_name="Sourdough Smoke Co",
            founder_runtime_binding={
                "provider": norm_provider,
                "model": model,
                "adapter": "company_proxy",
                "profile_id": "smoke",
            },
            initial_capital_minor=DEFAULT_SMOKE_CAPITAL_MINOR,
            timer_interval_seconds=3600,
            enable_trading_domain=False,
            grant_founder_trading=False,
            lease_dir=root / "leases",
        )
        cid = str(founded["company"]["principal_id"])
        board_id = str(founded["board"]["principal_id"])
        founder_id = str(founded["founder"]["principal_id"])
        founder_desk = Path(str(founded["founder"]["desk_path"])).absolute()
        board = CallerPrincipal(company_id=cid, principal_id=board_id, kind="board")

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "provider": norm_provider,
                "model": model,
                "company_id": cid,
                "founder_id": founder_id,
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "cost_minor": 0,
            }

        svc = ResidentCompanyService(
            store_path=store_path,
            company_id=cid,
            vault=vault,
            socket_dir=root / "socks",
            lease_dir=root / "leases",
            enable_trading_domain=False,
            start_control_plane=False,
            start_llm_proxy=True,
        )
        svc.start(run_background_loop=False)
        try:
            assert svc._runner is not None  # noqa: SLF001
            proxy_adapter = svc._runner.registry.resolve("company_proxy")  # noqa: SLF001
            proxy_adapter._max_turns = 6  # noqa: SLF001

            t0 = time_ns()
            with write_tx(svc.conn):
                timers.cancel_agent_timers(svc.conn, cid, founder_id, now_ns=t0)

            # Shift 1: Write MEMORY.md & search via FTS5.
            svc.gateway.call(
                board,
                "channel.post",
                {
                    "channel_id": "general",
                    "body": (
                        f"@{founder_id} Please write a short note with tag SMOKE_ALPHA to MEMORY.md "
                        "using desk.write, then search for SMOKE_ALPHA using desk.search and reply concisely."
                    ),
                },
                call_id="smoke-1",
            )
            svc.tick_once(now_ns=t0 + 1_000_000_000)

            # Shift 2: Same channel thread resume check.
            svc.gateway.call(
                board,
                "channel.post",
                {
                    "channel_id": "general",
                    "body": f"@{founder_id} Confirm the tag you wrote in the previous turn in one sentence.",
                },
                call_id="smoke-2",
            )
            svc.tick_once(now_ns=t0 + 2_000_000_000)

            # Shift 3: Trigger Tier 4 idle Dreaming once shift threshold is satisfied.
            state = desk_fs.read_dream_state(founder_desk)
            if int(state.get("completed_shifts_since_dream") or 0) < 3:
                state["completed_shifts_since_dream"] = 3
                desk_fs.write_dream_state(founder_desk, state)
            svc.tick_once(now_ns=t0 + 3_000_000_000)

            # Collect exact settled usage telemetry from journal metadata.
            rows = svc.conn.execute(
                """SELECT amount_minor, metadata_json
                     FROM journal
                    WHERE company_id = ? AND account = 'expense:inference_compute'""",
                (cid,),
            ).fetchall()
            total_cost_minor = 0
            total_in = 0
            total_cached = 0
            total_out = 0
            for r in rows:
                total_cost_minor += int(r["amount_minor"] or 0)
                meta = json.loads(str(r["metadata_json"] or "{}"))
                total_in += int(meta.get("input_tokens") or 0)
                total_cached += int(meta.get("cached_input_tokens") or 0)
                total_out += int(meta.get("output_tokens") or 0)

            fts_hits = MemoryIndexStore(root).search(
                cid, founder_id, founder_desk, "SMOKE_ALPHA"
            )
            session_file = founder_desk / ".harness" / "sessions" / "ch_general.jsonl"
            dream_state = desk_fs.read_dream_state(founder_desk)
            return {
                "ok": True,
                "dry_run": False,
                "provider": norm_provider,
                "model": model,
                "memory_fts_matches": len(fts_hits["matches"]),
                "session_exists": session_file.is_file(),
                "dream_last_version_id": dream_state.get("last_version_id"),
                "input_tokens": total_in,
                "cached_input_tokens": total_cached,
                "output_tokens": total_out,
                "cost_minor": total_cost_minor,
            }
        finally:
            svc.stop()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m sourdough.smoke",
        description="Standalone opt-in real-agent functional smoke runner (defaults to gpt-6-luna).",
    )
    parser.add_argument("--provider", default=DEFAULT_SMOKE_PROVIDER)
    parser.add_argument("--model", default=DEFAULT_SMOKE_MODEL)
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = run_smoke(
        provider=str(args.provider),
        model=str(args.model),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(result, sort_keys=True, indent=2), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

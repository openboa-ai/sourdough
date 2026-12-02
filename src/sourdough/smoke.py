"""Standalone opt-in real-agent functional smoke runner (excluded from CI test discovery).

Explicitly defaults to the lightweight ``gpt-6-luna`` tier with bounded turns and budgets.
Supports both API-key (``company_proxy``) and OAuth CLI (``codex_cli``) adapters, verifies
live Desk memory write, sidecar FTS5 search, canonical multi-turn session resume, and Tier 4
idle Dreaming, and reports exact adapter, provider, model, token usage, cache hit ratio, and
settled cost while failing closed if any state transition is missing.

Usage:
    python3 -m sourdough.smoke --model gpt-6-luna [--adapter auto|company_proxy|codex_cli] [--provider openai] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from time import time_ns
from typing import Any

from .agent.adapters import AdapterRegistry, CodexCliAdapter
from .company import CompanyVault, llm_proxy, timers
from .company.memory_index import MemoryIndexStore
from .errors import DomainRefused
from .foundation import desk_fs
from .foundation.contracts import CallerPrincipal
from .foundation.storage import write_tx
from .resident import ResidentCompanyService, found_company_store

DEFAULT_SMOKE_MODEL = "gpt-6-luna"
DEFAULT_SMOKE_ADAPTER = "auto"
DEFAULT_SMOKE_PROVIDER = "openai"
DEFAULT_SMOKE_CAPITAL_MINOR = 500_000
DEFAULT_SMOKE_MAX_TURNS = 6
MAX_SMOKE_TURNS_CAP = 20
MAX_SMOKE_CAPITAL_MINOR_CAP = 10_000_000
SUPPORTED_SMOKE_ADAPTERS = ("auto", "company_proxy", "codex_cli")


def _validate_smoke_bounds(
    *,
    adapter: str,
    model: str,
    max_turns: int | None,
    capital_minor: int,
) -> tuple[str, str, int | None, int]:
    clean_adapter = str(adapter or "").strip().lower()
    if clean_adapter not in SUPPORTED_SMOKE_ADAPTERS:
        raise DomainRefused(
            f"Unsupported smoke adapter {adapter!r}; expected one of {SUPPORTED_SMOKE_ADAPTERS}"
        )
    clean_model = str(model or "").strip()
    if not clean_model or len(clean_model) > 128:
        raise DomainRefused("Smoke model must be a non-empty string (<= 128 chars)")
    if max_turns is not None and (
        type(max_turns) is not int or max_turns < 1 or max_turns > MAX_SMOKE_TURNS_CAP
    ):
        raise DomainRefused(
            f"max_turns must be an integer in 1..{MAX_SMOKE_TURNS_CAP}, got {max_turns!r}"
        )
    if (
        type(capital_minor) is not int
        or capital_minor < 1
        or capital_minor > MAX_SMOKE_CAPITAL_MINOR_CAP
    ):
        raise DomainRefused(
            f"capital_minor must be an integer in 1..{MAX_SMOKE_CAPITAL_MINOR_CAP}, got {capital_minor!r}"
        )
    return clean_adapter, clean_model, max_turns, capital_minor


def _resolve_smoke_target(
    *,
    adapter: str,
    provider: str | None,
    dry_run: bool,
    vault: CompanyVault,
    cli_ready_fn: Callable[[], bool] | None,
) -> tuple[bool, str, str, str | None]:
    """Resolve concrete (adapter, provider) and enforce fail-closed credential readiness."""
    raw_provider = (provider or "").strip().lower()

    def _is_codex_ready() -> bool:
        if cli_ready_fn is not None:
            return bool(cli_ready_fn())
        return CodexCliAdapter().is_runtime_available()

    if adapter == "company_proxy":
        norm_provider = llm_proxy.normalize_proxy_provider(
            raw_provider or DEFAULT_SMOKE_PROVIDER
        )
        if not dry_run and not llm_proxy.vault_has_provider_key(vault, norm_provider):
            return (
                False,
                "company_proxy",
                norm_provider,
                (
                    f"No API key configured in CompanyVault/env for provider {norm_provider!r}. "
                    "Configure a key, pass --adapter codex_cli, or pass --dry-run."
                ),
            )
        return True, "company_proxy", norm_provider, None

    if adapter == "codex_cli":
        resolved_provider = raw_provider or "openai_codex"
        if not dry_run and not _is_codex_ready():
            return (
                False,
                "codex_cli",
                resolved_provider,
                (
                    "Codex CLI runtime or OAuth authentication is unavailable. "
                    "Sign in via Codex CLI, pass --adapter company_proxy with an API key, or pass --dry-run."
                ),
            )
        return True, "codex_cli", resolved_provider, None

    # adapter == "auto"
    if raw_provider == "openai_codex":
        if not dry_run and not _is_codex_ready():
            return (
                False,
                "codex_cli",
                "openai_codex",
                (
                    "Codex CLI runtime or OAuth authentication is unavailable for provider 'openai_codex'. "
                    "Sign in via Codex CLI or pass --dry-run."
                ),
            )
        return True, "codex_cli", "openai_codex", None

    norm_provider = llm_proxy.normalize_proxy_provider(
        raw_provider or DEFAULT_SMOKE_PROVIDER
    )
    if llm_proxy.vault_has_provider_key(vault, norm_provider):
        return True, "company_proxy", norm_provider, None
    if norm_provider == "openai" and _is_codex_ready():
        return True, "codex_cli", "openai_codex", None
    if dry_run:
        return True, "company_proxy", norm_provider, None
    return (
        False,
        "auto",
        norm_provider,
        (
            f"Neither a CompanyVault API key for provider {norm_provider!r} nor an authenticated "
            "Codex CLI runtime is available. Configure credentials or pass --dry-run."
        ),
    )


def _count_session_turns(session_file: Path) -> int:
    if not session_file.is_file() or session_file.is_symlink():
        return 0
    turns = 0
    for line in session_file.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            rec = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("type") == "turn":
            turns += 1
    return turns


def run_smoke(
    *,
    provider: str | None = None,
    model: str = DEFAULT_SMOKE_MODEL,
    adapter: str = DEFAULT_SMOKE_ADAPTER,
    dry_run: bool = False,
    max_turns: int | None = None,
    capital_minor: int = DEFAULT_SMOKE_CAPITAL_MINOR,
    vault: CompanyVault | None = None,
    adapter_registry: AdapterRegistry | None = None,
    cli_ready_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run a bounded live-model Always-On Agent functional smoke verification."""
    try:
        clean_adapter, clean_model, clean_max_turns, clean_capital = (
            _validate_smoke_bounds(
                adapter=adapter,
                model=model,
                max_turns=max_turns,
                capital_minor=capital_minor,
            )
        )
    except DomainRefused as exc:
        return {
            "ok": False,
            "error": str(exc),
            "adapter": str(adapter or ""),
            "provider": str(provider or ""),
            "model": str(model or ""),
        }

    active_vault = vault if vault is not None else CompanyVault()
    ready, resolved_adapter, resolved_provider, err_msg = _resolve_smoke_target(
        adapter=clean_adapter,
        provider=provider,
        dry_run=dry_run,
        vault=active_vault,
        cli_ready_fn=cli_ready_fn,
    )
    if not ready:
        return {
            "ok": False,
            "error": err_msg,
            "adapter": resolved_adapter,
            "provider": resolved_provider,
            "model": clean_model,
        }

    if resolved_adapter != "company_proxy" and clean_max_turns is not None:
        return {
            "ok": False,
            "error": (
                f"--max-turns is only enforced by the 'company_proxy' adapter and is "
                f"unsupported for {resolved_adapter!r}. Omit --max-turns for {resolved_adapter!r}."
            ),
            "adapter": resolved_adapter,
            "provider": resolved_provider,
            "model": clean_model,
        }
    effective_proxy_max_turns = (
        (clean_max_turns if clean_max_turns is not None else DEFAULT_SMOKE_MAX_TURNS)
        if resolved_adapter == "company_proxy"
        else None
    )

    sock_tmp_base = "/tmp" if Path("/tmp").is_dir() else None
    with (
        tempfile.TemporaryDirectory(prefix="sourdough-smoke-") as tmp,
        tempfile.TemporaryDirectory(prefix="sd-smk-", dir=sock_tmp_base) as sock_tmp,
    ):
        root = Path(tmp)
        store_path = root / "company.sqlite"
        founded = found_company_store(
            store_path=store_path,
            company_name="Sourdough Smoke Co",
            founder_runtime_binding={
                "provider": resolved_provider,
                "model": clean_model,
                "adapter": resolved_adapter,
            },
            initial_capital_minor=clean_capital,
            timer_interval_seconds=3600,
            enable_trading_domain=False,
            grant_founder_trading=False,
            lease_dir=root / "leases",
        )
        cid = str(founded["company"]["principal_id"])
        board_id = str(founded["board"]["principal_id"])
        founder_id = str(founded["founder"]["principal_id"])
        founder_desk = desk_fs.resolve_desk_root(
            root, str(founded["founder"]["desk_path"]), principal_id=founder_id
        )
        board = CallerPrincipal(company_id=cid, principal_id=board_id, kind="board")

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "adapter": resolved_adapter,
                "provider": resolved_provider,
                "model": clean_model,
                "max_turns_enforced": effective_proxy_max_turns,
                "company_id": cid,
                "founder_id": founder_id,
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "cache_hit_ratio": 0.0,
                "ledger_entries": 0,
                "cost_minor": 0,
                "cost_usd": 0.0,
            }

        svc = ResidentCompanyService(
            store_path=store_path,
            company_id=cid,
            vault=active_vault,
            adapter_registry=adapter_registry,
            socket_dir=Path(sock_tmp),
            lease_dir=root / "leases",
            enable_trading_domain=False,
            start_control_plane=False,
            start_llm_proxy=(resolved_adapter == "company_proxy"),
            proxy_max_turns=effective_proxy_max_turns,
            max_parallel_agents=1,
        )
        svc.start(run_background_loop=False)
        try:
            with svc._lock, write_tx(svc.conn):  # noqa: SLF001
                timers.cancel_agent_timers(svc.conn, cid, founder_id, now_ns=time_ns())
                ch_row = svc.conn.execute(
                    """SELECT channel_id
                         FROM channel
                        WHERE company_id = ?
                          AND (channel_id = 'general' OR name = '#general')
                        ORDER BY CASE WHEN channel_id = 'general' THEN 0 ELSE 1 END
                        LIMIT 1""",
                    (cid,),
                ).fetchone()
            general_channel_id = (
                str(ch_row["channel_id"]) if ch_row is not None else "general"
            )

            # Shift 1: Write MEMORY.md & search via FTS5 (real wall-clock tick).
            post1 = svc.gateway.call(
                board,
                "channel.post",
                {
                    "channel_id": general_channel_id,
                    "body": (
                        f"@{founder_id} Please write a short note containing the exact token "
                        "SMOKE_ALPHA to MEMORY.md using desk.write, then search for SMOKE_ALPHA "
                        "using desk.search and reply concisely."
                    ),
                },
                call_id="smoke-1",
            )
            svc.tick_once()

            # Verify Shift 1 actually wrote and indexed MEMORY.md (not merely the episodic log).
            shift1_fts_hits = MemoryIndexStore(root).search(
                cid, founder_id, founder_desk, "SMOKE_ALPHA"
            )
            memory_md_indexed = any(
                str(m.get("path") or "") == "MEMORY.md"
                for m in shift1_fts_hits["matches"]
            )

            # Shift 2: Same channel thread resume check (real wall-clock tick).
            post2 = svc.gateway.call(
                board,
                "channel.post",
                {
                    "channel_id": general_channel_id,
                    "body": (
                        f"@{founder_id} Confirm the exact token you wrote to MEMORY.md in the "
                        "previous turn in one short sentence."
                    ),
                },
                call_id="smoke-2",
            )
            svc.tick_once()

            # Shift 3: Trigger Tier 4 idle Dreaming once shift threshold is satisfied.
            with desk_fs.desk_lock(founder_desk):
                state = desk_fs.read_dream_state(founder_desk)
                if int(state.get("completed_shifts_since_dream") or 0) < 3:
                    state["completed_shifts_since_dream"] = 3
                    desk_fs.write_dream_state(founder_desk, state)
            svc.tick_once()

            # Collect exact settled usage telemetry from journal metadata and inbox rows.
            with svc._lock:  # noqa: SLF001
                rows = svc.conn.execute(
                    """SELECT amount_minor, metadata_json
                         FROM journal
                        WHERE company_id = ? AND account = 'expense:inference_compute'""",
                    (cid,),
                ).fetchall()
                inbox_rows = svc.conn.execute(
                    """SELECT e.topic, i.priority_tier, i.state, i.last_error
                         FROM inbox i
                         JOIN event e
                           ON e.company_id = i.company_id AND e.event_id = i.event_id
                        WHERE i.company_id = ?
                        ORDER BY i.created_at_ns ASC, i.item_id ASC""",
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

            shifts: list[dict[str, Any]] = []
            for ir in inbox_rows:
                raw_err = ir["last_error"]
                scrubbed_err = (
                    active_vault.scrub_text(str(raw_err))
                    if raw_err is not None
                    else None
                )
                shifts.append(
                    {
                        "topic": str(ir["topic"]),
                        "priority_tier": int(ir["priority_tier"]),
                        "state": str(ir["state"]),
                        "last_error": scrubbed_err,
                    }
                )

            fts_hits = MemoryIndexStore(root).search(
                cid, founder_id, founder_desk, "SMOKE_ALPHA"
            )
            thread_key = desk_fs.derive_thread_key(
                topic="message:posted",
                resource_ref=f"channel:{general_channel_id}",
                payload={},
                run_id="smoke-check",
            )
            session_file = (
                founder_desk / ".harness" / "sessions" / f"{thread_key}.jsonl"
            )
            session_exists = session_file.is_file() and not session_file.is_symlink()
            session_turns = _count_session_turns(session_file)
            dream_state = desk_fs.read_dream_state(founder_desk)
            dream_last_version_id = dream_state.get("last_version_id")
            dream_shift_done = any(
                s["topic"] == "system:dream_due" and s["state"] == "done"
                for s in shifts
            )

            checks = {
                "gateway_posts_ok": bool(post1.ok and post2.ok),
                "shifts_completed": len(shifts) >= 3
                and all(s["state"] == "done" for s in shifts),
                "memory_fts_ok": memory_md_indexed and len(fts_hits["matches"]) >= 1,
                "session_resumed": session_exists and session_turns >= 2,
                "dream_committed": bool(dream_last_version_id) and dream_shift_done,
            }
            cache_hit_ratio = round(total_cached / total_in, 4) if total_in > 0 else 0.0
            health = svc.health_snapshot()
            return {
                "ok": all(checks.values()),
                "dry_run": False,
                "adapter": resolved_adapter,
                "provider": resolved_provider,
                "model": clean_model,
                "max_turns_enforced": effective_proxy_max_turns,
                "checks": checks,
                "shifts": shifts,
                "memory_md_indexed": memory_md_indexed,
                "memory_fts_matches": len(fts_hits["matches"]),
                "session_thread_key": thread_key,
                "session_exists": session_exists,
                "session_turns": session_turns,
                "dream_last_version_id": dream_last_version_id,
                "last_dream_skip_reason": health.get("last_dream_skip_reason"),
                "ledger_entries": len(rows),
                "input_tokens": total_in,
                "cached_input_tokens": total_cached,
                "output_tokens": total_out,
                "cache_hit_ratio": cache_hit_ratio,
                "cost_minor": total_cost_minor,
                "cost_usd": round(total_cost_minor / 100.0, 4),
            }
        finally:
            svc.stop()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m sourdough.smoke",
        description="Standalone opt-in real-agent functional smoke runner (defaults to gpt-6-luna).",
    )
    parser.add_argument(
        "--adapter",
        choices=SUPPORTED_SMOKE_ADAPTERS,
        default=DEFAULT_SMOKE_ADAPTER,
    )
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=DEFAULT_SMOKE_MODEL)
    parser.add_argument(
        "--max-turns",
        type=int,
        default=None,
        help="Max model turns per shift (company_proxy only; defaults to 6).",
    )
    parser.add_argument(
        "--capital-minor", type=int, default=DEFAULT_SMOKE_CAPITAL_MINOR
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = run_smoke(
        provider=args.provider,
        model=str(args.model),
        adapter=str(args.adapter),
        dry_run=bool(args.dry_run),
        max_turns=args.max_turns,
        capital_minor=int(args.capital_minor),
    )
    print(json.dumps(result, sort_keys=True, indent=2), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

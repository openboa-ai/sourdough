# Opt-in `gpt-6-luna` Live Smoke & Telemetry Verification (`flow-luna-live-smoke-telemetry`)

## 1. Intent

Harden Sourdough's standalone opt-in real-agent smoke runner (`src/sourdough/smoke.py`) so it accurately exercises and verifies real-model Always-On Agent end-to-end behavior across both API-key (`company_proxy`) and OAuth CLI (`codex_cli`) runtimes while strictly adhering to lightweight `gpt-6-luna` defaults and keeping all CI/unit/connected-flow tests deterministic and offline (`$0`).

## 2. Invariants & Boundaries

- **Lightweight default & bounded budgets:**
  - `DEFAULT_SMOKE_MODEL = "gpt-6-luna"` is always pinned explicitly in the agent `RuntimeBinding` (never relying on ambient host defaults).
  - `--max-turns` (optional integer `1..20`, defaulting to `6` when using `company_proxy`) is enforced strictly on `company_proxy`; specifying `--max-turns` when `codex_cli` is selected (explicitly or via `auto` fallback) fails closed cleanly instead of presenting an unenforced limit.
  - Initial capital (`--capital-minor`, default `500_000`, cap `10_000_000`) is strictly validated.
- **Adapter support & fail-closed credential pre-checks:**
  - `--adapter` accepts `auto` (default), `company_proxy`, or `codex_cli`.
  - Explicit `company_proxy` fails closed (`ok: false`) when no CompanyVault API key exists for the normalized provider.
  - Explicit `codex_cli` fails closed (`ok: false`) when the local CLI runtime / OAuth auth is unavailable, without requiring a Vault API key and without starting an unnecessary local LLM proxy server (`start_llm_proxy=False`).
  - `auto` prefers an available Vault API key for the requested provider, falling back to `codex_cli` (`openai_codex`) for `openai` when OAuth CLI is ready, and otherwise fails closed unless `--dry-run` is set.
- **Real wall-clock tick execution & socket hygiene:**
  - Smoke ticks invoke `ResidentCompanyService.tick_once()` with real wall-clock timestamps (`now_ns=None`) so multi-second live LLM shifts never outrun subsequent inbox `next_attempt_at_ns` timestamps and lease renewal remains active throughout live calls.
  - Smoke allocates its ephemeral Unix socket directory under a short `/tmp`-rooted directory so deeply nested `TMPDIR` roots never exceed the 103-byte `AF_UNIX` path limit.
  - `CodexCliAdapter._parse_ndjson` surfaces structured `turn.failed` / `error` NDJSON error messages when stderr is empty so CLI model/catalog failures remain actionable.
- **SSOT session lookup, exact Ledger telemetry & fail-closed assertions:**
  - Resolves `#general` dynamically from SQLite and derives the canonical JSONL session filename via `desk_fs.derive_thread_key(...)`.
  - Aggregates settled `expense:inference_compute` rows from `journal` into `ledger_entries`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `cache_hit_ratio`, `cost_minor`, and `cost_usd`.
  - Computes explicit `checks` (`gateway_posts_ok`, `shifts_completed`, `memory_fts_ok` requiring `MEMORY.md` itself to be indexed after Shift 1 rather than only matching the episodic log, `session_resumed`, `dream_committed`) and sets `ok = all(checks.values())`, returning non-zero exit status whenever any real state transition fails.
  - Scrubs any shift error strings through `CompanyVault` before emitting JSON output.
- **Offline CI discipline:**
  - `smoke.py` remains excluded from automatic CI live calls; unit (`tests/unit/test_smoke_telemetry.py`) and connected flow (`tests/flows/flow-luna-live-smoke-telemetry/test_flow.py`) suites run 100% offline with injected deterministic adapters (`$0`).

## 3. Acceptance Criteria & Verification

- Unit suite (`tests/unit/test_smoke_telemetry.py`):
  - `--dry-run` works offline for `auto`, `company_proxy`, and `codex_cli` with zero tokens/cost and pins `gpt-6-luna`.
  - Missing Vault key (`company_proxy`), missing CLI runtime (`codex_cli`), and missing both (`auto`) fail closed (`ok: False`, CLI exit code `1`).
  - Invalid `--adapter`, `--model`, `--max-turns`, and `--capital-minor` are rejected cleanly.
  - Full deterministic offline `run_smoke` across both `company_proxy` and `codex_cli` proves real `journal` token/cost/cache-hit aggregation, canonical `derive_thread_key` multi-turn session resume (`session_turns >= 2`), sidecar FTS5 hit (`memory_fts_matches >= 1`), and Tier 4 Dream commit (`dream_last_version_id`).
  - Partial failure (e.g., agent omits `MEMORY.md` write so `memory_fts_matches == 0`) fails closed (`ok: False`, `checks.memory_fts_ok == False`, exit code `1`).
- Connected flow (`tests/flows/flow-luna-live-smoke-telemetry/test_flow.py`):
  - Exercises the full `run_smoke` + `main()` JSON telemetry pipeline offline end-to-end across Shift 1 (Desk write + FTS5), Shift 2 (same-thread JSONL resume with cached tokens), and Shift 3 (Tier 4 Dream via `stage.write` + atomic version commit), verifying every telemetry field and fail-closed check.

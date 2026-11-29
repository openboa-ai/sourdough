# Spec: Flow UI Data Integrity & Local Bridge Persistence

## Intent

Ensure every Board Client projection, trading valuation series, accounting summary, and loopback web bridge endpoint exposes exact, internally consistent, currency-safe data without silently coercing unavailable accounting or operational states into misleading values.

## Authority and Data Boundaries

- **Core SQLite (`company.sqlite`)**: Remains the sole authoritative ledger for company identity (`company.display_name`), general ledger journals (`journal_entry`, `journal_line`), accounting closes (`accounting_close`), agent roster/runs/handoffs/channels, and trading book state.
- **Read-Only Projections (`sourdough.ipc.projections`, `sourdough.trading.projections`)**: Remain strictly read-only snapshots over `open_reader` / `scoped_reader`. They MUST NOT mutate authoritative state, disclose private Desk drafts, or leak unredacted `one_agent` method identifiers.
- **Loopback Web Bridge (`ClientWebBridge`)**: Remains bound strictly to `127.0.0.1`. Host-persisted Board UI preferences (`/api/local/preferences`) are non-authoritative client presentation state stored outside `company.sqlite` in `0o700` user-owned directories and `0o600` atomically replaced files via `dir_fd` + `O_NOFOLLOW`, scoped by `(company_id, principal_id)` and guarded by the same Host/Origin/Sec-Fetch-Site and cookie/Bearer authentication checks as `/api/local/pending`.

## Requirements

### R1: Company Display Name in Core Schema and `/v1/meta`
- Add `display_name TEXT NOT NULL DEFAULT ''` to `company` in canonical v1 core schema (`02_company_core.sql`).
- Extend `FoundingTerms` with optional `company_name: str = ""` (validated non-control string, max 120 chars, included in idempotent replay checks) and expose `--company-name` on `sourdough found`.
- Provide `set_company_display_name(writer, company_name=...)` under `WriterLease` with an append-only `company.renamed` audit event.
- Expose `"company_name"` (`str | None`) in `GET /v1/meta` from `company.display_name` (never substituting `setup_identity` or raw `company_id`).

### R2: Strict Fail-Closed Two-Layer P&L and Additive Reconciliation Bridge
- Unify the operating expense account predicate so `has_opex_data` and `llm_opex_minor` filter identically (excluding trading, fee, and funding accounts) and sum signed balances strictly within the selected book's currency and minor-unit scale.
- When `has_opex_data` is false, `agent_llm_opex.value_minor` MUST be `None` (never `0`) with `status: "unavailable"`.
- When any active (non-superseded) accounting close has open issues, `company_net_pnl` MUST fail closed (`value_minor: None`, `status: "unavailable"`, `blocked_by_close_issues: True`, `open_close_issues_count: <n>`) while keeping `trading_pnl` and posted `agent_llm_opex` visible in their own layers.
- Structure `pnl_reconciliation_bridge` into two non-double-counting additive sections (`group: "trading" | "company"`, `kind: "line" | "subtotal" | "detail" | "total"`): Gross Trading P&L + Venue Fees & Slippage = Trading Book P&L (with Realized/Unrealized tagged as `detail` breakdown), followed by Trading Book P&L + Agent LLM & Compute Opex = Company Net P&L.

### R3: Currency-Safe General Ledger Balances, Accounting Close Metadata, and Funding Scales
- Add `sum_gl_accounts_by_currency(db)` grouping `journal_line` by `(account, currency, COALESCE(units_per_whole, 100))` so multi-currency and custom-scale journals are never summed together. Expose `currency` and `units_per_whole` on `finance.account_balances` and `units_per_whole` on `finance.journals`.
- Derive `accounting_closes[*].status` (`"closed"` when `issues` is empty, `"open_issues"` otherwise), `period` (`"<from_date> to <through_date>"`), `from_date`, `through_date`, `cash_account`, `currency`, `units_per_whole`, and `scope_label` from the stored `CloseRequest`/`CloseReceipt` JSON.
- Preserve structured `issue.reference` lists while also exposing `reference_label`, `reason_label`, and `owner_name` (resolved from the agent directory). Collect `open_close_issues` across all non-superseded closes.
- Join `trading_funding_settlement` with `journal_entry` (and binding fallback) to emit authoritative `currency`, `units_per_whole`, `destination_id`, `account_id`, and `journal_id` on every `funding_settlements` row.

### R4: Deterministic Portfolio Valuation Ordering
- Order `trading_book_valuation` rows with opening cuts (`book_open`, `book_init`) first, then `recorded_at_ns ASC, rowid ASC` so opening cuts never sort after backdated valuations and equal timestamps preserve deterministic insertion order.
- Accept optional `now_ns: int | None = None` on `register_company_paper_tier_in_tx`, `register_company_paper_tier`, and `open_company_paper_book`.

### R5: Stable Agents Graph ETag and Unified Live Agent Status
- Derive `updated_at_ns` on `work_handoff` edges from authoritative `audit_event.recorded_at_ns` (falling back to `work_runs.updated_at_ns`) and on `project_message` channel edges from the latest message's `work_runs.updated_at_ns` — never volatile `as_of_ns`. Unchanged reads MUST produce identical ETags and `304 Not Modified`.
- Select each agent's representative run by strict priority (`running` > `waiting` > latest terminal, newest `updated_at_ns DESC, rowid DESC` within each priority).
- Compute `live_status`, `avatar_state`, and `waiting_on` (identifying open peer request or Board decision blocker) through one shared helper used identically across `agents-graph`, `agent-detail`, and `messages` (`ceo_thread.ceo_live_status`, `ceo_thread.ceo_avatar_state`).

### R6: Honest Safe Custody Hold and Formatted Order Trace
- In `system-safety`, report `checkpoint_count`, `latest_checkpoint_ns`, and `has_active_quarantine`, and mark the `data_cut` custody step `"pending"` when zero checkpoints and zero restore receipts exist.
- In `order-trace`, format limit prices and fees cleanly in the book's currency and fix singular/plural fill counts (`"1 fill"` vs `"2 fills"`).

### R7: Dotted SPA Routes, Host-Persisted Preferences, and Documentation Hygiene
- In `ClientWebBridge._serve_static`, treat missing paths with known static asset extensions or under `assets/` as `404 Asset not found`, while falling back to `index.html` for client SPA routes containing dots (e.g., `/orders/ord.v1`, `/agents/agent.alpha`).
- Add `GET /api/local/preferences` and `PUT /api/local/preferences` in `ClientWebBridge` using `dir_fd`-pinned atomic `0o600` JSON persistence scoped by `(company_id, principal_id)` with strict allowlisted key/type validation.
- Remove the retired `sourdough migrate-store` example from `README.md`.

## Lifecycle Failures and Compatibility

- Existing callers of `FoundingTerms`, `sum_gl_accounts`, `open_company_paper_book`, and projection consumers remain backwards-compatible because all new parameters have safe defaults and existing JSON keys are preserved alongside newly added structured fields.
- Any invalid preference key/type, oversized body, symlinked preferences directory, or missing same-origin header on cookie-authenticated `PUT /api/local/preferences` fails closed (`400`, `403`, `413`, or `500`).
- `verify_v1_schema` and `compute_logical_watermark` automatically incorporate `company.display_name` for canonical v1 stores.

## Acceptance Evidence

- Unit tests covering R1–R7 in `tests/unit/test_ui_data_integrity.py` and existing `tests/unit/test_web_bridge.py`.
- Connected end-to-end flow test `tests/flows/flow-ui-data-integrity/test_flow.py` verifying founding with `company_name`, fail-closed Two-Layer P&L under open close issues, multi-currency GL + funding settlement scales, stable `304` ETag on `agents-graph`, unified live status across `agents-graph`/`agent-detail`/`messages`, honest `system-safety` custody steps, dotted SPA route fallback, and `/api/local/preferences` persistence across bridge restarts.
- Full `ruff format --check`, `ruff check`, and `tests/unit` pass.

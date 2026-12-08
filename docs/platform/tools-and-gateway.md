# Tools & Action Gateway

**Purpose:** Give employees a single, policy-enforced, zero-MCP interface to every Core Company OS capability and external connector—keeping agent prompts compact and every mutation auditable and loop-safe.

---

## 1. Zero-MCP Plane 2 Design (`sdk/`)

Rather than injecting large JSON tool catalogs into every LLM turn via Plane 2 MCP servers, Sourdough exposes all company and connector capabilities through one stateless HTTP action surface on `:8000` consumed by two stdlib-only Plane 2 tools (`src/sourdough/sdk/`):

- **`sd` CLI (`sdk/cli.py`):** Agent-native command-line interface emitting pure JSON on `stdout`, structured error objects with recovery hints on `stderr`, and `--dry-run` validation:
  - `sd actions` — Lists authorized actions for the current shift.
  - `sd describe <action>` — Returns the exact input schema, description, and mutating classification on demand.
  - `sd call <action> --json '<payload>' [--idempotency-key <key>] [--dry-run] [--fields <f1,f2>]` — Invokes a Core or connector action.
  - `sd verify` — Runs local repository verification checks declared in `.sourdough/checks.json` inside the sandbox before requesting review.
- **`sourdough_client` (`sdk/client.py`):** Stdlib-only Python client for **Native Code Mode**—allowing employees to write short Python scripts inside Plane 2 to batch calls, filter large results, and perform financial reconciliation without bouncing raw JSON through LLM context. `ActionClientError` aligns its HTTP fallback map with `foundation/errors.py` (4-way `retry_class`, `retryable == (retry_class == "same_call")`, `503 -> ("paused", "never")`, `504 -> ("outcome_unknown", "unknown_outcome")`) and preserves `recovery`, `details`, and `provenance`.

---

## 2. `ActionGateway` Admission Pipeline (`company/gateway.py`)

Every action call—whether from an employee over `:8000 /v1/actions/call` or from the Board over `:8080 /v1/admin/actions/call`—passes through the same five-stage fail-closed pipeline:

1. **Identity & Token Validation:** Verifies `Bearer ShiftToken` (Plane 2) or `X-Sourdough-Actor` against `company.admin_ids` (Board).
2. **Operational Pause Check:** Fails closed immediately (`503 paused`, `retryable=False`) if `company:all`, `agent:<id>`, or target `connector:<name>` is paused.
3. **Monotonic Fencing Check:** Rejects stale callbacks whose `fencing_token` no longer matches the employee's active `Shift` (`409 shift_fenced`).
4. **Dynamic Policy Evaluation:** Evaluates the 5-step Policy Engine (`company/governance/policy.py`), logging every denial synchronously to `audit_log` with the active W3C `trace_id`. Discovery surfaces (`/v1/actions`, `sd describe`, `connector.list`, and Layer 1 prompts) share resource- and environment-aware IAM partial evaluation (`ActionCandidate`) so unauthorized or `live` connector tools never leak into discovery.
5. **Intra-Shift Tool-Repeat Guard (`_ToolRepeatGuard`) & Permanent Action Counters (`_ShiftActionRecorder`):** Tracks consecutive identical `(action, canonical_args)` fingerprints per shift (failing closed with `thrashing_detected` on the 3rd consecutive identical call) and maintains permanent shift-wide counters (`total_actions`, `mutating_actions`, `denied_actions`, `omitted_actions`) independent of the bounded 128-entry trace ring buffer so `ShiftReceipt.no_op` derives strictly from `mutating_actions == 0`.

After admission, `ActionGateway` dispatches built-in actions to focused domain handlers (`company/handlers/`) and external `connector.<name>.*` plus Plane 1 `view.*` actions to `ConnectorService` (`company/connectors/`). See [CLI & Actions Reference](../reference/cli-and-actions.md) for all **31 built-in actions** (`27` static Core actions including `artifact.read` + `connector.list`, `connector.view`, `view.list`, and `view.render`) and canonical error codes.

---

## 3. Non-Refusing `:8000` Delivery Budget (`32 KiB`), `artifacts` & 4-Way `retry_class`

All Plane 2 `:8000` action responses pass through `company/delivery.py` and `company/artifacts.py` (see [D-13](../engineering/decisions/D-13-delivery-budget-and-retry.md)):

- **Unified `32 KiB` Delivery Budget (Never Refuses):** Exact UTF-8 JSON envelopes `<= 32 KiB` return inline unchanged. Oversized Core or connector responses (including `> 4 MiB` payloads) are scrubbed via `foundation/scrubbing.py`, persisted as content-addressed `0o600` blobs under `<data_dir>/artifacts/<sha256[:2]>/<sha256>` (`16 MiB` per-file cap, `256 MiB` company quota with expired-spill sweeping, 7-day TTL sweep), indexed in Core table `artifacts` (`kind='delivery_spill'`), and replaced inline with a bounded preview plus `delivery: {budget_bytes, complete_bytes, artifact_id, sha256, overflow_recovery, next}`. If artifact quota remains full after sweeping expired spills, delivery degrades non-refusingly to a bounded inline preview with `spill_unavailable: true` while preserving `overflow_recovery`.
- **`OverflowRecovery` (`retained` vs. `committed`):** Effectively mutating actions (`descriptor.mutating`, not `dry_run`, and not read-only via `is_read_only_fn`) return `overflow_recovery = "committed"` so employees know the side effect already completed and never re-invoke it; read-only actions return `overflow_recovery = "retained"`.
- **Paged `artifact.read` with Owner Isolation & Provenance Preservation:** Built-in read-only `artifact.read` clamps `max_bytes` to `1..24576` so paged reads never re-spill, enforces owner isolation (`Board` or `created_by == actor_id`) on `delivery_spill` artifacts, and preserves original `meta.provenance` so untrusted external content cannot launder its provenance.
- **Smallest-First Error Packing & Teaching Refusals:** Oversized error envelopes pack `error.details` entries smallest-first and record dropped keys in `error.omitted_details`, preserving `code`, `retry_class`, `retryable`, `recovery`, and `meta.provenance`. Validation failures emit concise 1-sentence **Teaching Refusals** (`teaching_refusal(...)`) naming field path, violated rule, and expected format without echoing caller values.
- **4-Way `retry_class` & Top-Level `meta.provenance`:** Every error classifies retry guidance into `same_call | change_first | never | unknown_outcome` with `retryable == (retry_class == "same_call")`. External connector calls (`connector.<name>.*`, `connector.view`, `view.render` with `connector_view` blocks, and `artifact.read` on connector-origin spills) stamp top-level `meta.provenance = {"trust": "untrusted_external", "source": "connector:<name>"}` on **both success and error** envelopes.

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
- **`sourdough_client` (`sdk/client.py`):** Stdlib-only Python client for **Native Code Mode**—allowing employees to write short Python scripts inside Plane 2 to batch calls, filter large results, and perform financial reconciliation without bouncing raw JSON through LLM context.

---

## 2. `ActionGateway` Admission Pipeline (`company/gateway.py`)

Every action call—whether from an employee over `:8000 /v1/actions/call` or from the Board over `:8080 /v1/admin/actions/call`—passes through the same five-stage fail-closed pipeline:

1. **Identity & Token Validation:** Verifies `Bearer ShiftToken` (Plane 2) or `X-Sourdough-Actor` against `company.admin_ids` (Board).
2. **Operational Pause Check:** Fails closed immediately (`503 paused`) if `company:all`, `agent:<id>`, or target `connector:<name>` is paused.
3. **Monotonic Fencing Check:** Rejects stale callbacks whose `fencing_token` no longer matches the employee's active `Shift` (`409 shift_fenced`).
4. **Dynamic Policy Evaluation:** Evaluates the 5-step Policy Engine (`company/access/evaluator.py`), logging every denial synchronously to `audit_log` with the active W3C `trace_id`.
5. **Intra-Shift Tool-Repeat Guard (`_ToolRepeatGuard`):** Tracks consecutive identical `(action, canonical_args)` fingerprints per shift and fails closed with `thrashing_detected` on the 3rd consecutive identical call so stuck agents exit cleanly instead of burning budget.

After admission, `ActionGateway` dispatches built-in actions to focused domain handlers (`company/handlers/`) and external `connector.<name>.*` actions to `ConnectorService` (`company/connectors/`). See [CLI & Actions Reference](../reference/cli-and-actions.md) for all **28 built-in actions** (26 static Core actions + `connector.list` and `connector.view`) and canonical error codes.

---

## Target Evolution (Proposed RFCs)

- Fixing `_ShiftActionRecorder` 128-action `no_op` truncation, IAM partial-eval scope filtering across `/v1/actions` + `sd describe` + `connector.list`, and `sdk/client.py` `503 paused` retryability drift: **[RFC 01](../engineering/rfcs/01-core-hardening-and-clean-naming.md)**.
- Replacing destructive 24 KiB connector truncation and 4 MiB client hard refusals with a unified `:8000` **Non-Refusing Delivery Budget (`32 KiB`) + Retained Artifact Paging (`art_<sha256>`) + `OverflowRecovery` (`retained`/`committed`) + 4-Way `retry_class` + Teaching Refusals + top-level `meta.provenance`**: **[RFC 02](../engineering/rfcs/02-composable-connectors-and-delivery-budget.md)**.

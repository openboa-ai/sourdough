# Trust Boundaries, Secrets, External Gateway & Policy

Real organizational autonomy is only possible where hard boundaries execute deterministically in server code outside model reasoning (`WHITEPAPER.md` Principle #2).

---

## 1. Split Control-Plane vs. Worker-Plane Authentication

- **Control Plane Listener (`127.0.0.1:<port>` ONLY):** Serves `/healthz`, `/api/v1/*` (including inbound `POST /api/v1/signals`), and `/api/v1/events`. Every route except `GET /healthz` enforces constant-time Bearer match against `<company_dir>/host.token` (`0600` CSPRNG), strict loopback `Host` header validation (`127.0.0.1:<port>` or `localhost:<port>`), and explicit non-loopback CORS denial.
- **Worker Plane Listener (Dedicated Internal Endpoint):** Mounts **strictly** `POST /mcp` (per-`Run` ephemeral `mcp_token`), `POST /llm-proxy/{provider}/{inference_path}` (separate per-`Run` ephemeral `llm_proxy_token`, strictly inference-endpoint allowlisted), and authenticated `/git/{workspace_slug}.git/*` (guarded by pre-body `_GitRpcLimiter` concurrency and per-run write bounds). Every other path returns `404`.
- **Untrusted Inbound `Signals` Boundary & Webhook Verification:** Payloads ingested via `POST /api/v1/signals` are stored in `external_signals` and tagged `trust_level = 'untrusted_external'` via SQLite `CHECK`. When a connector declares `webhook_secret_id`, `POST /api/v1/signals` verifies the raw-body HMAC-SHA256 signature in constant time against the active (and rotation-overlap previous) secret version and enforces a `±300s` timestamp replay window *before* JSON parsing—rejecting forged or expired deliveries (`401`, audited in `audit_log`) with zero mutation to `external_signals` or `work`. Prompts render accepted signal payloads strictly inside untrusted data boundaries; untrusted signals can never modify `Policy`, bypass `allowed_connectors`, expand `writable_paths`, or trigger privileged control flow directly.

---

## 2. Server-Only `SecretStore` & Drain-Safe `SecretScrubber` (`platform/secrets.py`)

- **`LocalAesGcmSecretStore`:** Stores secret payloads inside `<company_dir>/vault.enc` encrypted with AES-256-GCM using a `0600` per-company 256-bit key (`vault.key`). SQLite `secrets` holds metadata only (`secret_id`, `slug`, `scope: connector | llm_provider`, `version`, `status`).
- **Strict Scope Separation:** `OutboundGateway` accepts strictly `scope = 'connector'`; `LlmBudgetProxy` accepts strictly `scope = 'llm_provider'`. Cross-scope binding fails closed.
- **Rotation, Revocation & Drain-Safe Scrubbing:** Rotating a secret increments `version` atomically; revoking deletes ciphertext immediately. **`SecretScrubber`** retains the active secret version **plus every previously active/rotated/revoked version until zero in-flight `Runs` that started under that version remain active**—scrubbing raw, URL-encoded, and base64 variants from logs, errors, `external_actions`, and `audit_log`.

---

## 3. Single-Chokepoint `OutboundGateway` (`platform/egress/`)

Split cleanly into HTTP egress (`http_client.py`), MCP client mediation (`mcp_client.py`), and `LlmBudgetProxy` (`llm_proxy.py`), every external `Action` passes five deterministic controls:

1. **Per-Agent Scope, Composable `RunCapabilities`, Connector Allowlist, MCP Tool Pinning & Server-Owned Risk Classification (Fail-Closed):**
   - Resolves composable `RunCapabilities` (`can_push_main`, `can_use_git_workspace`, `can_read_external`, `can_write_external`, `can_post_work`, `can_manage_triggers`, `can_record_verdict`, `allowed_connectors`) by strictly intersecting work-level overrides with the mode preset (`execute` / `audit` / `isolated_research`) and `agents.allowed_connectors_json` (`NULL` = all enabled company connectors, `[]` = none, `["slug", ...]` = explicit allowlist)—never elevating authority (`403 connector_not_permitted_for_agent`, re-checked on proposal approval and applied to MCP `ext__*` discovery). Any child `Work` or `Trigger` spawned via MCP strictly inherits the caller's narrowed capabilities, and untrusted external signal runs cannot create recurring triggers.
   - Validates scheme (`https://` in `ENV=production`; explicit non-production `--allow-dev-loopback` / `--allow-private-hosts` opt-ins still unconditionally block cloud metadata and public plain HTTP), exact host, HTTP method, path prefix/glob, or MCP `tool_name`.
   - For `kind = 'mcp'` connectors using `mcp.client.streamable_http` over the shared SSRF transport, sanitizes tool descriptions (stripping control characters and bounding length) and validates `connectors.pinned_tools_sha256` when configured—failing closed and emitting a deduplicated `critical` `Finding` if upstream tool definitions silently mutate until explicitly re-pinned by the founder.
   - Classifies `action_risk` (`read | external_write | financial`), `requires_approval`, and integer `amount_micros >= 0` strictly from server-owned `connectors.operation_rules_json` (validated via Pydantic v2 models)—never trusting agent-claimed risk downgrades. Unclassified mutating calls fail closed to `external_write` + `Proposal`.
   - When `can_write_external = false` (including `audit` and `isolated_research` presets), strictly permits permitted `action_risk = 'read'` calls and hard-denies `external_write`/`financial`.
2. **SSRF DNS-Pinning:** Resolves hostname once on host, unwraps IPv6-mapped IPv4 addresses, rejects loopback, private RFC 1918, link-local/metadata, CGNAT, unspecified, and multicast ranges (except explicit non-production opt-ins), enforces `follow_redirects = False`, connects to the pinned IP with TLS SNI and `Host` pinned to the validated hostname, and bounds timeouts and response size.
3. **Work-Scoped Idempotency & `read` vs. Write Failure Separation:**
   - Computes `idempotency_key = sha256(work_id + connector_id + client_call_id)` and `request_sha256` (exact duplicates return stored receipts; payload mismatches return `409 idempotency_conflict`).
   - **`read` Actions:** Network timeouts, 5xx responses, pause kills, or crashes transition `read` actions to **`failed`** (cleanly retryable by the agent). **`read` actions NEVER enter `unknown`, NEVER trip the write circuit breaker, and NEVER create a founder deadlock `Proposal`.**
   - **`external_write` & `financial` Actions:** Before dispatching any write/financial call, rejects fail-closed (`409 unknown_action_pending`) if the work has an unreconciled `unknown` write on that connector.
4. **Atomic Financial Reservation & Connector Rate Limits:**
   - Calls exceeding `policy.financial_auto_approve_micros`, remaining `financial_monthly_limit_micros`, or requiring approval persist `status = 'held'` (`budget_reserved = 0`, zero quota debit) + linked `Proposal`.
   - On transition to `executing` inside `BEGIN IMMEDIATE` (re-checking `company.status = 'active'`), atomically enforces `connectors.rate_limit_policy_json` (`window_seconds`, `max_calls` via `connector_window`, never refunded on failure/crash) and reserves `amount_micros` into exact UTC `YYYY-MM` `budget_window_key` (`budget_reserved = 1`).
5. **Query-First Deterministic Reconciliation Before Founder Stop:**
   - Network timeouts, pause kills after transmit, or crashes transition `executing` writes/financial actions to **`unknown`** with `budget_reserved = 1` intact (**never blind-retrying**).
   - If the connector defines a declarative read-only `reconcile_rules_json` probe, Sourdough executes **Query-First Reconciliation** first:
     - Probe confirms upstream committed (`matched_committed`) -> marks `reconciled`, retains financial reservation, wakes `Work` with receipt (**zero founder interrupt**).
     - Probe confirms upstream rejected/absent (`matched_failed`) -> marks `reconciled`, releases `budget_reserved` from the **exact persisted `budget_window_key`** (safe across month rollovers), wakes `Work` (**zero founder interrupt**).
     - Probe is inconclusive or unconfigured (`inconclusive`) -> atomically upserts an `unresolvable_deadlock` `Proposal` (`action_kind = 'external_action'`) for founder reconciliation.

---

## 4. Deterministic `Policy`, Exact Integer `Budget` & 4 Human Stops

All policy decisions execute synchronously in pure `domain/policy.py`:

- **Nine Hard Ceilings & Stops (`CompanyPolicy`):** Exact integer `company_daily_limit_micros`, `company_monthly_limit_micros`, `financial_auto_approve_micros`, `financial_monthly_limit_micros`, `max_concurrent_runs`, `default_lease_seconds`, `max_tree_cost_micros`, `require_owner_approval_paths`, and `audit_required_paths` (enforced alongside per-agent `daily_budget_micros` and per-connector `connector_window` limits).
- **The 4 Irreducible Human Stops (`proposals`):**
  1. **`financial_threshold`** — Any `financial` `Action` exceeding `financial_auto_approve_micros` or monthly autonomous limit.
  2. **`authority_expansion`** — Any `Changeset` touching case-normalized protected paths (`COMPANY.md`, `.sourdough/**`, `memory/company/founder-decisions.md`, `require_owner_approval_paths`), requiring peer-audit fallback when no distinct peer exists, or exceeding `3` clean-room audit rounds (`MAX_AUDIT_ROUNDS`).
  3. **`irreversible_external`** — Any `external_write` `Action` whose server rule requires explicit human authorization.
  4. **`unresolvable_deadlock`** — Voluntary `sourdough_request_decision` or any `unknown` write/financial `Action` after Query-First reconciliation is inconclusive.
- **Proposal Resolution Contract (`POST /api/v1/proposals/{proposal_id}/resolve`):**
  - Requires `expected_payload_sha256 == proposals.payload_sha256` and atomic `WHERE status = 'pending'` CAS update (`409` on stale/duplicate resolution).
  - Any non-empty `resolution_note` is automatically mirrored into `company:memory/company/founder-decisions.md` as a permanent Taste Anchor.

| `action_kind` | `approve` | `steer` | `reject` | `reconcile` |
|---|---|---|---|---|
| **`gated_changeset`** | Sets `fulfillment_status = 'pending'`; verifies pinned `checked_sha` + server-snapshotted `submitted_update_seq` + protected paths + air-gapped `.sourdough/checks.json` against current `main`. Pass -> 3-step CAS merge (`changeset -> merged`, `work -> done` if `complete`). Stale conflict/check failure -> `fulfillment -> failed`, appends diagnostics, requeues `work -> queued` (**requires a brand-new `Proposal` for any rebased SHA**). | Appends `resolution_note` to `work.updates_json`, requeues `work -> queued`. | Marks `proposal -> rejected`, `changeset -> rejected`, `work -> cancelled`, leaves `main` untouched. | `422 invalid_action` |
| **`external_action`** *(from `held`)* | Re-verifies `agents.allowed_connectors_json`, overrides autonomous financial and connector rate limits while debiting `budget_windows`, dispatches pinned `external_action_id`; `succeeded` -> requeues `work -> queued`; timeout -> `unknown` + Query-First probe. | Cancels `held` action, appends `resolution_note`, requeues `work -> queued`. | Cancels `held` action (`cancelled`), appends denial notice, requeues `work -> queued`. | `422 invalid_action` |
| **`external_action`** *(from `unknown`)* | `422 invalid_action` | `422 invalid_action` | `422 invalid_action` | Requires `reconcile_outcome: succeeded \| failed`. Marks `reconciled`, releases `budget_reserved` from exact `budget_window_key` ONLY if `failed`, appends outcome, requeues `work -> queued`. |
| **`decision`** | Appends `resolution_note` (`approved`), requeues `work -> queued`. | Appends `resolution_note`, requeues `work -> queued`. | Marks `proposal -> rejected`, `work -> cancelled`. | `422 invalid_action` |

---

## 5. Serialized `0ms` Company Pause & Immutable `Audit`

- **`POST /api/v1/company/pause`:**
  1. Acquires `workspace_git_lock` and commits `company.status = 'paused'`, `pause_reason`, and an `audit_log` row inside `BEGIN IMMEDIATE`.
  2. Revokes **every** active `mcp_token` and `llm_proxy_token` in memory in `0ms`.
  3. Interrupts in-flight `OutboundGateway` calls (`read -> failed`; already-transmitted writes `-> unknown` + `reconcile_probe_status = 'none'` pending probe on resume), kills every running `SandboxProcess` and air-gapped check process.
  4. Marks killed `Runs` `interrupted` (`cost_basis = 'unknown_killed'`, `cost_micros = NULL`) and requeues their `running` `Work` to `queued`.
  5. While paused, read endpoints, `Briefing`, `Proposal` `reject`/`reconcile`, and `Changeset` `[Undo]` remain operational; new `Runs`, trigger fires, merges, and external dispatches fail closed (`409 company_paused`).
- **Append-Only `audit_log`:** Enforced by SQLite `BEFORE UPDATE` and `BEFORE DELETE` abort triggers.

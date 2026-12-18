# Trust Boundaries, Secrets, External Gateway & Policy

Real organizational autonomy is only possible where hard boundaries execute deterministically in server code outside model reasoning (`WHITEPAPER.md` Principle #2).

---

## 1. Split Control-Plane vs. Worker-Plane Authentication

- **Control Plane Listener (`127.0.0.1:<port>` ONLY):** Serves `/healthz`, `/api/v1/*` (including inbound `POST /api/v1/signals`), and `/api/v1/events`. Every route except `GET /healthz` enforces constant-time Bearer match against `<company_dir>/host.token` (`0600` CSPRNG), strict loopback `Host` header validation (`127.0.0.1:<port>` or `localhost:<port>`), and explicit non-loopback CORS denial.
- **Worker Plane Listener & `WebEgressProxy` (Dedicated Internal Endpoints):** The Worker Plane HTTP listener mounts **strictly** `POST /mcp` (per-`Run` ephemeral `mcp_token`) and `POST /llm-proxy/{provider}/{inference_path}` (separate per-`Run` ephemeral `llm_proxy_token`, strictly inference-endpoint allowlisted); every other path returns `404`. Alongside it on the same `--worker-host`, **`WebEgressProxy`** (`--web-proxy-port`, default `4312`) provides SSRF-pinned HTTP/HTTPS `CONNECT` egress strictly for agents whose `allowed_web_domains_json` is non-empty—requiring a separate per-`Run` Basic proxy token (`sd:<token>`), restricting targets to canonical DNS hostnames (rejecting IPv4/IPv6 and non-canonical numeric/hex IP literals), pinning DNS through `ssrf.py`, blocking internal Control/Worker/Proxy ports, enforcing HTTPS port `443` only in `ENV=production`, stripping hop-by-hop proxy headers and pinning plaintext `Host:`, verifying initial TLS `ClientHello` SNI == `CONNECT` authority (rejecting missing/mismatched SNI, non-TLS streams, and ECH extensions `0xFE0D` fail-closed before forwarding any upstream bytes, without TLS MITM interception), bounding tunnels/timeouts per run, and aborting every live TCP tunnel in `0ms` on run end, cancellation, lease expiry, policy update commit, or `Company Pause`.
- **Untrusted Inbound `Signals` Boundary & Webhook Verification:** Payloads ingested via `POST /api/v1/signals` are stored in `external_signals` and tagged `trust_level = 'untrusted_external'` via SQLite `CHECK`. When a connector declares `webhook_secret_id`, `POST /api/v1/signals` verifies the raw-body HMAC-SHA256 signature in constant time against the active (and rotation-overlap previous) secret version and enforces a `±300s` timestamp replay window *before* JSON parsing—rejecting forged or expired deliveries (`401`, audited in `audit_log`) with zero mutation to `external_signals` or `work`. Prompts render accepted signal payloads strictly inside untrusted data boundaries; untrusted signals can never modify `Policy`, bypass `allowed_connectors`, or trigger privileged control flow directly.

---

## 2. Server-Only `SecretStore` & Drain-Safe `SecretScrubber` (`platform/secrets.py`)

- **`LocalAesGcmSecretStore`:** Stores secret payloads inside `<company_dir>/vault.enc` encrypted with AES-256-GCM using a `0600` per-company 256-bit key (`vault.key`). SQLite `secrets` holds metadata only (`secret_id`, `slug`, `scope: connector | llm_provider`, `version`, `status`).
- **Strict Scope Separation:** `OutboundGateway` accepts strictly `scope = 'connector'`; `LlmBudgetProxy` accepts strictly `scope = 'llm_provider'`. Cross-scope binding fails closed.
- **Rotation, Revocation & Drain-Safe Scrubbing:** Rotating a secret increments `version` atomically; revoking deletes ciphertext immediately. **`SecretScrubber`** retains the active secret version **plus every previously active/rotated/revoked version until zero in-flight `Runs` that started under that version remain active**—scrubbing raw, URL-encoded, and base64 variants from logs, errors, `external_actions`, and `audit_log`.

---

## 3. Single-Chokepoint `OutboundGateway` (`platform/egress/`)

Split cleanly into HTTP egress (`http_client.py`), MCP client mediation (`mcp_client.py`), and `LlmBudgetProxy` (`llm_proxy.py`), every external `Action` passes five deterministic controls:

1. **Per-Agent Scope, Host Containment & Server-Owned Risk Classification:**
   - Enforces `agents.allowed_connectors_json` (`NULL` = all enabled company connectors, `[]` = none, `["slug", ...]` = explicit allowlist)—re-checked on proposal approval and applied to MCP `ext__*` discovery (`403 connector_not_permitted_for_agent`). Untrusted external signal runs cannot create recurring triggers.
   - Validates scheme (`https://` in `ENV=production`; explicit non-production `--allow-dev-loopback` / `--allow-private-hosts` opt-ins still unconditionally block cloud metadata and public plain HTTP), exact host allowlist, standard HTTP methods (`GET`, `HEAD`, `OPTIONS`, `POST`, `PUT`, `PATCH`, `DELETE`, rejecting `TRACE`/`CONNECT`), and normalized origin-pinned paths.
   - For `kind = 'mcp'` connectors using `mcp.client.streamable_http` over the shared SSRF transport, discovers upstream tools within hard count/byte caps (`256` tools / `256 KiB` schemas), sanitizes tool descriptions (stripping control characters and bounding length), and scrubs secrets across schemas and responses.
   - Classifies `action_risk` (`read | external_write | financial`), `requires_approval`, and integer `amount_micros >= 0` strictly from server-owned `connectors.operation_rules_json` (validated via Pydantic v2 models)—never trusting agent-claimed risk downgrades. Unclassified HTTP `GET`/`HEAD`/`OPTIONS` calls are open-by-default (`read`, no approval); unclassified mutating HTTP/MCP calls fall back to `connectors.default_write_policy` (`'approve'` fail-closed to `Proposal` by default, or `'allow'` for autonomous writes while explicit `operation_rules` and financial limits still hold).
2. **SSRF DNS-Pinning:** Resolves hostname once on host, unwraps IPv6-mapped IPv4 addresses, rejects loopback, private RFC 1918, link-local/metadata, CGNAT, unspecified, and multicast ranges (except explicit non-production opt-ins), enforces `follow_redirects = False`, connects to the pinned IP with TLS SNI and `Host` pinned to the validated hostname, and bounds timeouts and response size.
3. **Work-Scoped Idempotency & `read` vs. Write Failure Separation:**
   - Computes `idempotency_key = sha256(work_id + connector_id + client_call_id)` and `request_sha256` (exact duplicates return stored receipts; payload mismatches return `409 idempotency_conflict`).
   - **`read` Actions:** Network timeouts, 5xx responses, pause kills, or crashes transition `read` actions to **`failed`** (cleanly retryable by the agent). **`read` actions NEVER enter `unknown`, NEVER trip the write circuit breaker, and NEVER create a founder deadlock `Proposal`.**
   - **`external_write` & `financial` Actions:** Before dispatching any write/financial call, rejects fail-closed (`409 unknown_action_pending`) if the work has an unreconciled `unknown` write on that connector.
4. **Atomic Financial Reservation:**
   - Calls exceeding `policy.financial_auto_approve_micros`, remaining `financial_monthly_limit_micros`, or requiring approval persist `status = 'held'` (`budget_reserved = 0`, zero budget debit) + linked `Proposal`.
   - On transition to `executing` inside `BEGIN IMMEDIATE` (re-checking `company.status = 'active'`), atomically reserves `amount_micros` into exact UTC `YYYY-MM` `budget_window_key` (`budget_reserved = 1`).
5. **Query-First Deterministic Reconciliation Before Founder Stop:**
   - Network timeouts, pause kills after transmit, or crashes transition `executing` writes/financial actions to **`unknown`** with `budget_reserved = 1` intact (**never blind-retrying**).
   - If the connector defines a declarative read-only `reconcile_rules_json` probe, Sourdough executes **Query-First Reconciliation** first:
     - Probe confirms upstream committed (`matched_committed`) -> marks `reconciled`, retains financial reservation, wakes `Work` with receipt (**zero founder interrupt**).
     - Probe confirms upstream rejected/absent (`matched_failed`) -> marks `reconciled`, releases `budget_reserved` from the **exact persisted `budget_window_key`** (safe across month rollovers), wakes `Work` (**zero founder interrupt**).
     - Probe is inconclusive or unconfigured (`inconclusive`) -> atomically upserts an `unresolvable_deadlock` `Proposal` (`action_kind = 'external_action'`) for founder reconciliation.

---

## 4. Deterministic `Policy`, Exact Integer `Budget` & 4 Human Stops

All policy decisions execute synchronously in pure `domain/policy.py`:

- **Seven Hard Ceilings (`CompanyPolicy`):** Exact integer `company_daily_limit_micros`, `company_monthly_limit_micros`, `financial_auto_approve_micros`, `financial_monthly_limit_micros`, `max_concurrent_runs`, `default_lease_seconds` (idle-hang watchdog & crash-recovery lease renewed automatically on active run I/O up to a derived `12x` hard wall cap), and `max_tree_cost_micros` (enforced alongside per-agent `daily_budget_micros`). Unknown keys in `policy_json` fail closed.
- **The 4 Irreducible Human Stops (`proposals`):**
  1. **`financial_threshold`** — Any `financial` `Action` exceeding `financial_auto_approve_micros` or monthly autonomous limit.
  2. **`authority_expansion`** — Requests expanding sovereign authority, policy ceilings, or founder-owned `charter/` boundaries.
  3. **`irreversible_external`** — Any `external_write` `Action` requiring explicit human authorization (via server `operation_rules` or `default_write_policy = 'approve'`).
  4. **`unresolvable_deadlock`** — Voluntary `sourdough_request_decision` or any `unknown` write/financial `Action` after Query-First reconciliation is inconclusive.
- **Proposal Resolution Contract (`POST /api/v1/proposals/{proposal_id}/resolve`):**
  - Requires `expected_payload_sha256 == proposals.payload_sha256` and atomic `WHERE status = 'pending'` CAS update (`409` on stale/duplicate resolution).
  - Any non-empty `resolution_note` is automatically mirrored into founder-only `charter/founder-decisions.md` as a permanent Taste Anchor.

| `action_kind` | `approve` | `steer` | `reject` | `reconcile` |
|---|---|---|---|---|
| **`external_action`** *(from `held`)* | Re-verifies `agents.allowed_connectors_json`, overrides autonomous financial caps while debiting `budget_windows`, dispatches pinned `external_action_id`; `succeeded` -> requeues `work -> queued`; timeout -> `unknown` + Query-First probe. | Cancels `held` action, appends `resolution_note`, requeues `work -> queued`. | Cancels `held` action (`cancelled`), appends denial notice, requeues `work -> queued`. | `422 invalid_action` |
| **`external_action`** *(from `unknown`)* | `422 invalid_action` | `422 invalid_action` | `422 invalid_action` | Requires `reconcile_outcome: succeeded \| failed`. Marks `reconciled`, releases `budget_reserved` from exact `budget_window_key` ONLY if `failed`, appends outcome, requeues `work -> queued`. |
| **`decision`** | Appends `resolution_note` (`approved`), requeues `work -> queued`. | Appends `resolution_note`, requeues `work -> queued`. | Marks `proposal -> rejected`, `work -> cancelled`. | `422 invalid_action` |

---

## 5. Serialized `0ms` Company Pause & Immutable `Audit`

- **`POST /api/v1/company/pause`:**
  1. Commits `company.status = 'paused'`, `pause_reason`, and an `audit_log` row inside `BEGIN IMMEDIATE`.
  2. Revokes **every** active `mcp_token`, `llm_proxy_token`, and `WebEgressProxy` grant (aborting live outbound TCP tunnels) in memory in `0ms`.
  3. Interrupts in-flight `OutboundGateway` calls (`read -> failed`; already-transmitted writes `-> unknown` + `reconcile_probe_status = 'none'` pending probe on resume), kills every running `SandboxProcess` and air-gapped check process.
  4. Marks killed `Runs` `interrupted` (`cost_basis = 'unknown_killed'`, `cost_micros = NULL`) and requeues their `running` `Work` to `queued`.
  5. While paused, read endpoints, `Briefing`, and `Proposal` `reject`/`reconcile` remain operational; new `Runs`, trigger fires, and external dispatches fail closed (`409 company_paused`).
- **Append-Only `audit_log`:** Enforced by SQLite `BEFORE UPDATE` and `BEFORE DELETE` abort triggers.

# Trust Boundaries, Secrets, Outbound Gateway & Policy

Real organizational autonomy is only possible where hard boundaries execute deterministically in server code outside model reasoning (`WHITEPAPER.md` Principle #2).

---

## 1. Split Control-Plane vs. Worker-Plane Authentication

- **Control Plane Listener (`127.0.0.1:<port>` ONLY):** Serves `/api/v1/*`, `/api/v1/events`, and `/healthz`. Every route (except `GET /healthz`) enforces:
  1. Constant-time Bearer token match against `<company_dir>/host.token` (`0600` CSPRNG).
  2. Strict loopback `Host` header validation (`127.0.0.1:<port>` or `localhost:<port>`) and explicit non-loopback CORS denial to defeat browser DNS-rebinding attacks.
- **Worker Plane Listener (Dedicated Internal Endpoint):** Mounts **strictly** `/mcp` (requiring per-session `mcp_token`) and `/llm-proxy/*` (requiring separate per-session `llm_proxy_token`). Every other path returns `404`. Untrusted worker containers on a Docker `--internal` network can reach ONLY this listener—never `/api/v1/*`.
- **Zero Premature Multi-Tenant Auth Ceremony in Core:** Remote TLS exposure, VPN/tunneling, or multi-user access control attaches cleanly outside single-node Core via a reverse proxy or dedicated host layer.

---

## 2. Server-Only `SecretStore` & `SecretScrubber` (`platform/secrets.py`)

- **`LocalAesGcmSecretStore`:** Stores secret payloads inside `<company_dir>/vault.enc` encrypted with AES-256-GCM using a `0600` per-company 256-bit key (`vault.key`). SQLite `secrets` stores only metadata (`secret_id`, `slug`, `scope`: `connector | llm_provider`, `version`, `status`)—plaintext never enters SQLite, Git, worker environments, or prompts.
- **Scope Separation, Rotation & Revocation:** `OutboundGateway` accepts only `scope = 'connector'` secrets; `LlmBudgetProxy` accepts only `scope = 'llm_provider'` secrets. Calling `POST /api/v1/secrets` with an existing active `slug` rotates ciphertext atomically (`version += 1`). Revoking marks `status = 'revoked'` and deletes ciphertext immediately so queued or new calls fail closed.
- **`SecretScrubber`:** Strips all active secret values **plus recently rotated/revoked values until all in-flight sessions drain** (raw, URL-encoded, and base64 variants) from harness logs, error envelopes, `external_actions.response_summary_json`, and `audit_log`.

---

## 3. Single-Chokepoint `OutboundGateway` (`platform/egress.py`)

Every external network call via `sourdough_external_call` (`standard` and `blind_research` modes only—strictly forbidden in `review` mode) routes through `OutboundGateway`:

1. **Connector Allowlist, Per-Agent Scope & Server-Owned Risk Classification (Fail-Closed):**
   - Verifies the calling agent's `agents.allowed_connectors_json` (`NULL` = all company connectors, `[]` = none, `["slug", ...]` = explicit allowlist) before resolving the connector (`403 connector_not_permitted_for_agent`, also re-checked when approving held `external_action` proposals and applied to `sourdough_company_state` and Mediating MCP Gateway `tools/list` discovery).
   - Resolves `connector_id` / `slug` (`enabled = 1`), verifying scheme (`https://` in `ENV=production`; loopback `http://127.0.0.1` permitted with `--allow-dev-loopback` and RFC 1918 / ULA private-service `http://` permitted strictly with non-production `--allow-private-hosts`), exact host in `allowed_hosts_json`, HTTP method in `allowed_methods_json`, and path prefix/glob in `allowed_paths_json` (or `tool_name` in `allowed_tools_json`, including optional `"*"` wildcard, for `kind = 'mcp'`).
   - Determines `action_risk` (`read | external_write | financial`), `requires_approval`, and financial `amount_micros` strictly from server-owned `connectors.operation_rules_json` (supporting exact tool names or a trailing `"*"` wildcard rule for MCP connectors)—never trusting agent-claimed risk downgrades. Unclassified HTTP writes and MCP tools fail closed to `external_write` + `Proposal`; unlisted MCP tools are denied.
   - All `financial` calls (including those destined to be `held`) require explicit integer `amount_micros >= 0` (`422 financial_amount_required` otherwise).
2. **SSRF DNS-Pinning:**
   - Resolves hostname once on the host, unwraps IPv6-mapped IPv4 addresses (`::ffff:...`), rejects loopback, private RFC 1918, link-local/metadata (`169.254.0.0/16`, `fe80::/10`), RFC 6598 CGNAT (`100.64.0.0/10`), unspecified, and multicast ranges (except explicit non-production `--allow-dev-loopback` for loopback or `--allow-private-hosts` for allowlisted RFC 1918 / IPv6 ULA service hosts, which still unconditionally blocks link-local cloud metadata IPs and plain HTTP to public internet IPs).
   - Enforces `follow_redirects=False` unconditionally, connects to the pinned IP while setting TLS SNI and `Host` to the validated hostname, and bounds connect/read timeouts and response byte size.
3. **Task-Scoped Idempotency & Unknown-Action Circuit Stop:**
   - Computes `idempotency_key = sha256(task_id + connector_id + client_call_id)` (stable across session retries and crash recovery) and `request_sha256`. Exact duplicates return the stored receipt without re-dispatching; payload mismatches return `409 idempotency_conflict`.
   - Before dispatching any new `external_write` or `financial` call, rejects fail-closed (`409 unknown_action_pending`) if the task already has an unreconciled `unknown` action on that connector.
4. **Atomic Financial Reservation, Commons Rate-Limit Quota & Query-First Reconciliation:**
   - Calls exceeding `policy.financial_auto_approve_micros`, exceeding remaining `financial_monthly_limit_micros`, or requiring human confirmation persist `external_actions.status = 'held'` (`budget_reserved = 0`—never reserving financial or rate-limit quota while held) + a linked `Proposal` and return without dispatch.
   - When `connectors.rate_limit_policy_json` is configured (`window_seconds`, `max_calls_total`, `per_agent_max_calls`, `p1_reserved_calls`), `OutboundExecutor` atomically enforces shared connector capacity, per-agent fairness, and priority-1 emergency capacity reservation (`commons_reserved_for_p1` / `agent_rate_limit_exceeded` / `connector_rate_limit_exceeded`) inside `BEGIN IMMEDIATE`, debiting `budget_windows.call_count` for `connector_window` and `connector_agent_window` on dispatch (never refunded on upstream failure/crash, and never double-charged on idempotent retries; explicit founder approvals account honestly into the same windows while retaining override authority).
   - Immediately upon transitioning to `executing` inside `BEGIN IMMEDIATE` (re-checking `company.status == 'active'`), `financial` calls reserve `amount_micros` into `budget_windows.financial_committed_micros` for the exact UTC `YYYY-MM` `budget_window_key` (`budget_reserved = 1`).
   - Network timeouts, connection resets, pause kills after transmit, or crashes leave `external_actions.status = 'unknown'`, keep `budget_reserved = 1`, and atomically upsert an `unresolvable_deadlock` `Proposal` (`action_kind = 'external_action'`). Sourdough **never blind-retries** an `unknown` action. Reserved funds release from the exact persisted `budget_window_key` ONLY upon deterministic upstream failure or founder `reconcile` confirming failure.

---

## 4. Deterministic `Policy`, Exact Integer `Budget` & 4 Human Stops

All policy decisions run synchronously in pure code (`domain/policy.py`) backed by SQLite `company.policy_json` and `budget_windows`:

- **Hard Spend Ceilings:** Exact integer `company_daily`, `company_monthly`, `agent_daily`, and `review_daily` (`review_budget_cap_bps` share of `daily_budget_micros`) operating limits (`spent_micros`) plus monthly autonomous financial ceiling (`financial_committed_micros`). Breaching an operating ceiling blocks new sessions (or pauses only `review` sessions when `review_daily` is exhausted while leaving `standard` work running) and records a deduplicated `Finding`.
- **The 4 Irreducible Human Stops (`proposals`):**
  1. **`financial_threshold`** — Any `financial` external action exceeding `financial_auto_approve_micros` or monthly autonomous cap.
  2. **`authority_expansion`** — Any Git submission touching case-normalized protected paths (`COMPANY.md`, `.sourdough/**`, `skills/learning/SKILL.md`, `skills/verification/SKILL.md`, `require_owner_approval_paths`), requiring peer-review fallback when no distinct active peer agent exists, or exceeding `max_review_rounds_per_task`.
  3. **`irreversible_external`** — Any `external_write` connector call whose server rule requires explicit human approval.
  4. **`unresolvable_deadlock`** — Explicit agent escalation (`sourdough_request_decision`) or any `unknown` external action requiring founder reconciliation.
- **Proposal Resolution Contract (`POST /api/v1/proposals/{id}/resolve`):**
  - Requires `expected_payload_sha256` matching `proposals.payload_sha256` and executes an atomic `WHERE status = 'pending'` CAS update so stale or duplicate approvals fail closed (`409`).
  - Exact `(action_kind x resolution)` transition truth table:

| `action_kind` | `approve` | `steer` | `reject` | `reconcile` |
|---|---|---|---|---|
| **`gated_merge`** | Sets `fulfillment_status = 'pending'`; verifies `checked_sha` + `expected_update_seq` + protected paths + `.sourdough/checks.json` against current `main` (bounded timeout; async completion if long-running). On pass -> merges via CAS `update-ref`, `task -> done`, `fulfillment -> completed`. On stale conflict/check failure -> `fulfillment -> failed`, appends diagnostics to `updates_json`, requeues `task -> queued` (**requires a brand-new `Proposal` for any rebased SHA**—never silently rebasing an old approval). | Appends `resolution_note` to `tasks.updates_json`, requeues `task -> queued` for revision. | Marks `proposal -> rejected`, `task -> cancelled`, leaves `main` untouched. | `422 invalid_action` |
| **`external_action`** *(from `held`)* | Re-verifies `agents.allowed_connectors_json`, overrides autonomous financial and commons rate-limit caps while atomically debiting `budget_windows.financial_committed_micros` and `budget_windows.call_count`, and dispatches exact pinned `external_action_id`; on `succeeded` -> appends receipt to `updates_json` & requeues `task -> queued`; on `unknown` -> opens reconciliation `Proposal`. | Cancels `held` action, appends `resolution_note` to `updates_json`, requeues `task -> queued`. | Cancels `held` action (`cancelled`), appends denial notice to `updates_json`, requeues `task -> queued` so agent can adapt or stop. | `422 invalid_action` |
| **`external_action`** *(from `unknown`)* | `422 invalid_action` | `422 invalid_action` | `422 invalid_action` | Requires `reconcile_outcome: succeeded \| failed`. Marks action `reconciled`, releases `budget_reserved` from exact `budget_window_key` ONLY if `failed`, appends outcome to `updates_json`, requeues `task -> queued`. |
| **`decision`** | Appends `resolution_note` (`approved`) to `tasks.updates_json`, requeues `task -> queued`. | Appends `resolution_note` to `tasks.updates_json`, requeues `task -> queued`. | Marks `proposal -> rejected`, `task -> cancelled`. | `422 invalid_action` |

---

## 5. Serialized `0ms` Company Pause & Immutable `Audit`

- **`POST /api/v1/company/pause`:**
  1. Acquires `workspace_git_lock` (preventing any concurrent `main` ref update from racing past pause) and commits `company.status = 'paused'`, `pause_reason`, and an `audit_log` entry in `BEGIN IMMEDIATE`.
  2. Revokes **every** active `mcp_token` and `llm_proxy_token` in memory immediately (`0ms`).
  3. Cancels pre-connect `OutboundGateway` tasks cleanly (transitioning already-transmitted interrupted writes to `unknown` + upserting a reconciliation `Proposal`, never falsely `cancelled`), sends `SIGKILL` to every running worker process group, and kills every active worker/check container.
  4. Transitions killed `running` sessions to `interrupted` (honest `partial_proxy` or `unknown_killed` cost basis) and requeues their `running` tasks to `queued` so `POST /api/v1/company/resume` picks up cleanly.
  5. While paused, read endpoints, `Briefing`, `Proposal` `reject`/`reconcile`, and `[Undo]` stay operational; all new sessions, trigger fires, merges, and external dispatches fail closed (`409 company_paused`).
- **Append-Only `audit_log`:** Protected by SQLite `BEFORE UPDATE` and `BEFORE DELETE` abort triggers.

# RFC v2-03: Workload Identity (WIdP/WAG), Multi-Projection Capability Broker, Three-Part Finance & 3 AM Resilience

- **Status:** Proposed
- **Target Delivery:** Milestone 2 (Identity, Broker & Safety Core)
- **Depends On:** [v2-01](v2-01-platform-tenancy-and-repo-architecture.md), [v2-02](v2-02-github-custody-governance-and-memory.md)
- **Owning Wiki Pages (on merge):** `docs/security/identity-and-credentials.md`, `docs/security/connectors-and-egress.md`, `docs/security/governance-and-safety.md`

---

## 1. Purpose & Design Principles

Autonomous employees interacting with real repositories, external SaaS platforms, and live financial venues cannot share static master API keys or rely on brittle prompt-level guardrails. At the same time, agent-side tool invocation protocols are evolving rapidly (from upfront JSON-RPC tool schemas toward programmatic code execution, CLI composition, workspace file projection, and deferred discovery).

Sourdough v2 solves both problems with four enduring boundaries:

1. **Zero-Secret Compute & Per-Principal Workload Identity:** Compute sandboxes and BYOM nodes hold **zero** external credentials—only a short-lived `run_token`. Plane 1 acts as a standards-compliant Workload Identity Provider (WIdP) issuing per-employee **IETF WAG** assertions, **Cloud OIDC** tokens, and downscoped **GitHub App Installation Tokens** with `0ms` revocation.
2. **Broker-First + Swappable Multi-Projection Capabilities:** Humans connect credentials cleanly in the Web UI. One Plane 1 **Capability & Credential Broker** enforces all auth, policy, SSRF, financial caps, idempotency, and audit across upstream `GitHub App`, `Remote MCP`, and `OpenAPI/REST` services—while projecting authorized tools into Compute simultaneously as **Code Mode / CLI**, a **read-only workspace file tree**, and a **Deferred MCP proxy**.
3. **Three-Part Financial Architecture:** Core deletes bespoke SQL double-entry bookkeeping tables and focuses strictly on **pre-execution financial safety + AI/compute cost metering + normalized `FinancialPosture` read contracts**, leaving authoritative balances/fills to Venue/Cash connectors and formal double-entry accounting to swappable Accounting plugins (plain-text GitHub ledger or external accounting MCP).
4. **Tiered 3 AM Fail-Closed Resilience:** Every unattended failure class (LLM stalls, provider outages, BYOM disconnects, thrashing loops, broken automations, budget/drawdown breaches) has deterministic bounded recovery or instant `0ms` fail-closed isolation.

---

## 2. Plane 1 Workload Identity Provider (WIdP) & Per-Principal Brokering

### 2.1 Adopted Cryptographic Standards
- **Library:** `joserfc` (strict RFC 7515 / 7517 / 7518 / 7519 / 8725 compliance; zero hand-rolled JWT/JWK code).
- **Protocols:**
  - **IETF Workload Authorization Grant (WAG):** `draft-carleton-workload-authz-grant-02` + RFC 7523 (`grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer`) + RFC 8414 (AS Metadata) + RFC 8707 (`resource` indicators) + RFC 9728 (Protected Resource Metadata) + MCP Workload Identity Federation (`SEP-1933`).
  - **Human Delegation Separation:** OAuth 2.1 PKCE and companion ID-JAG (`typ: "oauth-id-jag+jwt"`) remain strictly isolated for human-delegated connectors—never conflated with autonomous WAG assertions.
  - **Cloud OIDC Federation:** OpenID Connect Discovery 1.0 (`typ: "JWT"`) for cloud STS / Workload Identity Pools.
  - **Enterprise IdP Exchange:** RFC 8693 Token Exchange (`urn:ietf:params:oauth:token-type:wag`).
  - **GitHub Scoped Auth:** Shared `GitHubAppTokenBroker` (`foundation/workload_identity.py`).

### 2.2 Per-Company Key Ring & Immutable Subjects
- Each Company owns an isolated `ES256` (P-256) signing key ring (`widp_keys`, active + retiring `kid` for zero-downtime rotation) encrypted inside Plane 1 `SecretStore`.
- Every persistent employee receives an immutable, never-reused `workload_sub` (`wl_<uuidv7>`). Ephemeral Mission sub-workers carry an attenuated sub-principal bound to their parent employee's `workload_sub` and Mission scope, never exceeding the parent Permissions Boundary.
- Control Plane maintenance operations (health checks, webhook sync, outbox reconciliation) use a dedicated company service subject (`wl_sys_<company_fingerprint>`), never impersonating an employee.
- **Strict JOSE Header Separation (RFC 8725):**
  - WAG Assertion: `{"alg": "ES256", "typ": "oauth-wag+jwt", "kid": "<kid>"}`, `exp` bounded `60s..300s` (default `120s`), unique `jti`, exact target `aud`.
  - OIDC Federation Token: `{"alg": "ES256", "typ": "JWT", "kid": "<kid>"}`, strict cloud audience binding.
  - Never reused for internal `run_token`s.
- **Four WIdP Discovery Topologies:** `direct_jwks_paste` (default zero-inbound-port export via `sourdough widp export-jwks`), `static_jwks_export`, `enterprise_idp_exchange`, and `direct_well_known` (serving `/.well-known/openid-configuration` & `/.well-known/jwks.json` per company issuer when enabled).

### 2.3 Principal-Partitioned RAM Cache, `0ms` Eviction & `allowed_auth_hosts`
- **`WorkloadCredentialBroker`** caches short-lived upstream access tokens strictly in RAM keyed by `(company_id, connector_id, principal_sub, scope_hash)` with single-flight exchange deduplication and `60s` proactive expiry skew—zero upstream refresh tokens written to disk for WAG/OIDC/GitHub App flows.
- Remote MCP sessions (`Mcp-Session-Id`) and read caches key strictly by `(company_id, connector_id, principal_sub, ...)`.
- **Instant `0ms` Eviction:** Pausing/retiring an employee, revoking a policy, expiring a BYOM lease, or activating `Operational Pause` synchronously evicts all matching cached tokens, MCP sessions, view cache entries, and active `run_token`s.
- **Dual SSRF Allowlists:** Every connector defines separate `allowed_hosts` (API egress) and `allowed_auth_hosts` (OAuth/WAG/IdP metadata and token endpoints), enforced via pinned-IP SSRF-protected HTTP clients so cross-host authorization servers never loosen API egress rules.

---

## 3. Broker-First Architecture & Three-Way Agent Projection

External tool protocols evolve rapidly, whereas authentication, tenancy, authorization, financial limits, and auditing are permanent truths. Sourdough strictly decouples **Plane 1 Capability Brokering** from **Compute-Side Agent Projection**.

```mermaid
flowchart LR
    subgraph Compute["Compute Sandbox (Zero Raw Secrets · run_token Only)"]
        P1["Projection 1 (Primary)\nCode Mode / CLI\n(sd tool search · Python/TS SDK · /batch)"]
        P2["Projection 2\nWorkspace File Tree\n(/sourdough/tools/<conn>/README.md + wrappers)"]
        P3["Projection 3\nDeferred MCP Proxy\n(Discover -> Promote -> Reuse, Append-Only)"]
    end

    subgraph Broker["Plane 1 Capability & Credential Broker (Single Enforcement Gate)"]
        Gate["Fence -> Pause -> Dynamic IAM -> target_binding -> effect_class\n-> Financial Pre-Exec Caps -> Idempotency -> Loop Guard -> Audit"]
        Creds["WIdP / IETF WAG / OAuth 2.1 / Cloud OIDC / GitHubAppTokenBroker"]
    end

    subgraph Upstream["Upstream Adapters"]
        U1["1st-Class GitHub App"]
        U2["Standard Remote MCP"]
        U3["Declarative OpenAPI / REST\n(Venues · Internal APIs)"]
    end

    P1 --> Gate
    P2 --> Gate
    P3 --> Gate
    Gate --> Creds
    Creds --> U1
    Creds --> U2
    Creds --> U3
```

### 3.1 Single Plane 1 Broker API (`/broker/v1/*`)
- **`POST /broker/v1/search`:** Deterministic, actor-IAM-filtered stemmed keyword discovery across authorized connectors, actions, schemas, and documentation (zero unauthorized capability leakage).
- **`POST /broker/v1/invoke`:** Single capability invocation passing through the full enforcement pipeline (`run_token` validation → `Operational Pause` → Dynamic IAM & Permissions Boundary → `target_binding` check → `effect_class` / financial policy gate → idempotency check → Repeat Guard → Delivery Budget → upstream execution → scrubbed audit log).
- **`POST /broker/v1/batch`:** Bounded programmatic batch execution (`MAX_ACTION_BATCH_SIZE = 16`, optional `stop_on_error`) running every item sequentially through the exact same enforcement pipeline with zero privilege bypass.
- **Non-Refusing Delivery Budget:** Large upstream responses spill safely to retained artifact pages (`artifact_ref` + cursor pagination) instead of destructively truncating or rejecting payloads.

### 3.2 Three Swappable Compute-Side Projections
Inside every sandbox/BYOM workspace, the harness exposes ONLY the actor's authorized capabilities via three thin projections targeting `/broker/v1/*`:
1. **Code Mode & CLI *(Primary Default)*:** Lightweight `sd` CLI (`sd tool search`, `sd tool invoke`, `sd tool batch`) plus zero-dependency Python/TypeScript broker SDKs. Agents write short scripts inside the sandbox to search, loop, filter, and aggregate across dozens of brokered API calls locally so only compact summaries enter the LLM context (slashing schema and payload token overhead by `>95%`).
2. **Read-Only Workspace File-Tree Projection:** At session start, authorized connector manifests, `--help` usage docs, and thin executable wrappers are materialized under `/sourdough/tools/<connector>/` (pure read-only files—no kernel FUSE requirement inside containers!), giving agents native `ls`/`cat`/`grep` progressive discovery.
3. **Deferred MCP Proxy:** For ACP harnesses that speak native MCP, Plane 1 exposes a deferred MCP endpoint exposing compact capability indices upfront and appending promoted schemas strictly to the end of the tool list to preserve prompt caches.

### 3.3 Target Binding & Effect Classification (Replacing Global `live`/`sandbox` Flags)
Connectors never rely on an ambiguous global `sandbox`/`live` boolean. Every connector explicitly declares:
- **`target_binding`:** Immutable external resource binding (e.g., `account_id`, `installation_id`, `resource_scopes`, `environment_label` such as `testnet` vs. `subaccount-prod`).
- **`effect_class` (per action):**
  - `read`: Side-effect-free inspection.
  - `reversible_write`: Reversible mutation (branch push, draft PR, issue comment, draft invoice).
  - `financial_mutation`: Real-money order, transfer, refund, payout, or ledger posting.
  - `irreversible_external`: Production deployment, public broadcast, customer email send, permanent deletion.
  - `authority_change`: IAM/policy relaxation, secret rotation, `COMPANY.md` modification.

---

## 4. Three-Part Financial Architecture

Sourdough v2 permanently deletes bespoke SQL double-entry ledger tables from Core and separates financial responsibility cleanly into three cooperating layers:

### Layer 1: Sourdough Core Built-In Financial Controls (Always Active, Zero External Dependency)
1. **AI & Compute Spend Accounting (`usage_records`):** Every LLM request and compute execution records exact provider, model, cached/uncached tokens, compute seconds, USD cost, `intent_category`, and `router_reason`, attributed cleanly to `(company_id, workstream_id, mission_id, employee_id, run_id)` with deduplicated union aggregation to prevent double counting across parent/child work.
2. **Budget Thermostat:** Daily and monthly hard USD/token ceilings per Company, Workstream, Mission, and Employee; automatic `80%` shift-start downgrade cushion to a same-family lightweight profile; automatic `0ms` `Operational Pause` on `100%` breach.
3. **Pre-Execution Financial Connector Guardrails:** Any action classified `effect_class = financial_mutation` enforces deterministic Plane 1 controls **before** upstream dispatch:
   - Mandatory explicit `target_binding` verification (e.g., `exchange:testnet` vs. `exchange:live-subaccount-a`);
   - Mandatory caller-supplied `idempotency_key` (persisted in `broker_outbox` so retries never double-buy, double-charge, or double-refund);
   - Hard single-operation notional limit (`max_single_notional_usd`) and rolling 24h cumulative commit limit (`daily_commit_limit_usd`);
   - Human approval escalation (`Home/Live` Exception Card) strictly when exceeding automated policy ceilings;
   - **Drawdown / Loss Circuit Breaker:** Evaluates incoming `FinancialPosture` snapshots against company risk limits and triggers immediate `0ms` `Operational Pause` + alert signal if drawdown breaches threshold.
4. **Normalized `FinancialPosture` Read Contract:** Standard read schema (`as_of`, `source_connector`, `balances[]`, `net_asset_value_usd`, `period_revenue_usd`, `period_expense_usd`, `realized_pnl_usd`, `unrealized_pnl_usd`). When no financial connector is attached, the UI displays **only** real AI/Compute spend and budget remaining—never fabricating `$0.00` cash balances.

### Layer 2: Venue & Cash Account Connectors (Authoritative SSOT)
Payment processors, corporate banks, brokerages, and exchanges (e.g., Stripe, Mercury, Binance) remain the sole authoritative source of truth for balances, fills, payouts, fees, and positions—ingested via webhooks or scheduled sync into `FinancialPosture` and the Sensory Mesh.

### Layer 3: Swappable Accounting & Bookkeeping Plugins
Formal double-entry general ledgers, multi-currency/crypto cost-basis lots, and tax closes plug in via standard connectors:
- **Zero-SaaS / Multi-Currency Default Preset (GitHub Plain-Text Ledger):** An accounting Automation collects authoritative venue fills/fees plus Sourdough's `usage_records`, drafts balanced plain-text double-entry journal updates in GitHub HQ (`ledger.bean`), verifies `0`-imbalance and live venue balance assertions deterministically via CI (`bean-check`), and merges through normal verification gates.
- **Incorporated Business Preset:** Official Remote MCP connectors for external accounting systems (e.g., Xero, QuickBooks, or programmable ledger APIs) posting idempotent reconciled entries keyed by upstream transaction ID.

---

## 5. 3 AM Resilience & Fail-Closed Recovery Matrix

| Failure Mode | Detection | Deterministic Automated Response | Hard Fail-Closed Invariant |
|---|---|---|---|
| **LLM Stream Stall / Provider 5xx / 429** | Per-chunk `asyncio.timeout` (`180s`, configurable `15s..600s`) or HTTP error | Abort stream cleanly, record partial usage, retry with jitter (`<= 2`), then fail over to backup provider | **Cross-Family Validator MUST NEVER fall back to the Implementer's model family** (fails closed & queues retry instead of breaking verification independence) |
| **BYOM Node Disconnect Mid-Run** | Missed `15s` heartbeats; `45s` Job Lease TTL expiry | Synchronously revoke `run_token` & evict WAG/GitHub cache (`0ms`); requeue from last idempotent checkpoint on another eligible node in the same residency policy | **BYOM-pinned workloads MUST NEVER silently spill onto shared cloud sandboxes** unless company compute policy explicitly authorizes spillover |
| **Agent Loop / Thrashing** | `_ToolRepeatGuard` tracking `(action, canonical_args)` & response SHA-256 | `3x` identical calls emit `meta.loop_warning`; `6x` raises `429 thrashing_detected` and terminates run; `>=90%` turn ceiling emits checkpoint warning | Read-only (`mutating=false`) polling whose response hash changes resets streak so legitimate status waits are not falsely killed |
| **Broken Recurring Automation** | Consecutive failed runs tracked on `automations.consecutive_failures` | Record structured `failure_reason`; at `5` consecutive failures transition to `status='paused'`, `paused_reason='consecutive_failures_exceeded'`, emit alert signal | Never retries indefinitely; requires explicit operator/automation-fix resume |
| **Budget / Financial Drawdown Breach** | Real-time `usage_records` sum & `FinancialPosture` check | At `>= 80%` daily AI budget select lightweight cushion once at run start; at `100%` or financial drawdown breach activate `Operational Pause` | `0ms` revocation of active `run_token`s, cached WAG/GitHub tokens, and outbound broker writes |

---

## 6. Acceptance Oracles (Milestone 2 Gate)

1. **WIdP & IETF WAG Verification:** `WorkloadIdentityProvider` mints `ES256` tokens verified via JWKS (`joserfc`) with strict `typ="oauth-wag+jwt"` vs `typ="JWT"`, immutable `wl_*` subjects, bounded `exp <= 300s`, and RFC 7523 + RFC 8707 exchange against a loopback AS; `0ms` eviction clears employee A's cached tokens and MCP sessions without affecting employee B.
2. **Three-Way Projection Parity:** Calling an authorized connector via `sd tool batch` (Code Mode/CLI), `/sourdough/tools/<conn>/` wrapper, and Deferred MCP proxy all traverse the exact same Plane 1 IAM, `target_binding`, SSRF, and audit gates with zero raw secrets present inside the sandbox.
3. **Financial Pre-Execution & Idempotency Proof:** Against a loopback financial venue twin, duplicate retries with the same `idempotency_key` execute upstream exactly once; orders exceeding `max_single_notional_usd` halt into an Exception approval; simulated drawdown breach triggers `0ms` `Operational Pause` blocking all subsequent mutations.
4. **3 AM Resilience Proof:** Simulated `180s` stream stall aborts cleanly; `6x` identical mutating calls terminate with `429` while changing-output read polling continues; Cross-Family Validator outage refuses same-family fallback; BYOM lease expiry revokes `run_token` in `0ms` without cloud spillover.

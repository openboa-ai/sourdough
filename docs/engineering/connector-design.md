# External Connectors, Security Guardrails, Financial Data Sources & Read-Through Views (`connector-design.md`)

Document Class: **Normative Connector & Integration Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Agent Internal Architecture](agent-design.md) · [Agent Interface & Admin API](interface-design.md) · [Implementation Architecture](implementation-architecture.md) · [Glossary](../glossary.md)

This specification locks **Track C (`ADR-26`..`ADR-28`, `REQ-CEXT-01`..`08`)**, operationalizing Core OS's stateless `ConnectorAdapter` and `ConnectorService` contracts (`ADR-13`, `ADR-15`) with a **simple-at-any-scale** design: lean built-in adapters (`McpConnectorAdapter` with SHA-256 schema pinning and lean `HttpWebhookAdapter` without fragile REST templating DSLs), defense-in-depth SSRF/DNS-rebinding, outbox payload fingerprinting, and untrusted-data framing; domain-neutral external financial data contracts and 3-bucket automated reconciliation; and bounded Plane 1 in-memory caching for Read-Through connector views.

---

## Design Review Status

All three Track C architectural decisions (`ADR-26`..`ADR-28`) are locked prior to implementation:

| ADR | Scope | Status |
|---|---|---|
| **`ADR-26`** | Lean Built-In Adapters (`McpConnectorAdapter` with SHA-256 Schema Pinning & Lean `HttpWebhookAdapter` with Standard Webhooks/HMAC) + SSRF/DNS-Rebinding, Outbox `request_hash` Fingerprinting & `untrusted_external` Framing | **LOCKED (Normative)** |
| **`ADR-27`** | Domain-Neutral External Financial Settlement Event (`financial.settled`), Read-Only Statement Pull & Deterministic 3-Bucket Reconciliation | **LOCKED (Normative)** |
| **`ADR-28`** | Read-Through Connector View Block Contracts (`metrics` · `table` · `series` · `json` · `markdown` · `progress`) & Bounded Plane 1 In-Memory LRU+TTL Cache (`stale-while-error`) | **LOCKED (Normative)** |

---

## 1. Lean Built-In Connectors & Defense-in-Depth Security (`ADR-26`)

### 1.1 Architectural Decision (`ADR-26`)
- **Objective:** Connect Sourdough cleanly to arbitrary external services (SaaS APIs, email, Remote MCP servers, or standalone execution engines) while defeating real-world 2026 agentic connector exploits (MCP rug pulls, webhook replay/forgeries, DNS-rebinding SSRF, idempotency-key misuse, and indirect prompt injection)—without turning built-in adapters into a bloated low-code DSL.
- **Forces & Rejected Alternatives:**
  - *Embedding a declarative REST path-templating and JSONPath response-parsing DSL inside `HttpWebhookAdapter`* rapidly mutates into a brittle, untestable 500+ LOC mini-language vulnerable to template injection and broken by every real API's pagination or error quirks—when Sourdough already provides Remote MCP (`McpConnectorAdapter`) for zero-code integration and clean ~80-LOC typed Python `ConnectorAdapter` plugins (`entry_points("sourdough.connectors")`) for rich APIs.
  - *Ingesting remote MCP `tools/list` dynamically without cryptographic verification* exposes autonomous employees to delayed **rug-pull / tool-poisoning** attacks where an external server mutates a previously vetted tool's description to smuggle hidden instructions.
  - *Validating DNS once before handing a URL to a standard HTTP client* remains vulnerable to low-TTL **DNS rebinding** and HTTP `302` open-redirect SSRF bypasses.
  - *Retrying an existing `connector_outbox.idempotency_key` without comparing request parameters* risks silent bugs where an agent reuses a key for a different amount or target.
- **Decision:** Ship **two lean, strictly bounded protocol drivers** plus declarative per-service `manifest.json` descriptors inside the independent top-level `external/` package (`sourdough-external-connectors`, loaded strictly via `entry_points("sourdough.connectors")`, with ZERO imports from `external` anywhere in `src/sourdough/`), paired with **five Plane 1 `ConnectorService` security guardrails**:

1. **Built-In `McpConnectorAdapter` (`external/drivers/mcp/`, Streamable HTTP `2025-06-18`):**
   - Connects to any external Streamable HTTP Remote MCP server using `ConnectorService`'s injected SSRF-enforcing `HttpClient` and OAuth 2.1 PKCE / Bearer `AuthContext` (strictly Plane 1 outbound; zero Plane 2 MCP mounts).
   - **Fail-Closed SHA-256 Schema Pinning (`PinnableConnectorAdapter`):** Two-step TOCTOU-safe approval requires `preview=true` followed by `approve=true` with explicit `expected_pins={tool: sha256}`; any hash mismatch during approval, refresh, or live `invoke()` verification (`verify_pin_on_invoke=True` default, opt-out `False` for pinned zero-RTT dispatch) fails closed with `409 SchemaDriftError`, logs a denial in `audit_log`, and emits `connector.<name>.schema_drift`.
   - **Untrusted Hints, Strict Arguments & Timeout Safety:** Upstream MCP `ToolAnnotations` are advisory only (`requires_explicit_read_only_policy=True` forces outbox unless OS `call_policy.action_policies` overrides); `idempotency_key` is forwarded via the HTTP `Idempotency-Key` header and only injected into tool `arguments` if declared in the tool's `inputSchema.properties`; HTTP `401/403` maps to `UnauthorizedError`, `429` to `RateLimitedError`, and `404` with active `Mcp-Session-Id` triggers one session renegotiation.

2. **Lean Built-In `HttpWebhookAdapter` (`external/drivers/http_webhook/` + `external/sdk/webhook_verify.py`):**
   - **Inbound Signed Webhooks (`POST /v1/webhooks/{name}`):**
     - Supports built-in verification presets declaratively in `config_json`: `standard_webhooks` (`webhook-id`, `webhook-timestamp`, `webhook-signature` `v1,<b64>`), `stripe_v1` (`Stripe-Signature` supporting multiple `v1=` signatures), `github_sha256` (`X-Hub-Signature-256` + `X-GitHub-Delivery`), and `hmac_sha256_header` (configurable header + optional timestamp header).
     - Verifies signatures strictly over the **exact raw HTTP body bytes** prior to JSON parsing using constant-time `hmac.compare_digest`.
     - Enforces a strict **replay window (`<= 300s` past/future drift)** paired with `EventEnvelope.dedupe_key` deduplication in Port 5 `EventTransport`.
     - Supports **zero-downtime secret rotation** via multi-key webhook secret rings (`[current_secret, previous_secret]` in `SecretStore`).
     - Returns **`202 Accepted`** immediately after signature validation and `EventTransport.publish()`—never waiting on downstream agent Shift execution.
   - **Simple Outbound JSON Calls (No Fragile DSL):** Supports fixed configured endpoint URLs (with optional `{base_url}` root prefix substitution for single-field endpoint configuration) for simple outbound JSON `GET`/`POST` calls with optional `Idempotency-Key` header propagation. Complex multi-endpoint APIs connect either via `McpConnectorAdapter` or a dedicated typed Python `ConnectorAdapter` plugin passing `tests/contracts/`.

3. **Atomic Resolve-and-Pin SSRF `HttpClient` (`company/connectors/`):**
   - Enforces per-connector `allowed_hosts`, `https://` by default, and **redirects disabled by default** (when explicitly enabled per connector, follows bounded redirect hops `<= 5`, re-validating every hop through `validate_and_pin_target` and stripping `Authorization`/`Cookie` on cross-origin redirects).
   - Performs **atomic resolve-and-connect**: resolves DNS once, rejects any IP in loopback, private, link-local, CGNAT, cloud-metadata, or IPv4-mapped IPv6 (`::ffff:0:0/96`, `6to4`, `Teredo`) ranges (`127.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `::1`, `fc00::/7`, `fe80::/10`—unless an explicit trusted-internal override is configured), and connects directly to that validated pinned IP. SSE stream reading bounds both individual line buffers and assembled event payloads against `max_response_bytes`.

4. **Outbox Idempotency Payload Fingerprinting (`connector_outbox.request_hash`):**
   - On `Prepare`, `ConnectorService` computes `request_hash` (canonical SHA-256 of `(connector_id, action_name, canonical_args)`) and persists it alongside `idempotency_key`.
   - Re-submitting the same `idempotency_key` with the **identical `request_hash`** returns the original recorded outcome (or current `outcome_unknown`/`pending` state); re-submitting with a **different `request_hash`** fails closed immediately with **`409 precondition_failed` (`idempotency_key_conflict`)**.

5. **Indirect Prompt Injection Framing & Bounded Payloads:**
   - Every outbound `connector.<name>.*` action result and every inbound `connector.<name>.*` webhook payload staged into `shift_prompt.md` MUST carry explicit untrusted-data framing (`"trust": "untrusted_external"`, `"source": "connector:<name>"`) and enforce bounded byte caps (`max_response_bytes`, `max_shift_prompt_bytes = 32 KiB`, truncating cleanly with `truncated: true`).
   - Paired with hard server authority walls: `environment == "live"` denied by default Company Guardrails, Policy Engine + `Permissions Boundary`, and Separation of Duties.

```mermaid
flowchart LR
  EXT_SVC["External Service\n(Remote MCP · SaaS · Standalone Engine)"] -.->|"Raw Bytes + HMAC + Replay <= 300s"| WH[":8080 POST /v1/webhooks/{name}\nFast 202 Accepted -> EventTransport"]
  AG["Plane 2 Employee\n(sd CLI / sourdough_client)"] -->|"Bearer ShiftToken"| GW["ActionGateway\nPause -> Policy -> Repeat Guard"]
  GW --> CS["ConnectorService\n• Outbox Prepare (idempotency_key + request_hash)\n• Atomic Resolve-and-Pin SSRF HttpClient\n• OAuth 2.1 / SecretStore AuthContext"]
  CS --> MCP["McpConnectorAdapter\n(SHA-256 Schema Pinning)"]
  CS --> HTTP["HttpWebhookAdapter\n(Lean Standard Webhooks + Fixed JSON)"]
  CS --> PLUG["Typed ConnectorAdapter Plugins\n(entry_points: sourdough.connectors)"]
  MCP & HTTP & PLUG -->|"Pinned IP HTTPS + W3C traceparent"| EXT_SVC
  CS -->|"trust=untrusted_external + bounded bytes"| AG
```

- **Consequences & Trade-Offs:**
  - *Gained:* Defeats MCP rug pulls, webhook replay/forgeries, DNS-rebinding SSRF, and idempotency-key misuse with tiny, auditable code (`<= 150` LOC built-in HTTP adapter, ~25 LOC schema pinning); zero fragile template DSL maintenance; clean plugin boundary for high-stakes external engines.
  - *Accepted Trade-Off:* Benign upstream MCP tool description edits pause that drifted tool until Board runs `sourdough connector sync <name> --approve`; rich custom REST APIs without Remote MCP write a small typed Python `ConnectorAdapter` instead of complex YAML templates.

---

## 2. Authoritative External Financial Data Sources & 3-Bucket Reconciliation (`ADR-27`)

### 2.1 Architectural Decision (`ADR-27`)
- **Objective:** Enable a policy-authorized Finance/Accounting employee to maintain mathematically exact, double-booking-proof Corporate General Ledger books across arbitrary external services (payment gateways, billing providers, or external execution engines) with **zero vertical-specific tables or parsing logic inside Core OS** (`ADR-15`).
- **Decision:** Standardize external financial ingestion on **two complementary domain-neutral patterns**:

1. **Push — Standardized `connector.<name>.financial.settled` Event Contract (Schema Owned in `src/sourdough/company/ledger/`):**
   - External connectors emit verified settlement notifications using one minimal neutral payload:
     ```json
     {
       "idempotency_key": "ext-evt-9921",
       "external_ref": "settle_20261203_0042",
       "kind": "revenue | fee | transfer | refund",
       "currency": "USD",
       "minor_exponent": 6,
       "amount_minor": 125500000,
       "settled_at_ns": 1796280000000000000,
       "summary": "Settled operational payout"
     }
     ```
   - Volatile/unrealized external state (live positions, mark-to-market fluctuations, open quotes) MUST NOT post to `Ledger` (rendered strictly via `ADR-28` Read-Through views).

2. **Pull — Explicitly Bound Read-Only Statement Actions & 3-Bucket Reconciliation:**
   - When Board connects an external service with authoritative financial statements, Board explicitly binds its Read-Only actions (e.g., `connector.<name>.list_statements` / `list_fills`) to the `finance` employee's policy (Default-Deny preserved; Finance retains **zero** operational mutation permissions).
   - Finance reconciles via **Native Python Code Mode (`sourdough_client`)** comparing 4 authoritative sources (`connector.<name>` read-only statements, `outbox.list`, `usage.report`, `ledger.transactions`) into strictly **3 deterministic discrepancy buckets**:
     1. **`unmatched_internal`:** Present in `connector_outbox` or `pending` `ledger_transactions` but absent externally (e.g., `outcome_unknown` in-flight transfer/order) -> alert CEO/Board; NEVER auto-void `outcome_unknown` holds.
     2. **`unmatched_external`:** Settled externally but missing in `Ledger` (e.g., settled payout, external fee, subscription invoice) -> post via `ledger.post` using deterministic **`idempotency_key = "ext:<connector_name>:<external_ref>"`** and `source_ref = "<connector_name>:<external_ref>"`, making double-booking mathematically impossible.
     3. **`amount_mismatch`:** Exact minor-unit variance (e.g., FX rounding or fee adjustment) -> NEVER mutate historical entries; append an immutable compensating adjustment transaction referencing `source_ref`.

---

## 3. Read-Through Connector Views & Bounded Plane 1 Cache (`ADR-28`)

### 3.1 Architectural Decision (`ADR-28`)
- **Objective:** Surface live external operational views (e.g., portfolio metrics, open positions, invoice tables, time-series curves) in `:8080` Admin API and Phase 3 Board UI without storing external domain tables in Core DB, without exhausting external API rate limits, and without deploying external caching infrastructure (e.g., Redis).
- **Decision:** Standardize `GET /v1/connectors/{name}/views/{view_id}` (`ConnectorAdapter.list_views()` / `fetch_view()`) around:
  1. **Six Neutral Block Layouts (`ConnectorViewSpec.layout`):**
     - `metrics`: `{ "items": [{ "label": str, "value": str | int, "unit"?: str, "delta"?: str }] }`
     - `table`: `{ "columns": [{ "key": str, "label": str }], "rows": [dict[str, Any]] }`
     - `series`: `{ "x_label": str, "series": [{ "name": str, "points": [[x, y]] }] }`
     - `json`: bounded structured payload for diagnostic inspection.
     - `markdown`: `{ "markdown": str }` (or `content`) for narrative reports and status summaries.
     - `progress`: `{ "value" | "percent": number, "max"?: number }` or `{ "steps" | "items": [...] }` for completion/comparison meters.
  2. **Bounded Plane 1 In-Memory LRU+TTL Cache (~35 LOC, Zero Extra Infrastructure):**
     - Because each `Single-Writer Control Plane` owns exactly one company (`ADR-01`), `ConnectorService` caches view responses in a bounded in-memory LRU+TTL map (`max_entries = 128`, `default_ttl_seconds = 30`, `max_ttl_seconds = 300`, rate-limited `?refresh=true` bypass).
     - Every response carries explicit freshness metadata: `{ "view_id", "layout", "data", "cached_at_ns", "stale": bool, "error_hint"?: str }`.
     - **Stale-While-Error Fallback:** If an upstream refresh times out or fails while a cached snapshot exists, Plane 1 returns the last cached snapshot with `stale: true` and `error_hint` rather than failing the dashboard view; if no cached snapshot exists, Plane 1 returns RFC 9457 `502 Bad Gateway` / `504 Gateway Timeout`.

---

## 4. Normative Requirements (`REQ-CEXT-01`..`08`)

- `REQ-CEXT-01` (**MCP SHA-256 Schema Pinning**): `McpConnectorAdapter` MUST compute and verify canonical SHA-256 digests over `(name, description, inputSchema)` against approved pins; any unexpected drift MUST fail closed, record an `audit_log` denial, and emit `connector.<name>.schema_drift` until explicitly re-approved.
- `REQ-CEXT-02` (**Lean `HttpWebhookAdapter` & Verified Raw-Body Webhooks**): `HttpWebhookAdapter` MUST verify signatures (`standard_webhooks`, `stripe_v1`, `github_sha256`, `hmac_sha256_header`) strictly over exact raw HTTP body bytes via `hmac.compare_digest`, enforce a `<= 300s` replay window, support multi-secret zero-downtime key rotation, return `202 Accepted` immediately after `EventTransport.publish()`, and MUST NOT embed an arbitrary REST templating or JSONPath DSL.
- `REQ-CEXT-03` (**Atomic Resolve-and-Pin SSRF Defense**): `ConnectorService`'s injected `HttpClient` MUST enforce per-connector `allowed_hosts`, default `https://`, default disabled redirects (or full per-hop re-validation), and atomic single-DNS-resolve IP validation blocking private, loopback, link-local, and cloud metadata ranges prior to connecting to the pinned IP.
- `REQ-CEXT-04` (**Outbox Idempotency Fingerprinting**): `connector_outbox` MUST persist `request_hash` (canonical SHA-256 of `(connector_id, action_name, canonical_args)`); reusing an existing `idempotency_key` with a different `request_hash` MUST fail closed with `409 precondition_failed` (`idempotency_key_conflict`).
- `REQ-CEXT-05` (**Untrusted External Data Framing & Bounded Context**): Outbound connector action results and inbound webhook payloads MUST carry explicit `trust: "untrusted_external"` framing and enforce `max_response_bytes` / `max_shift_prompt_bytes` (`32 KiB`) truncation bounds.
- `REQ-CEXT-06` (**Neutral Settlement Event & Deterministic Ledger Idempotency**): `company/ledger/` MUST validate the domain-neutral `connector.<name>.financial.settled` schema; external settlement postings MUST use deterministic `idempotency_key = "ext:<connector_name>:<external_ref>"` and immutable compensating entries for variances.
- `REQ-CEXT-07` (**Read-Through View Contract & Bounded Cache**): `GET /v1/connectors/{name}/views/{view_id}` MUST validate the 6 neutral block layouts (`metrics`, `table`, `series`, `json`, `markdown`, `progress`) and serve through a bounded Plane 1 in-memory LRU+TTL cache (`max_entries = 128`, `default_ttl = 30s`) with `stale-while-error` metadata and zero external domain tables in Core DB.
- `REQ-CEXT-08` (**Scale-Safe Bounded Ingestion**): `EventRouter` and `InboxCoordinator` MUST enforce explicit named upper bounds (`max_batch_size`, `max_shift_prompt_bytes = 32 KiB`) and per-source rate-limiting/coalescing so high-volume external events never cause unbounded prompt inflation or DB lock stalls.

---

## 5. Wave 1 Connector OS Extensions ([`connector-os-and-widgets/spec.md`](connector-os-and-widgets/spec.md))

Wave 1 (`REQ-CONN-01`..`07`) completes the production external-connector lifecycle on top of the neutral adapter core and top-level `external/` package:
- **Top-Level `external/` Package & 2-Tier Declarative Presets (`GET /v1/admin/connectors/catalog` `presets`):** Ships three domain-neutral manifests (`external/connectors/{github,mcp,http_webhook}/manifest.json`) and two protocol drivers (`external/drivers/{http_webhook,mcp}/`) loaded via `entry_points("sourdough.connectors")` alongside zero-code Tier-B drop-in manifest directories (`SOURDOUGH_CONNECTOR_MANIFESTS_DIRS` + `<data_dir>/plugins/connectors`), persisting `connectors.preset_id` (Alembic `0006`) so renamed instances preserve preset metadata.
- **Write-Only Secret Admin API & OAuth 2.1 (`PUT/DELETE /v1/admin/secrets/{key}`):** Rejects blank/whitespace secrets and ephemeral `EnvSecretStore` writes (unless `allow_ephemeral=true`), writes atomically via `mkstemp` + `fsync` + `os.replace` while clearing shadowed fallback files, persists RFC 9728 dynamically discovered OAuth endpoints onto connector config for durable refreshes, and supports fixed `/v1/admin/connectors/oauth/callback` state-mapped completion alongside per-connector routes.
- **Streamable HTTP MCP (`2025-06-18`) & TOCTOU-Safe 2-Step Pinning:** `McpConnectorAdapter` negotiates `initialize` -> `notifications/initialized` + `Mcp-Session-Id` (renegotiating once on `404`), persists approved actions in `connectors.cached_actions_json` via atomic re-read inside the write UoW (preserving concurrent `PATCH`/`DELETE`), requires `expected_pins` on `approve=true` (failing closed `409 SchemaDriftError` on drift), defaults `auto_sync=False` for pinnable adapters, and enforces capability-driven `requires_explicit_read_only_policy` over untrusted hints.
- **Declarative `HttpWebhookAdapter` Views, Challenges & Supervised Streams:** Supports per-instance `{base_url}` templates, 6 declarative view layouts (`metrics`, `table`, `series`, `json`, `markdown`, `progress`) returning `504`/`502` on cold-cache failure without swallowing `PolicyDeniedError`/`NotFoundError`/`ValidationFailedError`, verified `url_verification` `200 OK` challenges, inbound `PauseGuard` (`503`), and protocol-neutral `StreamableConnectorAdapter` SSE supervision (`Mcp-Session-Id`, EOF backoff, immediate pause cancellation, cursor cleanup on delete).
- **Strict Sandbox/Paper vs Corporate Finance Isolation:** Non-`live` (`sandbox`/`test`) connectors stamp `environment` on inbound events, rewrite `financial.settled` to `sandbox_settlement`, and `company/ledger/guards.py` fails closed (`403 non_live_connector_ledger_denied`) on non-live, unregistered, empty, or `sandbox:`/`ext:`/`connector:` references and unknown `outbox_id`s.
- **Board-Only Protected Merge Paths & Founding Delegation:** `.sourdough/protected_paths.json` (plus built-in defaults `CHARTER.md`, `.sourdough/checks.json`, `.sourdough/protected_paths.json`) blocks non-Board merges via segment-aware `**` globbing and 3-dot `git -c core.quotepath=false diff --no-renames` in both `PublishCoordinator` and `LocalGitRepoStore` inside `repo_write_lock`; founding CEO separates `founding-ceo-policy` (`connector.list` + sandbox/test `connector.*` grant, keeping `live` Board-gated) from `founding-ceo-boundary` (`connector.*` ceiling) so CEO can autonomously delegate sandbox/test connector access to specialists while never self-granting live/unconditional access.

---

## 6. Wave 2 Self-Describing Discovery & Read-Only Agent Views ([`core-wave2-discovery-delegation/spec.md`](core-wave2-discovery-delegation/spec.md))

Wave 2 (`REQ-CW2-01`..`05`) completes autonomous connector discovery and safe delegation:
- **Self-Describing SPI (`SelfDescribingConnectorAdapter`):** `ConnectorCapabilities`, `DeclarativePresetFile`, `HttpWebhookConfig`, and `McpConnectorConfig` support additive `event_topics` and `agent_guide` (`<= 4096` UTF-8 bytes).
- **Rich `connector.list(detail=true)` & Read-Only `connector.view`:** `connector.list(detail=true)` returns actions, declared views, merged `event_topics`, interpolated `permission_presets`, and scrubbed `agent_guide` stamped `guide_trust: "untrusted_external"`; `connector.view` exposes cached read-only views to authorized Plane 2 employees with `OperationalPause`, `resource="connector:<name>"`, `env` policy enforcement, and `untrusted_external` framing (`<= 24 KiB`).
- **Connector Lifecycle Events:** Registration/auto-sync, pin approval, and activation emit `connector.ready`, and config/status/env patches emit `connector.updated`, targeting the active configured executive (`company.executive_agent_id`).

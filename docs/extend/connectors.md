# External Connectors

**Purpose:** Attach arbitrary external services—GitHub, Remote MCP servers, SaaS APIs, signed webhooks, or standalone execution engines—to a Sourdough company with strict secret isolation, SSRF defense, idempotent outbox execution, and zero domain coupling in Core.

---

## 1. Zero-Secret, Zero-Raw-Network Plugin Boundary (`external/`)

Sourdough separates connector orchestration (`src/sourdough/company/connectors/`) from external protocol drivers (`external/`, distributed as `sourdough-external-connectors` and loaded strictly via `entry_points("sourdough.connectors")`):

- **Zero Imports from `external/` Inside Core (`src/sourdough/`):** Enforced by `tests/unit/test_architecture.py`.
- **Zero Raw Sockets & Zero Secrets in `external/`:** Protocol drivers depend solely on `pydantic` and `foundation/contracts/connector.py`. They receive Plane 1's SSRF-enforcing `HttpClient` and opaque `AuthContext` (supporting `verify_hmac_sha256` and credential header injection) and NEVER import `httpx`, `urllib`, `socket`, `mcp`, `standardwebhooks`, or `SecretStore`.
- **Composable 3-Channel Connector SPI (`foundation/contracts/connector.py` & `company/connectors/composite.py`):** Under a single `connectors` row (one IAM scope `connector:<name>`, one `call_policy_json`, one secret scope, one outbox namespace), a `v2` connector composes independent `OutboundDriver` (`mcp`, `http_json`), `InboundDriver` (`webhook`, `sse_generic`, `mcp_sse`), and `ViewDriver` (`http_view`, `mcp_resource_view`) channels under `config_json = {"channels": {"outbound": ..., "inbound": ..., "views": ...}}`. Legacy `v1` configs without `"channels"` auto-desugar cleanly to their `adapter_type` with full backward compatibility.
- **Two-Tier Extensibility:**
  - **Tier A (Protocol Drivers):** Python `ConnectorPlugin` / `ChannelDriverPlugin` implementations registered via `entry_points("sourdough.connectors")`. Built-in drivers: `mcp` (`external/drivers/mcp/`) and `http_webhook` (`external/drivers/http_webhook/`).
  - **Tier B (Declarative Manifests):** Zero-code JSON presets (`manifest_schema_version` `1` or `2`) under `external/connectors/*/manifest.json`, `<data_dir>/plugins/connectors/*/manifest.json`, or `<dir>/*/manifest.json` via `SOURDOUGH_CONNECTOR_MANIFESTS_DIRS`. Built-in presets: unified `v2` **`github`** (`outbound: mcp` + `inbound: webhook` + `views: http_view`), plus generic **`mcp`** and **`http_webhook`**.

---

## 2. Built-In Protocol Drivers (`main`)

### Streamable HTTP MCP Driver (`external/drivers/mcp/`)
- Connects to Streamable HTTP (`2025-06-18`) Remote MCP servers strictly from Plane 1 (zero Plane 2 MCP mounts), structured cleanly into `protocol.py`, `adapter.py`, and `plugin.py` (exposing `McpConnectorAdapter`, `McpOutboundDriver`, `McpSseInboundDriver`, and `McpResourceViewDriver`).
- **Paginated `tools/list` & Subset-Pinning:** Follows `nextCursor` up to `MAX_MCP_TOOL_PAGES = 20` with cycle detection failing closed on repeated cursors. `list_actions()` filters to `t["name"] in config.pinned_tool_hashes` before `verify_mcp_pin()` so subset-pinned servers never crash on unpinned upstream tools.
- **TOCTOU-Safe Two-Step SHA-256 Schema Pinning (`PinnableConnectorAdapter`):**
  1. `POST /v1/admin/connectors/{name}/sync` with `preview=true` fetches remote tool definitions and computes canonical SHA-256 digests over `(name, description, inputSchema)`.
  2. Approval requires `approve=true` with explicit `expected_pins={tool: sha256}` (supporting exact or subset approval). Any removed or altered hash fails closed with `409 SchemaDriftError`, logs an `audit_log` denial, and emits `connector.<name>.schema_drift`.
- **Plane 1 Session Reuse, TTL Pin Cache & Reconcile:** `ConnectorService` caches `Mcp-Session-Id` per connector (renegotiating once on HTTP `404` session expiry), verifies pins on a configurable TTL (`pin_verify_ttl_seconds = 300`, `0` = every call, invalidated immediately on `notifications/tools/list_changed` or Board `sync`), reads `accepts_idempotency_key` from persisted `cached_actions_json`, and inspects both `structuredContent` and JSON-parsed `content[0].text` during reconcile.
- **Untrusted Upstream Hints:** Upstream MCP `readOnlyHint` annotations are advisory only (`requires_explicit_read_only_policy=True`). Mutations route through `connector_outbox` unless explicitly classified read-only in OS-owned `call_policy.action_policies`.

### Signed Webhook, JSON HTTP & Read-Through View Driver (`external/drivers/http_webhook/`)
- Exposes backward-compatible `HttpWebhookAdapter` alongside composable channel drivers `HttpJsonOutboundDriver` (`http_json`), `WebhookInboundDriver` (`webhook`), `SseGenericInboundDriver` (`sse_generic`), and `HttpViewDriver` (`http_view`).
- **Inbound Signed Webhooks (`POST /v1/webhooks/{name}`):** Supports declarative verification presets (`standard_webhooks`, `stripe_v1`, `github_sha256`, `hmac_sha256_header`) verified over exact raw body bytes with `hmac.compare_digest`, `<= 300s` replay protection, multi-secret zero-downtime rotation rings, `url_verification` challenges, declarative `event_type_header` (evaluated before generic `payload.get("type")`) + `event_type_json_path`, and immediate `202 Accepted` after `EventTransport.publish()`.
- **Outbound JSON Calls (`GET | POST | PUT | PATCH | DELETE`):** Sends `json_body` on `POST | PUT | PATCH`, supports `{base_url}` substitution and RFC 3986 `{param}` path-parameter interpolation failing closed on `/`, `\`, `..`, `%2f`, `%5c`, null bytes, and empty segments.
- **Read-Through Views & Dot-Path Projection:** Supports per-view `auth_mode: "shared" | "none"`, zero-dependency O(N) dot-path projection (`root_path`, `fields`, `max_rows = 200`), and auto-wraps top-level JSON array responses as `{"items": parsed}` across all six neutral layouts.

---

## 3. Five Plane 1 `ConnectorService` Security Guardrails

1. **Pooled SSRF-Pinning Transport & Runtime Resilience (`company/connectors/transport.py`, `http_client.py`):** `SsrfPooledTransport` wraps `httpcore.AsyncConnectionPool` (`max_connections=20`, `max_keepalive_connections=10`, `keepalive_expiry=30.0`) with `SsrfPinningNetworkBackend`, resolving DNS once, blocking loopback/private/link-local/CGNAT/metadata/IPv4-mapped IPv6 ranges (`127.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `::1`, `fc00::/7`, `fe80::/10`), connecting directly to the pinned IP while preserving TLS SNI, X.509 hostname verification, and HTTP Keep-Alive reuse. Every `httpx.AsyncClient` sets `trust_env=False` unconditionally so `HTTP_PROXY`/`HTTPS_PROXY` cannot bypass SSRF pinning; long-lived `stream_sse` uses an isolated unpooled transport; pooled clients are evicted and closed immediately on `patch_connector`/`delete_connector` and Control Plane shutdown. Per-connector runtime controls enforce `max_concurrency = 8`, `rate_limit_rpm = 120` (`429 rate_limited`), and a 3-state circuit breaker (`closed -> open -> half_open`).
2. **Transactional Outbox, Pace Caps & Active Reconciler (`company/connectors/outbox.py`, `startup_reconcile.py`):** Before preparing a new outbox row, `outbox.py` enforces optional per-connector Pace Caps (`pace_caps.max_open_pending`, `pace_caps.max_per_window` / `window_seconds`) without blocking idempotent replays. `Prepare` persists `connector_outbox` with `UNIQUE(connector_id, idempotency_key)` and canonical SHA-256 `request_hash`. Reusing a key with different arguments fails closed (`409 idempotency_key_conflict`). `Dispatch` runs strictly outside DB locks; `Finalize` records `succeeded` / `failed` / `outcome_unknown`. `ControlPlaneOrchestrator` polls due `outcome_unknown` records every 15s (`next_reconcile_at_ns`) with exponential backoff (`15s -> 30s -> 60s -> 120s -> 300s -> 600s`, max 12 attempts), clearing the schedule and emitting `company.health_alert` on exhaustion or `ReconcileUnsupported`.
3. **Indirect Prompt Injection Framing & Durable Stream Cursors:** Outbound connector results and inbound webhook payloads carry `trust: "untrusted_external"` and `source: "connector:<name>"` framing with bounded payload caps (`24 KiB` response cap, `32 KiB` shift prompt cap). SSE stream cursors persist in `connectors.{stream_cursor, stream_cursor_updated_at_ns}` (flushed every 2s or 10 events plus clean shutdown).
4. **Sandbox vs. Live Isolation:** `environment == "live"` is denied by default company guardrails (`company.allow_live_connectors=false`). Non-live connectors rewrite `financial.settled` to `sandbox_settlement` and are blocked from Corporate General Ledger postings.
5. **Write-Only Secrets & Durable OAuth 2.1 PKCE (`PUT/DELETE /v1/admin/secrets/{key}`):** Supports RFC 9728 OAuth discovery, shared single-flight token refresh (`foundation/oauth.py`), atomic `mkstemp` + `fsync` + `os.replace` writes, and durable `0o600` OAuth PKCE pending state files under `<data_dir>/state/oauth_pkce/<sha256(state)>.json` (`O_NOFOLLOW`, atomic unlink consume, `<= 64` entries, 600s TTL, excluded from SQLite, `SecretStore`, and portable export in `company/admin/bootstrap.py`).

---

## 4. Authoring a New Connector

1. **Zero-Code Declarative Preset (Tier B):** Place a `manifest.json` (`manifest_schema_version: 1` or `2`) inside a preset subdirectory (`<data_dir>/plugins/connectors/<preset>/manifest.json` or `<manifest_dir>/<preset>/manifest.json`) declaring `preset_id`, `adapter_type` (`"composite"` for `v2` channel configs), `default_config`, `default_call_policy`, `auth_fields`, `permission_presets`, `event_topics`, and `agent_guide` (`<= 4096` UTF-8 bytes). Files placed directly at the root of `plugins/connectors/` without a preset subdirectory are ignored by the loader.
2. **Typed Python Driver (Tier A):** Implement `ConnectorPlugin` / `ChannelDriverPlugin` (`OutboundDriver`, `InboundDriver`, `ViewDriver`, or legacy `ConnectorAdapter`) in a separate distribution exposing `entry_points(group="sourdough.connectors")`, keeping zero raw network or secret imports, and verify it against `tests/contracts/test_connector_adapter_contract.py`.

---

## Target Evolution (Proposed RFCs)

- **Scale-Safe `:8000` Delivery Budget (`artifacts` table `#21`), 4-Way `retry_class`, top-level `meta.provenance` on connector errors, and `O(1)` Layer 1 prompt discovery:** **[RFC 02](../engineering/rfcs/02-composable-connectors-and-delivery-budget.md)** (§2.4).

# External Connectors

**Purpose:** Attach arbitrary external services—GitHub, Remote MCP servers, SaaS APIs, signed webhooks, or standalone execution engines—to a Sourdough company with strict secret isolation, SSRF defense, idempotent outbox execution, and zero domain coupling in Core.

---

## 1. Zero-Secret, Zero-Raw-Network Plugin Boundary (`external/`)

Sourdough separates connector orchestration (`src/sourdough/company/connectors/`) from external protocol drivers (`external/`, distributed as `sourdough-external-connectors` and loaded strictly via `entry_points("sourdough.connectors")`):

- **Zero Imports from `external/` Inside Core (`src/sourdough/`):** Enforced by `tests/unit/test_architecture.py`.
- **Zero Raw Sockets & Zero Secrets in `external/`:** Protocol drivers depend solely on `pydantic` and `foundation/contracts/connector.py`. They receive Plane 1's SSRF-enforcing `HttpClient` and opaque `AuthContext` (supporting `verify_hmac_sha256` and credential header injection) and NEVER import `httpx`, `urllib`, `socket`, or `SecretStore`.
- **Two-Tier Extensibility:**
  - **Tier A (Protocol Drivers):** Python `ConnectorAdapter` implementations registered via `entry_points("sourdough.connectors")`. Built-in drivers: `mcp` (`external/drivers/mcp/`) and `http_webhook` (`external/drivers/http_webhook/`).
  - **Tier B (Declarative Manifests):** Zero-code JSON presets under `external/connectors/*/manifest.json`, `<data_dir>/plugins/connectors/*/manifest.json`, or `<dir>/*/manifest.json` via `SOURDOUGH_CONNECTOR_MANIFESTS_DIRS`. Built-in presets: **`github`**, **`mcp`**, and **`http_webhook`**.

---

## 2. Built-In Protocol Drivers (`main`)

### Streamable HTTP MCP Driver (`external/drivers/mcp/`)
- Connects to Streamable HTTP (`2025-06-18`) Remote MCP servers strictly from Plane 1 (zero Plane 2 MCP mounts).
- **TOCTOU-Safe Two-Step SHA-256 Schema Pinning (`PinnableConnectorAdapter`):**
  1. `POST /v1/admin/connectors/{name}/sync` with `preview=true` fetches remote tool definitions and computes canonical SHA-256 digests over `(name, description, inputSchema)`.
  2. Approval requires `approve=true` with explicit `expected_pins={tool: sha256}`. Any hash drift on approval, refresh, or invocation fails closed with `409 SchemaDriftError`, logs an `audit_log` denial, and emits `connector.<name>.schema_drift`.
- **Untrusted Upstream Hints:** Upstream MCP `readOnlyHint` annotations are advisory only (`requires_explicit_read_only_policy=True`). Mutations route through `connector_outbox` unless explicitly classified read-only in OS-owned `call_policy.action_policies`.

### Signed Webhook & JSON HTTP Driver (`external/drivers/http_webhook/`)
- **Inbound Signed Webhooks (`POST /v1/webhooks/{name}`):** Supports declarative verification presets (`standard_webhooks`, `stripe_v1`, `github_sha256`, `hmac_sha256_header`) verified over exact raw body bytes with `hmac.compare_digest`, `<= 300s` replay protection, multi-secret zero-downtime rotation rings, `url_verification` challenges, and immediate `202 Accepted` after `EventTransport.publish()`.
- **Outbound JSON Calls & Read-Through Views:** Supports configured JSON endpoints (`{base_url}` prefix substitution) and declarative read-through views (`metrics`, `table`, `series`, `json`, `markdown`, `progress`).

---

## 3. Five Plane 1 `ConnectorService` Security Guardrails

1. **Atomic Resolve-and-Pin SSRF Client (`company/connectors/http_client.py`):** Enforces per-connector `allowed_hosts`, default `https://`, redirects disabled by default (or per-hop re-validation stripping `Authorization`/`Cookie` cross-origin), single DNS resolution blocking loopback/private/link-local/CGNAT/metadata/IPv4-mapped IPv6 ranges (`127.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `::1`, `fc00::/7`, `fe80::/10`), and direct connection to the pinned IP.
2. **Transactional Outbox & Active Reconciler (`company/connectors/outbox.py`, `startup_reconcile.py`):** `Prepare` persists `connector_outbox` with `UNIQUE(connector_id, idempotency_key)` and canonical SHA-256 `request_hash`. Reusing a key with different arguments fails closed (`409 idempotency_key_conflict`). `Dispatch` runs strictly outside DB locks; `Finalize` records `succeeded` / `failed` / `outcome_unknown`. `ControlPlaneOrchestrator` polls due `outcome_unknown` records every 15s (`next_reconcile_at_ns`) with exponential backoff (`15s -> 30s -> 60s -> 120s -> 300s -> 600s`, max 12 attempts), clearing the schedule and emitting `company.health_alert` on exhaustion or `ReconcileUnsupported`.
3. **Indirect Prompt Injection Framing & Durable Stream Cursors:** Outbound connector results and inbound webhook payloads carry `trust: "untrusted_external"` and `source: "connector:<name>"` framing with bounded payload caps (`24 KiB` response cap, `32 KiB` shift prompt cap). SSE stream cursors persist in `connectors.{stream_cursor, stream_cursor_updated_at_ns}` (flushed every 2s or 10 events plus clean shutdown).
4. **Sandbox vs. Live Isolation:** `environment == "live"` is denied by default company guardrails (`company.allow_live_connectors=false`). Non-live connectors rewrite `financial.settled` to `sandbox_settlement` and are blocked from Corporate General Ledger postings.
5. **Write-Only Secrets & Durable OAuth 2.1 PKCE (`PUT/DELETE /v1/admin/secrets/{key}`):** Supports RFC 9728 OAuth discovery, shared single-flight token refresh (`foundation/oauth.py`), atomic `mkstemp` + `fsync` + `os.replace` writes, and durable `0o600` OAuth PKCE pending state files under `<data_dir>/state/oauth_pkce/<sha256(state)>.json` (`O_NOFOLLOW`, atomic unlink consume, `<= 64` entries, 600s TTL, excluded from SQLite, `SecretStore`, and portable export in `company/admin/bootstrap.py`).

---

## 4. Authoring a New Connector

1. **Zero-Code Declarative Preset (Tier B):** Place a `manifest.json` inside a preset subdirectory (`<data_dir>/plugins/connectors/<preset>/manifest.json` or `<manifest_dir>/<preset>/manifest.json`) declaring `preset_id`, `adapter_type`, `default_config`, `default_call_policy`, `auth_fields`, `permission_presets`, `event_topics`, and `agent_guide` (`<= 4096` UTF-8 bytes). Files placed directly at the root of `plugins/connectors/` without a preset subdirectory are ignored by the loader.
2. **Typed Python Driver (Tier A):** Implement `ConnectorAdapter` in a separate distribution exposing `entry_points(group="sourdough.connectors")`, keeping zero raw network or secret imports, and verify it against `tests/contracts/test_connector_adapter_contract.py`.

---

## Target Evolution (Proposed RFCs)

- **Composable 3-Channel Connector SPI (`OutboundDriver` / `InboundDriver` / `ViewDriver`)** allowing one `github` connector to own MCP tools + signed webhooks + REST views simultaneously, MCP cursor pagination + subset-pin fix + `Mcp-Session-Id` reuse + TTL pin cache, HTTP 5-method + path-params + O(N) view projection, `httpcore` pooled `SsrfPooledTransport` (`trust_env=False`) + rate limits + circuit breakers + Pace Caps, and Plane 1 `AppViewRegistry`: **[RFC 02](../engineering/rfcs/02-composable-connectors-and-delivery-budget.md)**.

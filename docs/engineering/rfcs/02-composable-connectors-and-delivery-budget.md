# RFC 02: Composable 3-Channel Connectors, Plane 1 App Views & Scale-Safe Delivery Budget

- **Status:** Proposed
- **Target Schema Impact:** **1 new Core table (`#21: artifacts`)** -> 20 tables (22 after RFC 04).
- **Owning Wiki Pages (on merge):** `extend/connectors.md`, `extend/app-views.md`, `platform/tools-and-gateway.md`, `platform/agent-harness.md`, `reference/cli-and-actions.md`, `reference/schema-and-config.md`, `decisions/D-07-zero-secret-connectors.md`, new `decisions/D-13-delivery-budget-and-retry.md`.

---

## 1. Purpose & Problem Statement

Scaling a Sourdough company across real external services and high-volume autonomous shifts exposes two closely connected bottlenecks:

1. **External Connector Surface Bottlenecks:**
   - One `connectors` row currently binds to a single monolithic `adapter_type`, making real multi-channel apps impossible (`external/connectors/github/manifest.json` binds to `mcp` yet declares webhook `event_topics` that `McpConnectorAdapter` cannot accept, and has zero views).
   - `McpConnectorAdapter` crashes `list_actions()` on subset-pinned servers, runs `tools/list` before every `tools/call`, discards `Mcp-Session-Id`, ignores `nextCursor`, drops `idempotency_key` when `verify_pin_on_invoke=False`, and ignores `structuredContent` on reconcile.
   - `HttpWebhookAdapter` supports only `GET|POST`, hardcodes `x-github-event`, lacks path-parameter interpolation and view projection, and crashes on JSON array views.
   - `PinnedSsrfHttpClient` opens/closes a fresh `httpx.AsyncClient` on every hop without `trust_env=False` (leaving `HTTP_PROXY` able to bypass SSRF pinning), with zero pooling, rate limiting, concurrency caps, circuit breakers, or external Pace Caps.
   - `/repo/company/widgets/*.json` is parsed in frontend TypeScript (`apps/client/src/connectors/repoWidgets.ts`), hardcoding branch `"main"` and bypassing Plane 1 authorization and caching.
2. **Agent Tool Delivery & Harness Scaling Bottlenecks:**
   - Connector responses are destructively truncated at `24 KiB` with zero recovery, while Core actions return unbounded payloads until `sdk/client.py` hard-refuses `> 4 MiB` with `precondition_failed`.
   - Connector **error** payloads (`connectors/ingress.py`) lack `untrusted_external` framing; `VERSION_CONFLICT` is misclassified as `retryable=True` (inducing `_ToolRepeatGuard` loops); `sdk/client.py` maps HTTP `503` to `("paused", True)` vs. `errors.py` `PAUSED: False`.
   - `agent/state_dir.py` dumps every `connector.<name>.<tool>` linearly into Layer 1 system markdown (`O(N x M)` prompt bloat & KV-cache invalidation), and `connector.list(detail=true)` lacks `name`/`limit`/`cursor` filtering.
   - `agent/runner.py` stacks fragmented shutdown timeouts without a shared 2-phase monotonic deadline and swallows `release()` exceptions without reporting `cleanup_incomplete`.

---

## 2. Target Architectural Contracts

### 2.1 Composable 3-Channel Connector SPI (`foundation/contracts/connector.py`)
Preserve `external/`'s strict **zero-secret, zero-raw-network, stateless** boundary (never import `mcp` SDK, `httpx`, or `standardwebhooks` into `external/`). Decompose monolithic `ConnectorAdapter` into three composable channel Protocols under one `connectors` row (one IAM scope `connector:<name>`, one `call_policy_json`, one secret scope, one outbox namespace):

- **`OutboundDriver`** (`mcp`, `http_json`): `config_schema()`, `health_check()`, `list_actions()`, `invoke(..., session_ctx) -> tuple[InvokeOutcome, str | None]`, `reconcile()`.
- **`InboundDriver`** (`webhook`, `mcp_sse`, `sse_generic`): `mode: Literal["webhook", "stream"]`, `parse_webhook(cfg, raw, *, webhook_auth)` or `prepare_stream(...)` / `parse_stream_event(...)`.
- **`ViewDriver`** (`http_view`, `mcp_resource_view`): `list_views(cfg)`, `fetch_view(cfg, view_id, params, *, http, auth)` with per-view `auth_mode: Literal["shared", "none"] = "shared"`.
- **Manifest `v2` (Backward-Compatible with `v1`):** `config_json` accepts `{"channels": {"outbound": ..., "inbound": ..., "views": ...}}` and auto-desugars `v1` configs.
- **Starter Presets Scope (`external/connectors/`):** Ship **only** the generic protocol presets (`mcp`, `http_webhook`) plus **one** unified `v2` **`github`** preset composing `outbound: mcp` (`api.githubcopilot.com/mcp/`), `inbound: webhook` (`github_sha256`, `event_type_header: "x-github-event"`), and `views: http_view` (GitHub REST tables). Keep external preset surface strictly minimal and extensible via Tier-B drop-in manifests.

### 2.2 MCP & HTTP Driver Fixes + Pooled `ConnectorHttpPool`
- **MCP (`external/drivers/mcp/`, consolidated to 3 files):**
  - Paginate `tools/list` via `nextCursor` (cap `MAX_MCP_TOOL_PAGES = 20`, cycle guard).
  - Filter `list_actions()` to `t["name"] in config.pinned_tool_hashes` before `verify_mcp_pin()` so subset-pinned servers never crash.
  - Cache `Mcp-Session-Id` in Plane 1 per-connector runtime pool (renegotiate once on HTTP `404`), replace per-call `tools/list` with `pin_verify_ttl_seconds: int = 300` (`0` = every call, invalidated immediately on `notifications/tools/list_changed` or Board sync), read `accepts_idempotency_key` from persisted `cached_actions_json`, and inspect `structuredContent` + JSON `content[0].text` in reconcile.
- **HTTP (`external/drivers/http_webhook/`):**
  - Support `GET | POST | PUT | PATCH | DELETE` (`json_body` on `POST|PUT|PATCH`), RFC 3986 path-parameter interpolation rejecting `/`, `\`, `..`, `%2f`, null bytes, and empty segments.
  - Support zero-dependency O(N) dot-path view projection (`root_path`, `fields`, `max_rows = 200`) and wrap JSON arrays as `{"items": parsed}`.
  - Replace hardcoded `x-github-event` with `event_type_header` + `event_type_json_path`, evaluating explicit header **before** generic `payload.get("type")`.
- **Plane 1 `SsrfPooledTransport` (`company/connectors/transport.py`):**
  - Wrap `httpcore.AsyncConnectionPool(network_backend=SsrfPinningNetworkBackend(policy, resolver), max_connections=20, max_keepalive_connections=10, keepalive_expiry=30.0)` inside `SsrfPooledTransport(httpx.AsyncBaseTransport)` (declaring `httpcore>=1.0,<2` explicitly in `pyproject.toml`), preserving DNS pinning + TLS SNI + X.509 verification + Keep-Alive reuse.
  - Set **`trust_env=False`** unconditionally on every `httpx.AsyncClient`.
  - Isolate long-lived `stream_sse` onto a dedicated transport, evict and close pools immediately on `patch_connector` / `delete_connector`, and enforce per-connector `max_concurrency = 8`, `rate_limit_rpm = 120`, 3-state circuit breaker (`closed -> open -> half_open`), and `outbox.py` **Pace Caps** (`max_per_window`, `max_open_pending`).

### 2.3 Plane 1 `AppViewRegistry` (Deletes `apps/client/src/connectors/repoWidgets.ts`)
- Parse `/repo/company/widgets/*.json` strictly on Plane 1 from `cfg.repo.default_branch` (fixing hardcoded `"main"`), validating `CompanyWidgetManifest` (`version`, `id`, `title`, `refresh_seconds` clamped `5..3600`, `blocks`, graceful `parse_error`).
- Permit strictly three block sources: `connector_view` (IAM-checked via `PolicyService` + `BoundedViewCache`), `repo_file` (bounded read, auto-wrapping JSON arrays), and allowlisted `core_metric` (`scorecard`, `budget_status`, `work_summary`, `readiness_summary`).
- Serve unified `GET /v1/admin/views` and `GET /v1/admin/views/{id}/render` plus agent read action.

### 2.4 Non-Refusing `:8000` Delivery Budget, `artifacts` (`#21`), 4-Way `retry_class` & Harness Upgrades
- **New Core Table `#21: artifacts`:**
  `(artifact_id, work_id FK, shift_id FK, kind IN ('repo_commit', 'repo_file', 'external_ref', 'blob', 'report', 'delivery_spill'), title, uri, sha256, media_type, byte_size, metadata_json, created_by, created_at_ns)` with content-addressed blobs under `<data_dir>/artifacts/<sha256[:2]>/<sha256>` (16 MiB per-file cap + company quota + TTL sweep for `delivery_spill`).
- **Delivery Budget (`32 KiB` default, never refuses):** Oversized Core or connector responses scrub and spill into `artifacts(kind='delivery_spill')` and return inline `{summary, delivery: {budget_bytes, complete_bytes, artifact_id, overflow_recovery: "retained" | "committed", next: "sd call artifact.read --json '{...}'"}}`. Mutating actions (`descriptor.mutating == True`) MUST return `overflow_recovery = "committed"` so agents never re-invoke committed writes. Oversized error envelopes pack `details` smallest-first with `omitted_details`.
- **4-Way `retry_class` & Teaching Refusals (`foundation/errors.py`):** Add `retry_class: Literal["same_call", "change_first", "never", "unknown_outcome"]` (`retryable == (retry_class == "same_call")`) + structured `recovery` actions:
  - `VERSION_CONFLICT -> change_first`, `OUTCOME_UNKNOWN -> unknown_outcome`, `RATE_LIMITED -> same_call`, `PAUSED | POLICY_DENIED | NOT_FOUND | SHIFT_FENCED -> never`.
  - Unify `sdk/client.py` HTTP fallback table with `errors.py` (fixing `503 -> ("paused", "never")`).
  - Emit concise 1-sentence Teaching Refusals on `ValidationFailedError` (field path, violated rule, expected format; never echoing caller secret values).
- **Top-Level Untrusted Provenance Envelope:** Stamp `meta.provenance = {"trust": "untrusted_external", "source": "connector:<name>"}` on **both success and error** responses from external connectors.
- **`O(1)` Layer 1 Prompt & Paginated Discovery:** Replace flat `actions_csv` in `agent/state_dir.py` with Core categories + per-connector counts (`connector.<name>.* (N actions)`), add `name`, `limit`, `cursor` filtering to `connector.list(detail=true)`, and append dynamically discovered schemas strictly at turn tail (**Append-Only Deferred Context**).
- **2-Phase Monotonic Deadline & Anchored Compression:** Add `foundation/deadline.py` (`Deadline(work_s, finalize_s)` using `time.monotonic()` with idempotent `begin_finalize()`) shared across cancel, `_git_push`, drain, and `release()`; expose `cleanup_incomplete: bool` on `ShiftExecutionResult`; reconcile orphaned containers via `(sourdough.instance_id, sourdough.run_token, sourdough.agent_id)` labels inside `SandboxRuntime` + `CompanyLoop` (preserving Tier 1 DIP). Upgrade `context_vm.py` rollover summaries to 4 fixed sections (`Intent`, `Artifact & File Trail`, `Decisions & Constraints`, `Next Steps`).

---

## 3. Acceptance Oracles

1. **Unified GitHub Connector:** One `github` connector instance executes pinned MCP actions, receives signed `x-github-event` webhooks (`202 Accepted`), and serves REST table views.
2. **Loopback TLS + SSRF Pooling:** Deterministic HTTPS loopback test proves `SsrfPooledTransport` enforces X.509/SNI verification, TCP Keep-Alive reuse, DNS-rebinding rejection, and `HTTP_PROXY` immunity (`trust_env=False`).
3. **Delivery Budget & `OverflowRecovery`:** `> 32 KiB` and `> 4 MiB` Core/connector responses spill cleanly into `artifacts` and page via `artifact.read` with zero hard refusal; mutating action overflow returns `overflow_recovery="committed"`.
4. **O(1) Prompt & Untrusted Errors:** Layer 1 prompt byte size stays constant across 1 -> 50 connectors; failed connector calls carry top-level `meta.provenance.trust == "untrusted_external"`.
5. **Cleanup Durability:** Simulated `release()` failure sets `cleanup_incomplete=True` and restarts reconcile orphaned containers strictly matching `(instance_id, run_token)`.

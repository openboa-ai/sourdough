# Connector OS, Presets, OAuth 2.1, Inbound Streams & Company Widgets Specification

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Connector Design](../connector-design.md) · [Client Design](../client-design.md) · [Core OS Design](../core-os-design.md) · [Code Standards](../code-standards.md)

---

## 1. Intent & Scope

This specification defines the end-to-end connector platform, usage-authority governance, local inbound streaming, and company-owned declarative custom widget capabilities for Sourdough (`REQ-CONN-01`..`REQ-CONN-07`), keeping Core OS (`src/sourdough/`) strictly domain-neutral while enabling autonomous organizations to integrate external services safely and build their own custom observability surfaces inside `/repo/company/`:

- **`REQ-CONN-01` (Prebuilt Connector Presets & Write-Only Secret Admin API):** Introduce Tier-0 `ConnectorPresetManifest` metadata shipping 4 prebuilt presets (`github`, `nautilus_trader`, `mcp`, `http_webhook`) on top of Sourdough's lean protocol drivers, paired with write-only `/v1/admin/secrets/{key}` routes and `has_secret()` presence projection on `ConnectorSummaryDto`.
- **`REQ-CONN-02` (Complete OAuth 2.1 PKCE Lifecycle & Pre-Dispatch Refresh):** Fix end-to-end OAuth 2.1 with instance-aware `oauth_config(config)`, RFC 9728 `WWW-Authenticate` `resource_metadata` discovery, RFC 8707 `resource` parameter, async code-to-token exchange, single-writer pre-dispatch token refresh (`company/connectors/oauth_tokens.py`), JSON `access_token`-only header injection (preventing `refresh_token` leakage), and Board SPA `/oauth/callback` handoff.
- **`REQ-CONN-03` (Streamable HTTP Remote MCP, 2-Step Pin Approval, Restart Hydration & OS `action_policies`):** Upgrade `McpConnectorAdapter` to Streamable HTTP (`initialize`, `Mcp-Protocol-Version`, `Mcp-Session-Id`, JSON/SSE parsing), persist approved tool specs in `connectors.cached_actions_json` (Alembic migration `0006`), add 2-step preview/approve pin sync, and enforce OS-owned `ConnectorCallPolicyConfig.action_policies` fail-closed over untrusted upstream `readOnlyHint`.
- **`REQ-CONN-04` (`HttpWebhookAdapter` Views, Verified Challenge, Bidirectional Kill Switch & MCP SSE Inbound Stream):** Add declarative `views` + `list_views(config)` threading everywhere, verified `200 OK` `url_verification` challenge response, inbound `PauseGuard` enforcement, and `inbound_mode="stream"` (`ConnectorStreamManager`) supporting outbound-initiated MCP Streamable HTTP SSE (`Last-Event-ID`).
- **`REQ-CONN-05` (Boundary/Grant Authority Separation, 3-Layer Sandbox/Live Finance Isolation & Protected Git Paths):** Separate operational `boundary` ceilings (`connector.*`) from default `grant` policies (`connector.list`) to eliminate `boundary_not_allowed` deadlocks without granting wildcard connector access; enforce 3-layer isolation blocking non-`live` connector activity from Corporate `Finance` (`Ledger`); and enforce `.sourdough/protected_paths.json` Board-only merge guards in `PublishCoordinator` and `LocalGitRepoStore`.
- **`REQ-CONN-06` (Board Client `Apps` Multi-View `WidgetGridRenderer`, `/repo/company/widgets/*.json` & Connect/Permissions UX):** Lift single-view (`views[0]`) limits, fix table `columns[].key` and union-aligned multi-series Yogurt `<Chart seriesList={...} />` (`0%` anchored), render agent-authored `/repo/company/widgets/*.json` inside the existing `Apps` sidebar group (preserving 7 workspace categories), and ship typed Preset Connect, MCP Pin Preview/Approve, OAuth 2.1, local `call_policy`, and one-click Effective Employee Access Grant/Revoke controls.
- **`REQ-CONN-07` (Autonomy Loop Blockers & Founding Template Parity):** Fix the `work.record_outcome` Layer-1 prompt parameter mismatch (`verdict`/`summary`), add a monotonic `audit_denied` cursor to Memory Consolidation so idle `$0` skips remain intact, and synchronize `FoundingWizard.tsx` with `templates/founding/team.yaml`.

---

## 2. Authoritative Boundaries & Contracts

### 2.1 Prebuilt Connector Presets & Write-Only Secrets (`REQ-CONN-01`)
- Tier 0 (`src/sourdough/foundation/contracts/connector.py`) MUST define frozen dataclasses `CredentialFieldSpec`, `PermissionPresetSpec`, and `ConnectorPresetManifest`, and update `ConnectorAdapter.oauth_config(self, config: BaseModel | None = None)` and `ConnectorAdapter.list_views(self, config: BaseModel | None = None)`.
- `src/sourdough/external/presets.py` (`<= 300 LOC`, zero raw network imports) MUST expose `discover_connector_presets()` shipping 4 presets: `github`, `nautilus_trader`, `mcp`, and `http_webhook`.
- `GET /v1/admin/connectors/catalog` MUST return `adapters` and `presets`.
- `:8080` Admin Ingress MUST expose write-only `PUT /v1/admin/secrets/{key:str}` and `DELETE /v1/admin/secrets/{key:str}`:
  - Responses and `audit_log` entries MUST NEVER echo secret values.
  - `PUT` MUST reject ephemeral `EnvSecretStore` writes with `PreconditionFailedError` unless `allow_ephemeral=true` is explicitly passed.
- `ConnectorSummaryDto` MUST project `secret_present: bool`, `webhook_secret_present: bool`, `stream_status: str | None`, and `actions: tuple[str, ...]` using `SecretStore.has_secret()` without enumerating unrelated secrets.

### 2.2 OAuth 2.1 PKCE & Pre-Dispatch Refresh (`REQ-CONN-02`)
- `SecretStoreAuthContext.apply_outbound_headers()` MUST parse JSON OAuth token envelopes (`{"access_token": "...", ...}`) and inject ONLY `access_token` into `Authorization: Bearer ...`, ensuring `refresh_token` can never leave Plane 1.
- `src/sourdough/company/connectors/oauth_tokens.py` MUST perform async pre-dispatch token refresh under a per-`secret_ref` `asyncio.Lock` via `PinnedSsrfHttpClient` before synchronous adapter header injection whenever `expires_at_ns` is within 60 seconds of expiry.
- `ConnectorOAuthService` MUST support per-instance `oauth_config(config)`, RFC 9728 `401 WWW-Authenticate` `resource_metadata` discovery (honoring both path-suffixed and origin-root URLs), RFC 8707 `resource`, PKCE S256, and async authorization-code exchange storing the structured token envelope in `SecretStore`.
- Browser redirects MUST land on the Board SPA `/oauth/callback` path (exempt from `/v1/*` Bearer auth), which submits `{code, state}` over authenticated `POST /v1/admin/connectors/{name}/oauth/callback`.

### 2.3 Streamable HTTP MCP, Persistence & OS Risk Policies (`REQ-CONN-03`)
- Alembic migration `0006_connector_actions_and_stream.py` (reversible) MUST add `cached_actions_json TEXT NOT NULL DEFAULT '[]'` to `connectors` and allow `inbound_mode IN ('none', 'webhook', 'transport', 'stream')`.
- `McpConnectorAdapter` MUST implement Streamable HTTP (`Accept: application/json, text/event-stream`, `Mcp-Protocol-Version: 2025-06-18`, `initialize` -> `notifications/initialized`, `Mcp-Session-Id` reuse, JSON and SSE frame parsing) while staying within `ADAPTER_MAX_LOC <= 300` (splitting pure protocol helpers into `external/mcp_protocol.py` as needed).
- `POST /v1/admin/connectors/{name}/sync` MUST support `preview=true` (returns discovered tools & SHA-256 digests without mutating state) and `approve=true` (atomically updates `pinned_tool_hashes` in `config_json` and persists `ConnectorActionSpec` records in `cached_actions_json`).
- On server boot/restart, `ConnectorService` MUST hydrate actions from `cached_actions_json` with zero upstream network calls; `invoke()` MUST enforce pinned hashes without issuing redundant `tools/list` calls when the tool is pinned.
- `ConnectorCallPolicyConfig` MUST support `action_policies: dict[str, ActionPolicyOverride]`. `is_read_only_action()` MUST evaluate OS `action_policies` first and fail closed (`read_only=False`, outbox required) for external MCP tools lacking an explicit OS read-only override, never trusting upstream `readOnlyHint` alone.

### 2.4 Views, Verified Challenge, Bidirectional Kill Switch & MCP SSE Stream (`REQ-CONN-04`)
- `HttpWebhookConfig` MUST support declarative `views: dict[str, HttpViewConfig]` (`title`, `layout`, `url`, `ttl_seconds`) and optional OAuth config fields. `HttpWebhookAdapter.list_views(config)` and `fetch_view()` MUST expose and fetch those views through `PinnedSsrfHttpClient`.
- `list_views(config)` MUST receive the connector instance's validated config across `catalog.py`, `service.py`, `admin/handler.py`, and `ingress.py`.
- Verified `url_verification` webhook payloads MUST populate `WebhookDispatchResult.challenge_response` so `:8080 POST /v1/webhooks/{name}` returns HTTP `200 OK {"challenge": "..."}` ONLY after signature verification succeeds.
- `PauseGuard.is_paused(connector_name=rec.name)` MUST fail closed on inbound webhooks (`503 paused`) and pause/halt active inbound streams.
- `ConnectorStreamManager` (`company/connectors/stream_runner.py`) MUST supervise active `inbound_mode="stream"` connectors for MCP Streamable HTTP SSE (`Mcp-Protocol-Version`, `Mcp-Session-Id`, `Last-Event-ID` cursor) and dispatch server-initiated JSON-RPC notifications through `publish_normalized_inbound_event()`.
- All inbound events (webhook or stream) MUST carry `trust="untrusted_external"` and `"environment": rec.environment` and MUST NOT directly create or assign `WorkItem` records.

### 2.5 Permissions, 3-Layer Finance Isolation & Protected Paths (`REQ-CONN-05`)
- Operational founding templates (`templates/founding/team.yaml` and `FoundingWizard.tsx`) MUST decouple `boundary` policies (allowing `connector.*` as ceiling) from default `grant` policies (allowing only `connector.list` until Board grants a specific `resource_scope="connector:<name>"`), keeping `founding-finance-boundary` least-privilege.
- **3-Layer Sandbox/Test vs. Live Corporate Finance Isolation:**
  1. `ingress.py` MUST stamp `"environment": rec.environment` onto every inbound event payload and re-namespace non-`live` `financial.settled` events to `sandbox_settlement` so `finance`'s `connector.*.financial.settled` subscription never wakes on paper/sandbox activity.
  2. `LedgerService.post_manual_transaction()` (invoked by `ledger.post`) and `LedgerService.post_external_settlement()` MUST inspect `outbox_id`, `source_ref` (`<connector>:*`), and `idempotency_key` (`ext:<connector>:*`) inside the write UoW and fail closed with `PolicyDeniedError` (`non_live_connector_ledger_denied`) whenever a referenced connector has `environment != "live"`.
  3. Corporate `Finance` views continue to reflect exclusively verified `usage_records` and `live` settlements.
- **Protected Git Paths:** `runtime/repos/pre_receive.py` MUST expose pure `matches_protected_paths(changed_files, globs)`. `PublishCoordinator._validate_merge_preconditions()` and `LocalGitRepoStore.publish_change()` MUST read `.sourdough/protected_paths.json` from `main` (failing closed on malformed JSON) and reject non-Board `mode="merge"` calls (`403 PolicyDeniedError`) touching default protected paths (`CHARTER.md`, `.sourdough/checks.json`, `.sourdough/protected_paths.json`) or configured `board_only_merge` globs, while still permitting `mode="propose"` for Board review.

### 2.6 Board Client Widgets, Multi-View & Connect/Permissions UX (`REQ-CONN-06`)
- `BoundedViewCache.get_or_fetch()` MUST raise `ExternalTransportError` (HTTP `504` on timeout, `502` on upstream failure) instead of `409 PreconditionFailedError` when no stale entry exists.
- `ViewBlockRenderer.tsx` + `WidgetGridRenderer.tsx` MUST:
  - Render all declared views on a connected app (removing the `views[0]` single-view limit).
  - Resolve table columns using `c.id ?? c.key` so `label` renders properly.
  - Normalize `ADR-28` multi-series payloads (`{"series": [{"name", "points": [[x, y], ...]}]}`) onto a shared union X-axis with `null`-padding and pass `seriesList` directly to `@openboa/yogurt` `<Chart />` (`0%`-anchored cumulative curves).
  - Support `markdown` and `progress` declarative blocks alongside `metrics`, `table`, `series`, and `json` using `@openboa/yogurt` components exclusively (zero raw JS evaluation, zero new Core DB tables).
- `snapshotStore.tsx` and `AppShell.tsx` MUST discover `/repo/company/widgets/*.json` from `repoFiles` (auto-refreshed on `company.published` SSE) and list them inside the existing `<SidebarGroup label="Apps">` (preserving the 7 `VIEW_LABELS` workspace categories).
- `ExternalAppWorkspace.tsx` MUST display both Connected Apps (multi-view grid, stream status, secret presence, Effective Employee Access Grant/Revoke matrix intersecting `grant ∩ boundary - deny`, Pause/Resume) and Company Repo Widgets (`connector_view` + `repo_file` bindings).
- `AppConnectPage.tsx` and `AppSettingsPage.tsx` MUST support Prebuilt Preset selection, inline write-only secret storage (`PUT /v1/admin/secrets/{key}`), `allow_http`/`allow_private_ips` toggles, 2-step MCP Preview & Pin Approve, and OAuth 2.1 browser connect + `/oauth/callback` SPA completion.

### 2.7 Autonomy Loop Fixes & Founding Template Parity (`REQ-CONN-07`)
- `src/sourdough/agent/state_dir.py` MUST document `work.record_outcome` with exact `verdict` and `summary` parameters matching `WorkRecordOutcomeArgs`.
- `src/sourdough/agent/consolidation.py` and `src/sourdough/company/dispatch_consolidation.py` MUST persist and filter `audit_denied` feedback using a monotonic `audit_denied_ns` cursor so historical denials do not break `$0` idle consolidation skips.
- `apps/client/src/components/FoundingWizard.tsx` MUST match `templates/founding/team.yaml` policies, subscriptions, and timers (verified by deterministic parity tests).

---

## 3. Prohibited Behavior

- MUST NOT import `httpx`, `urllib`, or `socket` in `src/sourdough/external/`.
- MUST NOT exceed `STANDARD_MAX_LOC = 500` in `src/sourdough/` or `ADAPTER_MAX_LOC = 300` in `src/sourdough/external/` or `src/sourdough/runtime/`.
- MUST NOT return, log, or audit raw secret values or inject `refresh_token` into outbound `Authorization` headers.
- MUST NOT trust upstream MCP `readOnlyHint` to bypass outbox without explicit OS `action_policies`.
- MUST NOT allow `sandbox` or `test` connector events or references to post entries into Corporate `Ledger`.
- MUST NOT execute arbitrary JavaScript from `/repo/company/widgets/*.json` or add Core DB tables for connector views/widgets.
- MUST NOT expand the 7 Board Client sidebar workspace categories.

---

## 4. Verification & Acceptance Oracles

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-CONN-01` | Catalog returns 4 presets (`github`, `nautilus_trader`, `mcp`, `http_webhook`); write-only `PUT`/`DELETE /v1/admin/secrets/{key}` masks values in responses/audit, rejects ephemeral `EnvSecretStore` by default, and projects `secret_present`/`webhook_secret_present`. | `tests/unit/test_connector_wave1_presets_oauth.py`, `tests/unit/test_architecture.py` |
| `REQ-CONN-02` | Pre-dispatch async OAuth refresh executes once under contention; `auth.py` injects ONLY `access_token` (zero `refresh_token` on wire); RFC 9728 parses both path-suffixed & root `resource_metadata`; SPA `/oauth/callback` completes authenticated `POST` exchange. | `tests/unit/test_connector_wave1_presets_oauth.py` |
| `REQ-CONN-03` | Migration `0006` upgrades & downgrades cleanly; Streamable HTTP MCP handles `initialize`/`Mcp-Session-Id`/SSE, 2-step preview & pin-approve, restart hydration from `cached_actions_json` with upstream offline, rug-pull `SchemaDriftError`, and OS `action_policies` overriding `readOnlyHint`. | `tests/unit/test_connector_wave1_mcp_streams.py` |
| `REQ-CONN-04` | `HttpWebhookAdapter` serves `list_views(config)` & `fetch_view()`; verified `url_verification` returns `200 OK {"challenge"}`; `PauseGuard` halts inbound webhooks `503` & streams; MCP SSE loopback tests deliver `untrusted_external` + `environment` events to `EventTransport`. | `tests/unit/test_connector_wave1_mcp_streams.py` |
| `REQ-CONN-05` | Operational employee with `boundary` + scoped `grant` executes `sandbox` action while `live` & unscoped connectors fail closed; `sandbox` `financial.settled` never wakes `finance`; `ledger.post` referencing `sandbox` connector fails closed (`403`); two peers attempting mutual merge on `.sourdough/protected_paths.json` fail closed (`403`) while Board succeeds. | `tests/unit/test_connector_wave1_governance.py` |
| `REQ-CONN-06` | `view_cache.py` returns `502`/`504`; Vitest verifies multi-view `WidgetGridRenderer`, `/repo/company/widgets/*.json` discovery & render in `Apps`, `columns[].key` labels, union-aligned multi-series Yogurt `<Chart seriesList>` (`0%`), Preset Connect, MCP Pin Preview/Approve, OAuth callback, and Effective Employee Access Grant/Revoke; live browser 2× visual proof. | `apps/client/src/__tests__/externalWidgets.test.tsx`, `apps/client/src/__tests__/appWorkspaces.test.tsx` |
| `REQ-CONN-07` | `state_dir.py` cheat-sheet matches `WorkRecordOutcomeArgs` (`verdict`/`summary`); consolidation `audit_denied` cursor prevents repeat idle wakes; `FoundingWizard.tsx` matches `templates/founding/team.yaml`. | `tests/unit/test_connector_wave1_governance.py` |

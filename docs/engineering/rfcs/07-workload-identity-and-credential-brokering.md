# RFC 07: Plane 1 Workload Identity Provider (WIdP), IETF WAG & Per-Principal Credential Brokering

- **Status:** Proposed
- **Target Schema Impact:** **0 new Core tables** (22 Core tables preserved). Alembic `0013_workload_identity_and_auth_kinds` alters `agents` (`workload_sub`, `identity_claims_json`) and expands `connectors.auth_kind` CHECK constraint.
- **Owning Wiki Pages (on merge):** [External Connectors](../../extend/connectors.md), [Trust & Isolation](../../security/trust-and-isolation.md), [Governance & Policy](../../security/governance-and-policy.md), [Company Readiness](../../capabilities/company-readiness.md), [Control Plane API](../../reference/control-plane-api.md), [Schema & Config](../../reference/schema-and-config.md), [D-07](../decisions/D-07-zero-secret-connectors.md), new `D-15-workload-identity-and-wag.md`.

---

## 1. Purpose & Problem Statement

Sourdough's Plane 2 sandboxes hold zero raw external credentials (only short-lived `ShiftToken`s), yet Plane 1 currently authenticates outbound connectors using connector-wide shared secrets (`bearer` or single human `oauth2` tokens). This creates five structural risks:

1. **Shared Blast Radius & Missing Per-Employee Attribution:** Every employee invoking a connector shares the same upstream token, preventing external services from attributing actions or enforcing least privilege per employee.
2. **Missing Standard Autonomous Workload Federation:** Autonomous AI employees require a standard protocol to obtain short-lived, audience-bound, scope-limited tokens without long-lived static keys or refresh tokens—distinct from human-delegated OAuth 2.1 PKCE.
3. **Pre-WAG GitHub Credential Duplication:** Port 2 `GitHubRepoStore` (`runtime/repos/github.py`) and `ConnectorService` (`external/connectors/github/manifest.json`) both rely on static PATs or user OAuth tokens, and `github/manifest.json` views call `/user/repos` and `/issues`, which return `HTTP 403` under GitHub App Installation Access Tokens.
4. **Principal State Leakage in Plane 1 Caches:** `ConnectorService._sessions` (`service.py`) keys remote MCP sessions solely by `connector_name`, and `BoundedViewCache` (`view_cache.py`) keys cached views without caller identity—creating cross-principal session collision and read-through privilege leakage once per-principal tokens are introduced.
5. **Cross-Host Token Endpoint SSRF Friction:** `oauth_tokens.py` exchanges tokens through the connector's `PinnedSsrfHttpClient`, whose `allowed_hosts` covers API endpoints; remote authorization servers or enterprise IdPs on distinct hosts need an explicit, Board-validated `allowed_auth_hosts` allowlist rather than loosening API egress rules.

---

## 2. Target Architectural Contracts

### 2.1 Adopted Industry Standards & Cryptography Dependency

- **Protocols (Direct Standard Adoption):**
  - **IETF Workload Authorization Grant (WAG):** `draft-carleton-workload-authz-grant-02` with **RFC 7523** (`grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer`), **RFC 8414** (Authorization Server Metadata discovery), **RFC 8707** (`resource` indicators), **RFC 9728** (Protected Resource Metadata), and **MCP Authorization Workload Identity Federation (`SEP-1933`)**.
  - **Enterprise IdP & Human Delegation Separation:** **RFC 8693** Token Exchange (`urn:ietf:params:oauth:token-type:wag`) for enterprise IdP federation; existing **OAuth 2.1 PKCE** and companion **ID-JAG** (`draft-ietf-oauth-identity-assertion-authz-grant`, `typ: "oauth-id-jag+jwt"`) strictly for human-delegated flows, never conflated with autonomous WAG assertions.
  - **Cloud OIDC Federation:** OpenID Connect Discovery 1.0 (`typ: "JWT"`) for AWS STS `AssumeRoleWithWebIdentity` and GCP Workload Identity Pools.
  - **GitHub Non-Human Scoped Auth:** GitHub App Installation Access Tokens (`POST /app/installations/{installation_id}/access_tokens` with explicit `repositories` + `permissions`, 1h TTL).
- **Cryptography Library:** Adopt **`joserfc`** (strict RFC 7515 / 7517 / 7518 / 7519 / 8725 compliance) in `pyproject.toml`. Zero hand-rolled JWT/JWK cryptography.

### 2.2 Schema & Durable Identity Model (`0013_workload_identity_and_auth_kinds`)

- Core table count remains **22 tables** (`CORE_METADATA`).
- **`agents` table additions:**
  - `workload_sub TEXT UNIQUE` — immutable, opaque workload subject identifier (`wl_<uuidv7/base32>`) generated once at employee hire and **never reassigned or reused**, eliminating identity confusion if a human-readable `agent_id` slug is retired.
  - `identity_claims_json TEXT NOT NULL DEFAULT '{}'` — Board-approved optional non-secret claims (`roles`, `github_repositories`, `github_permissions`, `scopes`) attached to the employee's workload assertions and scoped token broker requests.
- **`connectors` table constraint update:**
  - Expand `ck_connectors_auth` to `auth_kind IN ('none', 'bearer', 'oauth2', 'wag_oauth', 'oidc_federation', 'scoped_token_broker')`.
- **Control Plane Service Workload Identity (`service_workload_sub`):**
  - Dedicated stable opaque subject (`wl_sys_<instance_fingerprint>`) persisted in `workload_identity` state for non-agent Plane 1 callers (`test_connector`, `sync`, SSE `stream`, background `reconcile_outbox`, and Board UI `fetch_view`), ensuring employee identities are never impersonated by control-plane maintenance tasks.

### 2.3 Plane 1 Workload Identity Provider (`foundation/workload_identity.py`)

Pure Tier 0 module (zero `httpx` or DB imports) using `joserfc` + injected `Clock`/`IdGenerator`/`SecretStore`:

- **Signing Key Ring (`ES256` / P-256):** Private signing keys live exclusively inside Port 4 `SecretStore` (key ring supporting active + retiring `kid` for zero-downtime rotation); Plane 2 sandboxes never receive signing keys or external tokens.
- **Strict JOSE `typ` & Token Separation (RFC 8725 / WAG §5.1):**
  - **WAG Assertion:** Header `{"alg": "ES256", "typ": "oauth-wag+jwt", "kid": "<kid>"}`. Required claims: `iss`, `sub` (`workload_sub`), `aud` (exact target AS issuer), `iat`, `exp` (configurable `60s..300s`, default `120s`), `jti` (unique per assertion). Optional claims: `scope`, `roles`, `tenant`, `aud_tenant`, `nickname` (display-only, max 64 chars, never used for authorization). **MUST NEVER** be reused for OIDC Cloud Federation or internal `ShiftToken`s.
  - **OIDC Cloud Federation Token:** Header `{"alg": "ES256", "typ": "JWT", "kid": "<kid>"}` with strict audience binding (`sts.amazonaws.com` or configured GCP pool audience).
- **Four Self-Hosted & Enterprise WIdP Trust Topologies (`RuntimeConfig.workload_identity`):**
  1. `direct_jwks_paste` *(default local/self-hosted, zero inbound ports)*: Export public JWK Set JSON via `GET /v1/admin/workload-identity/jwks` or CLI `sourdough widp export-jwks` for direct registration in the target authorization server.
  2. `static_jwks_export` *(zero inbound ports to `:8080`)*: Export deterministic static `/.well-known/openid-configuration` + `jwks.json` artifacts for upload to a static HTTPS host/bucket while `:8080` stays strictly private.
  3. `enterprise_idp_exchange`: Exchange Sourdough workload assertions at an enterprise IdP via RFC 8693 (`requested_token_type=urn:ietf:params:oauth:token-type:wag`).
  4. `direct_well_known`: Serve public unauthenticated `GET /.well-known/openid-configuration` and `GET /.well-known/jwks.json` directly on `:8080` behind a TLS reverse proxy when explicitly enabled.

### 2.4 Per-Principal Credential Broker & Shared `GitHubAppTokenBroker`

- **`WorkloadCredentialBroker` (`company/connectors/workload_broker.py`):**
  - In-memory RAM token cache keyed by `(connector_id, principal_sub, scope_hash)` with zero refresh tokens stored on disk, proactive expiry skew (`60s`), single-flight exchange deduplication, and **0ms eviction (`evict_principal(principal_sub)`)** invoked immediately on employee pause, policy revocation, or retirement.
  - Supports three workload-native auth kinds alongside legacy `bearer`/`oauth2`:
    - `wag_oauth`: Discovers AS metadata via RFC 9728 + RFC 8414 (including `workload_authorization_grant` support metadata), signs `typ: "oauth-wag+jwt"`, and exchanges via RFC 7523 `jwt-bearer` with RFC 8707 `resource` indicator.
    - `oidc_federation`: Signs `typ: "JWT"` OIDC assertion and exchanges for short-lived cloud credentials.
    - `scoped_token_broker`: Delegates to the shared **`GitHubAppTokenBroker`** for per-agent downscoped GitHub App Installation Access Tokens (`1h` TTL, explicit `repositories` + `permissions` intersected with connector `target_binding.resource_scopes` and employee `identity_claims_json`).
- **Shared `GitHubAppTokenBroker` (`foundation/workload_identity.py`):**
  - Lives in Tier 0 `foundation/` (taking an injected HTTP requester callback so neither `company/` nor `runtime/` cross-imports the other).
  - Reused identically by BOTH `ConnectorService` (`scoped_token_broker`) AND Port 2 `GitHubRepoStore` (`runtime/repos/github.py`), replacing static PATs with 1h downscoped installation tokens while preserving Plane 1 `audit_log` recording and Git commit author attribution.

### 2.5 Mandatory Plane 1 Partitioning, `allowed_auth_hosts`, GitHub Views & Readiness Pillar 3

1. **Session Partitioning (`company/connectors/service.py`):** Key `_sessions` by `(connector_name, principal_key)` (`agent:<workload_sub>` or `service:<service_workload_sub>`) and evict all sessions for a principal immediately on pause/retire.
2. **View Cache Partitioning (`company/connectors/view_cache.py`):** Key `BoundedViewCache._key()` by `(connector_name, principal_key_or_shared, view_id, params)` (using `"shared"` only for `auth_mode="none"` or connector-wide shared credentials, and caller `principal_key` for per-principal auth kinds) plus `invalidate_principal(principal_key)`.
3. **Explicit `allowed_auth_hosts` (`http_client.py`, `oauth_tokens.py`, `workload_broker.py`):** Add `allowed_auth_hosts: tuple[str, ...] = ()` to `ConnectorCallPolicyConfig` / `target_binding` so cross-host AS/IdP `/token` and metadata calls pass through a dedicated `PinnedSsrfHttpClient` pinned strictly to `allowed_auth_hosts` (never allowing arbitrary API egress to auth hosts, and never disabling SSRF protection).
4. **GitHub App-Compatible Views (`external/connectors/github/manifest.json`):** Replace user-only `/user/repos` and `/issues` views (which fail with `HTTP 403` on GitHub App Installation tokens) with installation/repository-scoped views (`/installation/repositories` and `/repos/{owner}/{repo}/issues`), and document `scoped_token_broker` / `wag_oauth` setup.
5. **Readiness Pillar 3 Credential Hygiene (`company/intelligence/readiness_checks.py`):** Add deterministic Pillar 3 check `connector_credential_hygiene` flagging active mutating or `ledger_authority="authoritative"` connectors still relying on shared static `bearer` or personal human `oauth2` tokens instead of per-principal workload credentials (`wag_oauth`, `oidc_federation`, `scoped_token_broker`).

---

## 3. Acceptance Oracles

1. **Strict RFC WAG Token Minting & Exchange:** `WorkloadIdentityProvider` signs `ES256` tokens verified cleanly via exported JWKS (`joserfc`), enforcing `typ="oauth-wag+jwt"` for WAG and `typ="JWT"` for OIDC, immutable `wl_*` `sub`, bounded `exp <= 300s`, and unique `jti`. Offline loopback AS confirms RFC 7523 `jwt-bearer` + RFC 8707 `resource` exchange per employee.
2. **Zero-Latency Revocation & Principal Isolation:** Two active employees calling the same `wag_oauth` MCP connector receive distinct `sub` assertions, distinct cached access tokens, isolated `Mcp-Session-Id` slots, and isolated `BoundedViewCache` entries. Retiring or pausing employee A immediately evicts employee A's cached tokens, MCP session, and view cache entries without disturbing employee B.
3. **Shared `GitHubAppTokenBroker`:** Both `ConnectorService` (`scoped_token_broker`) and Port 2 `GitHubRepoStore` mint RS256 App JWTs and exchange them for repository/permission-downscoped 1h installation tokens against a loopback GitHub twin, failing closed if an employee requests a repository outside `target_binding.resource_scopes`.
4. **Cross-Host `allowed_auth_hosts` SSRF Enforcement:** Token exchange to a distinct AS host succeeds when listed in `allowed_auth_hosts`, fails closed when unlisted, and API calls remain restricted solely to `allowed_hosts`.
5. **WIdP Topologies & Pillar 3 Hygiene:** `GET /v1/admin/workload-identity/jwks` and static JWKS export emit valid RFC 7517 JWK Sets; `direct_well_known` exposes `/.well-known/openid-configuration` and `/.well-known/jwks.json` only when explicitly enabled; Readiness Pillar 3 flags shared static `bearer` on active mutating/`authoritative` connectors.

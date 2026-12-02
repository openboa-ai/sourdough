# Board Client Architecture

Document Class: **Normative Presentation Architecture (v2)** · Conventions: RFC 2119 · [System Specification (`SPEC.md ADR-07`)](../SPEC.md#adr-07-headless-control-plane-api-first-presentation-tier-deferred) · [Board Client Index](README.md) · [Documentation Index](../README.md) · [Development Lifecycle](../engineering/lifecycle.md)

The **Board Client** (`apps/client/`) is an optional presentation tier over Plane 1 (`Control Plane`, `sourdough-server`). It renders authorized read projections and submits explicitly confirmed human governance commands (`POST /v1/commands`, `config.patch`). Autonomous company operations, shift execution, external reconciliation, and crash recovery MUST execute completely without the client installed or connected.

---

## 1. Ownership Boundaries

| Tier | Component | Authoritative Ownership | Prohibitions |
|---|---|---|---|
| **Presentation** | React 19 + `@openboa/yogurt` (`0.2.0-local.1`) + `@ui-sdk/react` (`0.1.0-beta.13`) | Active route, dynamic `DomainModule` mounting (`domainKey: "trading"`), local table sorting/filtering, `LinkState`, host-lock privacy shield, form drafts, inline `ControlledInlineConfirm` state, `CommandOutboxPanel` display | Zero direct `StateStore` access; zero raw secrets in renderer; zero client-side P&L or return computation; zero synthetic command receipts; zero right slide-over drawers (`Y.Sheet` prohibited); zero popup confirmation modals for routine governance |
| **Local Host Bridge** | `ClientWebBridge` (`sourdough client-web`, `src/sourdough/ipc/web_bridge.py`) | Loopback HTTP session auth (`sd_sess_<port>_<instance_id>`), strict `Host`/`Origin`/`Sec-Fetch-Site` pinning, local Control Plane transport framing, `/api/local/pending` (`0o600` `O_NOFOLLOW` `(company_id, principal_id)` write-ahead outbox + `403` stale-file quarantine) | MUST NOT mutate `StateStore` directly; MUST NOT mint a second `command_id` for an unresolved request; MUST NOT place tokens in URLs or `localStorage` |
| **Control Plane (Plane 1)** | `sourdough-server` (`src/sourdough/company/control_plane/`, `src/sourdough/runtime/gateway_http.py`) | Versioned Admin API (over authenticated HTTP/HTTPS or `<SOURDOUGH_DATA_DIR>/run/control.sock` local admin UDS), RBAC (`board_viewer` vs. `board_control`), `GET /v1/meta`, authorized read projections, `GET /v1/events` NDJSON stream, `POST /v1/commands`, `config.get`/`config.patch` (CAS + RFC 7396 + JSON Schema), and read-only `RepoStore` inspection | MUST NOT equate a UI click with an applied state transition; MUST NOT grant `board_control` solely from same-UID access; MUST NOT expose Trading routes or commands on core-only instances |
| **Core OS & Domain Owners** | `Single-Writer ACID Actor` (`company/`, `foundation/storage/core.sql`, `runtime/repos/`, `external/` `DomainPlugin`s) | **16 `STRICT` Core tables** (`principal`, `role`, `grant`, `pause`, `gateway_call`, `inbox`, `timer`, `event`, `subscription`, `channel`, `message`, `approval`, `artifact`, `journal`, `connector`, `domain_plugin`) + declarative domain packs + remote Git `RepoStore` `/desk` & `/workspace` | Zero client code imports; zero trading assumptions in Core Company OS; zero dependency on client state for admission, reconciliation, or crash recovery |

Per-click CLI subprocess invocation from the UI is prohibited; all reads and writes traverse versioned Control Plane APIs.

---

## 2. Host Bridge & Transport Security

When running locally via `ClientWebBridge` (`sourdough client-web`), the bridge connects exclusively to the target instance's explicitly configured Control Plane endpoint (`<SOURDOUGH_DATA_DIR>/run/control.sock` or configured HTTP/HTTPS ingress—zero ambient host socket paths, `ADR-02`):

- **Loopback Bind Only:** Listens strictly on `127.0.0.1:<ephemeral|port>` (never wildcard interfaces).
- **Strict `Host`, `Origin`, and `Sec-Fetch-Site` Pinning:** Fails closed (`403`) on host header mismatch or cross-origin/DNS-rebinding requests.
- **Port-Bound Session Cookie & CSP Nonce:** Issues an `HttpOnly; SameSite=Strict` cookie (`sd_sess_<port>_<instance_id>`) per bound instance and port, injects per-response CSP style nonces, and rejects URL query tokens and browser storage tokens.
- **`fetch()` NDJSON Streaming (Never `EventSource`):** Consumes `GET /v1/events` via `fetch()` `ReadableStream` so cookies, structured `401`/`403`/`503` failures, and `clearData()` synchronize deterministically.
- **Write-Ahead Pending Outbox (`/api/local/pending`):** Persists `LocalCommandIntent` (`0o600`, `O_CREAT | O_EXCL | O_NOFOLLOW`, `fsync(fd)`, `fsync(dir_fd)`) keyed strictly by `(company_id, principal_id)` so cold-start `Retry same ID` resubmits exact original preconditions and `403` quarantines stale foreign files.
- **Explicit Peer-Identity Collapse Boundary:** When proxying browser sessions over local UDS (`LOCAL_PEERCRED`/`SO_PEERCRED`), Control Plane classifies traffic as `bridge_session` and enforces enrolled `board_binding` + `role_assignment` RBAC plus inline human confirmation.

---

## 3. Modular Information Architecture & Phase 3 Surface Extensions

Navigation partitions the industry-neutral **Core Company OS** (`Approvals`, `Company`, `System`) from dynamically mounted **Business Domain Modules** (`apps/client/src/domains/registry.ts`, e.g., `domainKey: "trading"`), maintaining zero right slide-over drawers (`Y.Sheet` prohibited) and strictly 4 global header slots:

| Section | Routes | Core Purpose & Phase 3 Capabilities |
|---|---|---|
| **Bootstrap Gate** | `/bootstrap` | Initial Board owner binding (`register_owner`) on unbound instances. |
| **Approvals** | `/approvals`, `/approvals/:questionId` | Governance approval queue (`permission` JIT Grants and `board_approval`) paired with inline `ContextualApprovalCard`. |
| **Dynamic `Trading` Module** | `/` *(single module)*, `/trading/live`, `/trading/paper`, `/orders/:orderId`, `/trading/strategies` | Mounted exclusively when `"trading"` is active in `GET /v1/meta`; renders isolated `live` vs. `paper` desks, order lineage traces, and strategies. Core-only instances omit `Trading` navigation and redirect `/` -> `/agents`. |
| **`Company` (Core OS)** | `/agents`, `/agents/:agentId`, `/messages`, `/finance`, `/reports` | Agent activity graph/list, shift execution detail (`Inbox` runs, conversations, published `Artifact`s, handoffs, Phase 3 read-only `RepoStore` `/desk` & `/workspace` Explorer), 1:1 CEO thread + read-only channels, double-entry corporate ledger, and read-only CEO-delegated HR custody. |
| **`System` (Core OS)** | `/controls`, `/backups`, `/audit`, `/settings` | Whole-company `Pause` & scoped controls, verified checkpoints/custody hold, audit log & diagnostics (`/audit?tab=log\|evals\|daemon`), and Phase 3 schema-driven `SettingsView` consuming `config.get` (`json_schema`, `base_hash`, `env_overrides`, `backend_health`) and `config.patch` (`replace_paths`, `409 Conflict` refresh, zero raw secret display). |

### Global Shell Invariants
- **Strict 4-Slot Header (`<header className="sd-topbar">`):** (1) Brand + `SidebarTrigger`, (2) Conditional `Approvals (N)` pill when pending approvals exist, (3) Command Palette (`⌘K`), (4) Light/Dark theme toggle.
- **`SidebarFooter` Telemetry:** Displays principal role, active module badge, and connection `<Status>` navigating directly to `/audit?tab=daemon`.
- **Sub-Header Notices & `ControlledInlineConfirm`:** Disconnected stale `<Notice>`, active restriction `<Notice>`, and persistent `<CommandOutboxPanel />` render below the top bar. All mutating commands confirm inline via `ControlledInlineConfirm` contrasting **What changes** vs. **What stays untouched** and rejecting synthetic agent triggers (`details?.source === "agent"`).

---

## 4. Role Visibility, Data/Link State & Privacy Shield

Three failure/privacy states remain strictly disjoint:

1. **Transient Disconnect / Control Plane Restart (`ECONNREFUSED`, EOF, timeout, `503`):** Sets `link_state = "disconnected"`, `stale = true`, `controls_locked = true`, preserving verified `Data State` under a stale notice without calling `clearData()`. Reconnect re-fetches `GET /v1/meta` and refreshes projections.
2. **Authorization Loss (`401`/`403`) or Scope/Principal Switch:** Triggers immediate zero-grace `clearData()`, wiping cached projections, clearing protected DOM, resetting in-memory command state, and quarantining stale `403` pending outbox entries.
3. **Host Privacy Lock (`host_locked = true`):** Mounts an opaque full-viewport Privacy Shield (`data-agent-hidden`) over protected UI subtrees without mutating `data_as_of_ns`, `stale`, or `LinkState`; unlocking re-verifies `GET /v1/meta`.

Private `/desk` drafts NEVER leak into unauthorized Board projections; when remote read-only Desk inspection is enabled in Phase 3, access remains strictly gated by Plane 1 RBAC and `RepoStore` authorization.

---

## 5. Disposition of Superseded `apps/board/` v0
`apps/board/` (a minimal read-only Zig skeleton) is retained solely as a superseded historical artifact; `apps/client/` (`React 19` + `@openboa/yogurt` + `ClientWebBridge`) supersedes it completely while preserving its Data State vs. Link State, `clearData()`, and 8-variant `CommandLifecycle` invariants.

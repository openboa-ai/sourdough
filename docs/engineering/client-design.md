# Board Client UI, Always-On Desktop Host & `:8080` Observability (`client-design.md`)

Document Class: **Normative Presentation & Admin Readiness Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Agent Internal Architecture](agent-design.md) · [Agent Interface & Admin API](interface-design.md) · [External Connectors & Data Sources](connector-design.md) · [Implementation Architecture](implementation-architecture.md) · [Conventions](../conventions.md) · [Glossary](../glossary.md)

This specification locks **Phase 3 (`ADR-31`..`ADR-34`, `REQ-UI-01`..`10`)**, operationalizing the optional Board Client presentation tier (`ADR-07`, `ADR-25`) and the remaining `:8080` `admin_ingress` observability, steering, repository audit, and domain-neutral connector host contracts required for continuous unattended company operation.

---

## Design Review Status

All four Phase 3 architectural decisions (`ADR-31`..`ADR-34`) have been reviewed and accepted:

| ADR | Scope | Status |
|---|---|---|
| **`ADR-31`** | Living Org & Activity Home, Integrated CEO Briefing & Decision Feed, Company-Native Information Architecture (First-Class External `Apps`), Executive Plain-Language Copy, Strict Data-State vs. Link-State Separation & `@openboa/yogurt` Presentation Discipline | **ACCEPTED** |
| **`ADR-32`** | Attach-First Always-On Native Desktop Host (`apps/desktop/` via Zig Native SDK WebView Shell with Unified `hidden_inset_tall` `52pt` Titlebar) & Portable Web SPA (`apps/client/`), Strict Origin Pinning, CORS & Optional `SOURDOUGH_ADMIN_TOKEN` Bearer Auth | **ACCEPTED** |
| **`ADR-33`** | Real-Time `:8080` Observability & 3-Mode Operator Control (`AdminEventHub` Live SSE, `/repo` Audit & Rollback Routes, Structured Shift Transcript Inspection & `follow_up` / `interrupt_redirect` / `0ms Pause` Steer) | **ACCEPTED** |
| **`ADR-34`** | Flat `src/sourdough/external/` Connector Host Completion (Catalog JSON Schema, Universal Restart Hydration, Outbox `reconcile()`, Opaque Multi-Header & HMAC `AuthContext`, Shared `webhook_verify.py`) & Generic `ADR-28` UI Block Widgets | **ACCEPTED** |

---

## 1. Living Org & Activity Model, Integrated CEO Briefing Feed & Presentation IA (`ADR-31`)

### 1.1 Architectural Decision (`ADR-31`)
- **Objective:** Deliver a calm, native-feeling Board Client UI for supervising an autonomous AI company where the Chairman orients in under 3 seconds around live organizational activity and executive briefings—rather than a raw chat client or an admin KPI dashboard—while keeping internal employee execution, Git state, financial books, and external connector views transparently observable and strictly domain-neutral.
- **Forces & Rejected Alternatives:**
  - *Centering the home screen on chat bubbles or raw internal channels* turns executive supervision into continuous messaging and obscures how work actually flows across the autonomous organization.
  - *Stacking heavy KPI card grids, duplicated connection badges, and permanent multi-field creation forms on primary pages* crowds out real company activity and triggers visual fatigue.
  - *Exposing internal architecture terminology (`agent:ceo`, `0ms Pause`, `Port 5 SSE`, `Plane 1`, `CAS`, raw enum statuses) in executive prose* erodes clarity and forces Board users to decode implementation internals.
  - *Hiding internal employee channels, work dependencies, or Git workspaces behind opaque summaries* prevents auditing policy boundaries and financial integrity.
  - *Embedding domain-specific screens or business logic inside the Board Client* violates Core domain neutrality (`ADR-13`).
  - *Mixing Control Plane projections (`Data State`) with client connection/theme/draft preferences (`Link State`) or caching raw credentials in browser storage* causes stale authority displays and secret leakage.
- **Decision:** Structure `apps/client/` as a strictly decoupled **React 19 + `@openboa/yogurt` (`0.2.0`) + `@ui-sdk/react`** SPA built around a **Living Org & Activity Canvas**, an **Integrated CEO Briefing & Decision Feed**, **First-Class External `Apps`**, and **Executive Plain-Language Copy**:

1. **Primary Human Interaction Boundary (Living Org + Integrated Briefing/Decision Feed):**
   - The default landing workspace (`Company`) splits calmly between:
     - **Living Org & Workflow Hierarchy:** Orthogonal top-down reporting tree (`Board Chairman` → `Executive Lead` → autonomous specialist employees) with **3-tier semantic density scaling** (`1–4` expanded meso cards · `5–9` compact exception-pinned cards · `10+` health summary bar + inline chips, never shrinking fonts below `12px`), static directional handoff indicators with hover counterpart cross-highlighting, attached deliverable chips, and click-to-inspect `Employee Desk` slide-over `Sheet` (preserving private Desk opacity).
     - **Integrated Briefings, Inline Decisions & 3-Tier Activity Stream:** Pinned `.yg-decision-card` approval proposals at top (contrasting *What changes* vs. *What stays untouched* with balanced `Approve` / `Request changes` / `Discuss with CEO` actions), structured **Executive Briefing Cards** (not chat bubbles) with inline Chairman comment/directive inputs, and a noise-collapsed business milestone feed with expandable Shift trace drill-down.
   - An auto-collapsing **`Since Last Visit`** digest banner summarizes unread deltas and disappears cleanly when deltas are zero.
   - Consequential governance mutations (`Pause company`, `Approve live connector`, `Restore employee workspace`) route through consequence-verb confirmation dialogs contrasting *What changes* vs. *What stays untouched*, with technical IDs/hashes tucked inside `DisclosureRow`.
   - Long creation/registration flows (`Direct CEO`, `+ Connect app`, `+ New work`) open in slide-over `Sheet`s so primary workspaces remain calm and scannable.
2. **Company-Native Information Architecture & Unified `52px` Chrome:**

| Surface | Primary Purpose | Authoritative `:8080` Data Sources |
|---|---|---|
| **Unified `52px` Window Bar & Left Rail** | Single unified top plane aligned with macOS `hidden_inset_tall` traffic lights (`78px` leading safe inset in desktop WebView), `⌘K` Command Palette, quiet single `● Live` footer status popover (endpoint, freshness, manual refresh, `System` access), explicit `Pause` / `Resume` control, and Light/Dark toggle | `GET /v1/admin/status` · `GET /v1/admin/events/stream` · `POST/DELETE /v1/admin/pause` |
| **1. `Company` (Default Home)** | Day-0 Founding Wizard (when `agent_count == 0`), 1-line Company Verdict Strip, auto-collapsing `Since Last Visit` digest, **Living Org & Handoff Hierarchy** + `Employee Desk` `Sheet`, and **Integrated Decisions, CEO Briefings & Activity Milestones** | `POST /v1/admin/bootstrap` · `POST /v1/admin/agents/{id}/steer` · `POST /v1/admin/actions/call` · `GET /v1/admin/shifts*` · `GET /v1/admin/repos/*` |
| **2. `Briefings`** | Full-width editorial CEO Briefing & Decision feed (`All`, `Needs Decision`, `Resolved`) with inline Chairman directive replies, `New Directive` sheet, plus full-height read-only **`Team Channels`** observer (`#general`, `#finance`, opt-in Board post disclosure) | `POST /v1/admin/actions/call` (`collab.list_channels`, `collab.read`, `collab.post`, `work.list`, `work.update`) · `POST /v1/admin/agents/{id}/steer` |
| **3. `Work`** | Filterable Initiatives & Work Queue (`Needs Approval`, `Active`, `Completed`, `Schedules` with human-readable routine cadence), inline review actions, and `+ New work` slide-over `Sheet` | `POST /v1/admin/actions/call` (`work.list`, `work.create`, `work.update`, `timer.list`) |
| **4. `Apps` (First-Class External Views)** | Promotes every registered connector's declared `ADR-28` Read-Through views (`metrics`, `table`, `series`, `json`) directly into sidebar navigation with environment pills (`Sandbox` \| `Test` \| `Live`), explicit freshness/stale banners, inline outbox reconciliation, and `+ Connect app` catalog `Sheet` | `GET /v1/admin/connectors/catalog` · `/v1/admin/connectors*` · `GET /v1/connectors/{name}/views/{view_id}` · `POST /v1/admin/connectors/{name}/reconcile` |
| **5. `Finance`** | Editorial Hero Verdict Row (Operating Cash, Net Income, Variable AI Spend, Fixed Subscriptions) + right-aligned `tabular-nums` Trial Balance and Journal Entry tables with muted decimals and `Unavailable != 0` honesty | `POST /v1/admin/actions/call` (`ledger.accounts`, `ledger.report`, `ledger.transactions`, `usage.report`) |
| **6. `Repository`** | Full-height unified `/repo` file explorer, Markdown/code viewer, Commit History & inline unified diff viewer, and scoped `/repo/agents/<id>/` workspace restoration with consequence confirmation dialog | `GET /v1/admin/repos/*` · `POST /v1/admin/repos/agents/{agent_id}/rollback` |
| **Quiet `System` Surface** | Reachable from the sidebar footer status popover: CAS-protected `Settings` (`409 Conflict` reload), `Connected Apps` lifecycle (`Test`/`Sync`/`Remove` + Outbox), immutable `Audit Log`, and secret-free `Export` | `GET/PATCH /v1/admin/config` · `POST /v1/admin/export` · `POST /v1/admin/actions/call` (`audit.list`) |

3. **Data-State vs. Link-State Separation, Executive Copy & `@openboa/yogurt` Discipline:**
   - **Data State** (org roster, channels, work items, ledger, config, connector views) MUST reside exclusively in Control Plane projections fetched from `:8080` and invalidated/updated via coalesced SSE batches (`~200ms`); the client MUST NOT compute authoritative balances or persist company state locally.
   - **Link State** (selected server URL, optional appearance preference, sidebar collapse, local draft text, last-visit timestamp) lives strictly in the client presentation layer. Admin bearer tokens MUST be held in memory and MUST NEVER be written into `/repo`, logs, or URL parameters.
   - **Executive Plain-Language Copy:** Primary UI copy MUST use human executive language (`Executive Lead`, `Pause company`, `Needs approval`, `Live`, `Company settings`) rather than raw system IDs or architecture internals; raw IDs, revisions, SHAs, and cron strings reside inside collapsed `DisclosureRow` panels.
   - **Yogurt Composition:** `apps/client/` MUST compose UI surfaces natively from `@openboa/yogurt` (`0.2.0`) tokens, CSS `@layer` stylesheets, core components, and `@ui-sdk/react` primitives—with zero CSS gradients, zero drop shadows on static cards, zero hardcoded hex/rgb fallbacks in `var(--yg-...)`, and zero committed binary `.tgz` archives inside the text-only Git repository (`apps/client/vendor/*.tgz` gitignored with reproducible local `npm pack` documentation in `apps/client/README.md`).

- **Consequences & Trade-Offs:**
  - *Gained:* Aligns the default experience with an autonomous company operating system (live org flow + async executive briefings & decisions rather than chat or admin box grids); removes visual chrome duplication; elevates pluggable external views to first-class workspace surfaces; preserves strict Light/Dark and mobile parity.
  - *Accepted Trade-Off:* Direct internal channel posting and agent steering require one deliberate disclosure/confirmation step to keep observation calm and autonomous boundaries crisp.

---

## 2. Attach-First Native Desktop Host (`apps/desktop/`) & `:8080` Access Security (`ADR-32`)

### 2.1 Architectural Decision (`ADR-32`)
- **Objective:** Provide a lightweight, native desktop experience on top of the `@openboa/yogurt` React SPA without bundling Chromium/Electron overhead, while keeping the Sourdough Control Plane strictly independent (`Always-On`) across both local loopback and remote HTTPS deployments.
- **Forces & Rejected Alternatives:**
  - *Coupling Control Plane process start/stop to the desktop window lifecycle* violates unattended autonomy (`conventions.md §5.1`): closing the desktop window would halt active Shifts and scheduled timers.
  - *Restricting the client exclusively to `http://127.0.0.1:<port>`* prevents connecting the same desktop app to a Control Plane running on a remote VM or cloud cluster.
  - *Exposing `:8080` remotely without authentication or passing admin tokens via `?token=` SSE query strings* leaks credentials into reverse-proxy logs and browser histories.
  - *Maintaining a bespoke Objective-C/Cocoa WebView shell from scratch* duplicates native windowing, asset bundling, and cross-platform packaging already provided by a lightweight Zig WebView host.
- **Decision:** Build `apps/desktop/` on the Apache-2.0 **Native SDK** (`vercel-labs/native`, Zig + WebView capability) hosting the compiled `apps/client/dist` bundle, paired with strict Attach-First connection validation, CORS, and optional `SOURDOUGH_ADMIN_TOKEN` authentication on `:8080`:

```mermaid
flowchart LR
  subgraph DESK["apps/desktop/ (Native SDK · Zig · capabilities=['webview'])"]
    WV["OS WebView (web_engine='system')\n• Production: zero://app -> ../client/dist (spa_fallback=true)\n• Dev HMR: http://127.0.0.1:5173 (NATIVE_SDK_FRONTEND_URL)\n• Window state persistence (restore_state=true)\n• External link navigation denied by default"]
  end

  subgraph CP["Independent 24/7 Control Plane (:8080 admin_ingress)"]
    CORS["CORS Middleware\nAllows zero://app, loopback, SOURDOUGH_CORS_ORIGINS"]
    AUTH["Optional Admin Bearer Guard\n• Local 127.0.0.1 & unset SOURDOUGH_ADMIN_TOKEN -> open\n• Set SOURDOUGH_ADMIN_TOKEN -> constant-time Bearer required\n  (exempts /healthz and HMAC-verified /v1/webhooks/*)"]
    SPA["Optional Static SPA Host (SOURDOUGH_CLIENT_DIST)\nServes built apps/client/dist for direct browser access"]
    ROUTES[":8080 Admin, SSE, View & Webhook Routes"]
    CORS --> AUTH --> ROUTES
    CORS --> SPA
  end

  WV -->|"HTTP (127.0.0.1 ONLY) or HTTPS (Remote)\n+ Authorization: Bearer (incl. Fetch SSE)"| CORS
```

1. **Attach-First Always-On Semantics:**
   - The Control Plane (`deploy/docker-compose.yml` or remote host) runs continuously as an independent service. Opening or closing `apps/desktop/` MUST NEVER start, kill, or pause the Control Plane unless the operator explicitly invokes `Operational Pause`.
   - When attached to an uninitialized Control Plane (`GET /v1/admin/status` reports `agent_count == 0`), `apps/client/` renders the **Day-0 Founding Wizard** (`CHARTER.md` editor, founding pair profile preview, optional `--start` kickoff toggle) backed by idempotent `POST /v1/admin/bootstrap`.
2. **Strict Connection Target & WebView Origin Pinning:**
   - `apps/desktop/app.zon` locks `capabilities = .{ "webview" }`, `web_engine = "system"`, `spa_fallback = true`, `restore_state = true`, `titlebar = "hidden_inset_tall"` (`52pt` unified macOS toolbar height with vertically centered native traffic lights), `navigation.allowed_origins = .{ "zero://app", "zero://inline", "http://127.0.0.1:5173" }`, and `external_links.action = "deny"`.
   - `apps/client/` connection validation MUST accept ONLY:
     - `http://127.0.0.1:<port>` (explicit loopback port `1..65535`), OR
     - `https://<host>[:<port>]` (TLS-protected remote instance).
     Plaintext non-loopback `http://` targets, userinfo (`@`), and control characters MUST fail closed with an actionable validation message.
3. **Optional `SOURDOUGH_ADMIN_TOKEN` Constant-Time Bearer Auth & CORS on `:8080`:**
   - When `SOURDOUGH_ADMIN_TOKEN` (or `SecretStore` key `admin_token`) is unset, `:8080` preserves zero-friction loopback access (`127.0.0.1`).
   - When `SOURDOUGH_ADMIN_TOKEN` is configured (mandatory for any non-loopback deployment), `:8080` MUST enforce `Authorization: Bearer <token>` via `hmac.compare_digest` on all `/v1/admin/*` and `/v1/connectors/*` routes, returning RFC 9457 `401 unauthorized` on missing/invalid tokens. `/healthz` (readiness probe) and `POST /v1/webhooks/{name}` (independently authenticated by raw-body HMAC signature verification) remain exempt from the Admin Bearer header.
   - `:8080` MUST configure explicit CORS headers for `zero://app`, `http://127.0.0.1:*`, `http://localhost:*`, and optional comma-separated `SOURDOUGH_CORS_ORIGINS`, permitting `Authorization`, `Content-Type`, `Last-Event-ID`, `Idempotency-Key`, and `X-Sourdough-Actor`.
   - `apps/client/` MUST consume `GET /v1/admin/events/stream` via streaming `fetch()` carrying `Authorization: Bearer` and `Last-Event-ID` headers (NEVER appending tokens to URL query parameters).
4. **Dual Delivery (Desktop Shell + Browser Parity):**
   - Setting `SOURDOUGH_CLIENT_DIST=/path/to/apps/client/dist` enables `:8080` to serve the identical built SPA with HTML5 history fallback (strictly excluding `/v1/*` and `/healthz`), guaranteeing full browser usability on any OS alongside the native `apps/desktop/` executable.

- **Consequences & Trade-Offs:**
  - *Gained:* Native desktop footprint without Electron bloat, macOS and Linux portability via system WebView, zero disruption to unattended 24/7 operation, and secure local-to-remote portability.
  - *Accepted Trade-Off:* Building `apps/desktop/` locally requires Node.js 24+ and the Zig toolchain (`@native-sdk/cli` / `zig`); Python CI on `ubuntu-24.04` remains decoupled and fast.

---

## 3. Real-Time `:8080` Observability, Repo Audit, Shift Transcripts & 3-Mode Steer (`ADR-33`)

### 3.1 Architectural Decision (`ADR-33`)
- **Objective:** Close the remaining `:8080` `admin_ingress` contract gaps from [interface-design.md §4.1](interface-design.md#41-8080-admin_ingress-api--strict-operator-cli-parity) so the Board Client observes live company state, inspects individual Shift execution transcripts and `/repo` history, and executes 3-Mode Operator Steer without polling loops or raw terminal streaming complexity.
- **Forces & Rejected Alternatives:**
  - *Creating one persistent `EventTransport` SQLite consumer row per connected browser tab* bloats `event_stream_offsets` and increases write contention on SQLite WAL.
  - *Streaming raw `acpx` terminal stdout token-by-token over WebSockets in Phase 3* introduces tight coupling to harness stdout internals, noisy unfiltered logs, and backpressure risks on Plane 1.
  - *Letting the UI read SQLite or `/data/repo.git` directly* violates `Single-Writer Control Plane` (`ADR-01`) and breaks remote HTTPS clients.
- **Decision:** Wire four cohesive, DIP-isolated `:8080` route families behind `foundation/contracts/proxy.py`:

| Route | Method | Request / Query | Response Contract & Semantics |
|---|---|---|---|
| `/v1/admin/events/stream` | `GET` | Header `Last-Event-ID` (optional) | Live `text/event-stream` powered by `AdminEventHub`: single durable `EventTransport.pull_consume(consumer_name="admin_sse_hub", topic_filter=">")` (multi-token wildcard per `foundation/topics.py`) feeding a bounded **500-event ring buffer** and non-blocking per-subscriber queues (`maxsize=128`, dropping oldest on slow clients so Plane 1 never stalls). Replays missed events after `Last-Event-ID`, emits scrubbed `AdminSseEvent` frames (`id`, `event`, `data`), and sends `: heartbeat\n\n` every **15 seconds**. |
| `/v1/admin/repos/files` | `GET` | `?ref=main&prefix=` | Lists unified `/repo` entries (`path`, `kind`, `size_bytes`) via `RepoStore.list_files()`. |
| `/v1/admin/repos/file` | `GET` | `?path=...&ref=main` | Reads one UTF-8 file via `RepoStore.read_file()`, enforcing a **256 KiB** response cap (`truncated: true` if exceeded; `422` on binary content; `404` if missing). |
| `/v1/admin/repos/log` | `GET` | `?ref=main&path=&limit=20` | Lists immutable commits (`sha`, `author_name`, `author_email`, `timestamp_ns`, `subject`) via `RepoStore.log()`. |
| `/v1/admin/repos/diff` | `GET` | `?base=...&head=...&path=` | Returns unified Git diff string via `RepoStore.diff()`, capped at **256 KiB** with `truncated` flag. |
| `/v1/admin/repos/agents/{agent_id}/rollback` | `POST` | `{"target_sha": str, "reason"?: str}` | Rolls back ONLY `/repo/agents/<agent_id>/` to `target_sha` via `RepoStore.rollback()`, records an immutable `audit_log` entry, and returns `{"agent_id", "commit_sha", "target_sha"}`. |
| `/v1/admin/shifts` | `GET` | `?agent_id=&limit=30` | Lists recent and active `shifts` (`shift_id`, `agent_id`, `status`, `error_code`, `started_at_ns`, `finished_at_ns`, `repo_before_sha`, `repo_after_sha`) via read-only `StateStore`. |
| `/v1/admin/shifts/{shift_id}/transcript` | `GET` | — | Returns structured execution inspection for one Shift combining: (1) Shift metadata, (2) scrubbed JSONL session entries from `JsonlSessionStore` (`<data_dir>/state/agents/<id>/sessions/`), (3) `audit_log` entries correlated by `shift_id`, and (4) `usage_records` token/cost summaries for that Shift. |
| `/v1/admin/agents/{agent_id}/steer` | `POST` | `{"mode": "follow_up" \| "interrupt_redirect", "message": str}` | Implements 3-Mode Operator Steer (`ADR-18`):<br>• `follow_up`: posts a priority-0 Board directive to the employee's inbox without interrupting an active Shift.<br>• `interrupt_redirect`: enqueues the priority-0 directive, revokes the active Shift's `ShiftToken` and signals cancellation to the running Shift (if any) so the employee resumes immediately on the new directive with a fresh `ShiftToken`, recording an `audit_log` entry.<br>*(Mode 3, `Emergency Pause`, remains `POST /v1/admin/pause`.)* |

- **Consequences & Trade-Offs:**
  - *Gained:* Real-time UI reactivity with zero SQLite write amplification per client; full `/repo` inspection and safe per-agent rollback; structured, auditable Shift transcripts and clean 3-mode steering over standard HTTP.
  - *Accepted Trade-Off:* Transcripts show structured turn/tool/audit records rather than character-by-character terminal token streaming; clients disconnected across more than 500 events perform a clean state refresh upon reconnect.

---

## 4. Flat `external/` Connector Host & Generic `ADR-28` UI Widgets (`ADR-34`)

### 4.1 Architectural Decision (`ADR-34`)
- **Objective:** Complete Sourdough's domain-neutral connector host and generic UI widgets so any future external connector—whether built into `src/sourdough/external/` or installed via `entry_points("sourdough.connectors")`—is automatically discoverable, configurable, reconcilable, and visualizable in the Board Client with zero Core or UI code changes.
- **Forces & Rejected Alternatives:**
  - *Adding a nested `src/sourdough/external/prebuilt/` hierarchy* duplicates Tier 1D's existing boundary when every first-party module directly under `src/sourdough/external/` is already prebuilt, AST-guarded (`company/` ⊥ `external/`, zero raw sockets, zero `SecretStore`, `<= 300` LOC), and discovered uniformly.
  - *Hardcoding `if rec.adapter_type != "http_webhook"` for restart action hydration* breaks every other adapter after Control Plane restarts until an operator manually triggers `/sync`.
  - *Limiting `AuthContext` strictly to `Authorization: Bearer`* forces adapters integrating multi-header API-key or HMAC-signed REST APIs to either break secret isolation or fail to integrate.
  - *Leaving `ConnectorAdapter.reconcile()` unwired on `:8080`* traps `outcome_unknown` outbox records without an operator recovery workflow.
- **Decision:** Standardize five domain-neutral host completions and one isolated client widget layer:

1. **Flat Tier 1D `src/sourdough/external/` Layout:**
   - All official built-in `ConnectorAdapter` modules reside flat under `src/sourdough/external/` (`http_webhook.py`, `mcp.py`, shared `webhook_verify.py`, and future service adapters added one file at a time), discovered by `registry.py` alongside third-party `entry_points("sourdough.connectors")`.
   - `src/sourdough/external/webhook_verify.py` extracts raw-body HMAC verification (`standard_webhooks`, `stripe_v1`, `github_sha256`, `hmac_sha256_header`, `<= 300s` replay window, multi-secret rotation ring) as a pure shared helper reused by `http_webhook.py` and all future adapters.
2. **Opaque Multi-Header & Request-Signing `AuthContext` (Zero DB Schema Churn, Zero Secret Leakage):**
   - Extend `AuthContext` (`foundation/contracts/connector.py`) and `SecretStoreAuthContext` (`company/connectors/auth.py`):
     - `apply_outbound_headers(headers, *, header_map: Mapping[str, str] | None = None) -> None`: preserves `Authorization: Bearer <token>` when `header_map` is `None`; when `header_map` is supplied, parses a JSON object secret inside Plane 1 and maps named fields directly into outbound HTTP headers without exposing raw secret strings to `external/`.
     - `sign_hmac_sha256(payload: bytes, *, secret_field: str | None = None) -> str`: computes lowercase hex HMAC-SHA256 opaquely inside Plane 1 so adapters needing signed requests remain 100% secret-less.
3. **Catalog Discovery, Universal Restart Hydration & Outbox `reconcile()`:**
   - `GET /v1/admin/connectors/catalog`: returns every installed adapter's `adapter_type`, `capabilities`, Pydantic `config_schema` (JSON Schema), `oauth_config`, and declared `views` (`view_id`, `title`, `layout`).
   - `GET /v1/admin/connectors`: includes declared `views` per registered connector alongside `environment` (`sandbox` | `test` | `live`) and `status`.
   - Universal restart hydration: `ConnectorService._hydrate_static_actions()` invokes an adapter's optional synchronous `static_actions(config)` method (removing the `http_webhook`-only check) and applies identically in `list_connector_descriptors()`, `resolve_connector_action()`, and `invoke_connector_action()`.
   - `POST /v1/admin/connectors/{name}/reconcile` (`{"idempotency_key": str}`): executes `ConnectorAdapter.reconcile()`, transitioning `outcome_unknown` outbox entries deterministically (`confirmed_succeeded`, `confirmed_failed`, `not_found`, `still_pending`, or RFC 9457 `409` on `unsupported`) and recording an `audit_log` entry.
4. **Isolated Generic External Widgets (`apps/client/src/external/`):**
   - Renders any registered connector's `GET /v1/connectors/{name}/views/{view_id}` response purely from the four neutral `ADR-28` block layouts (`metrics`, `table`, `series`, `json`), surfacing `cached_at_ns`, `stale` badges, `error_hint` notices, and an explicit `?refresh=true` action.
   - Renders connector registration forms dynamically from `GET /v1/admin/connectors/catalog` JSON Schema, prominently flagging `environment == "live"` connectors with an explicit Board governance confirmation step.

- **Consequences & Trade-Offs:**
  - *Gained:* Adding any future connector (deployment platform, SaaS API, or workload integration) requires writing one `<= 300`-LOC file under `src/sourdough/external/` with zero Core or Board Client UI edits.
  - *Accepted Trade-Off:* Adapters with non-static dynamically discovered schemas (such as Remote MCP) still require explicit `/sync` approval per `REQ-CEXT-01` schema pinning.

---

## 5. Normative Requirements (`REQ-UI-01`..`10`)

- `REQ-UI-01` (**Unattended Autonomy Parity**): Closing, restarting, or never launching `apps/client/` or `apps/desktop/` MUST NOT interrupt Control Plane orchestration, active Shifts, timers, or webhook processing.
- `REQ-UI-02` (**Executive-Centered Autonomy & Transparent Audit**): `apps/client/` MUST present the Executive (`ceo`) direct line and escalation/approval queue as the primary Board landing workspace while rendering internal channels, work dependencies, employee rosters, `/repo` trees, and General Ledger books transparently in read-only observability mode by default, gating non-Executive direct interventions behind explicit Board actions.
- `REQ-UI-03` (**Strict Origin Pinning & Remote Auth**): `apps/client/` and `apps/desktop/` MUST accept only `http://127.0.0.1:<port>` or `https://<host>[:<port>]` targets and MUST reject plaintext remote `http://` URLs. When `SOURDOUGH_ADMIN_TOKEN` is configured, `:8080` MUST enforce constant-time `Authorization: Bearer` validation on all admin and view endpoints (exempting `/healthz` and HMAC-verified `/v1/webhooks/*`), and the client MUST NEVER transmit tokens in URL query strings.
- `REQ-UI-04` (**Day-0 Idempotent Founding UX**): When attached to an uninitialized Control Plane (`agent_count == 0`), `apps/client/` MUST guide the Board through idempotent `POST /v1/admin/bootstrap` without duplicating agents, accounts, channels, or initial Git commits on retry.
- `REQ-UI-05` (**Live SSE Streaming & Reconnect**): `:8080 GET /v1/admin/events/stream` MUST tap Port 5 `EventTransport` via one single `AdminEventHub` consumer with a bounded ring buffer (`>= 200` events), `Last-Event-ID` replay, 15-second heartbeats, scrubbed payloads, and non-blocking drop semantics for slow subscribers.
- `REQ-UI-06` (**Repo Audit & Scoped Rollback**): `:8080` MUST expose read-only `/repo` file listing, bounded file reading, commit log, and diff endpoints over `RepoStore`, plus scoped `POST /v1/admin/repos/agents/{agent_id}/rollback` restricted strictly to `agents/<agent_id>/` and recorded in `audit_log`.
- `REQ-UI-07` (**Structured Shift Inspection & 3-Mode Steer**): `:8080` MUST expose Shift listing, structured per-Shift transcript inspection (`JsonlSessionStore` + `audit_log` + `usage_records`), and `POST /v1/admin/agents/{agent_id}/steer` supporting `follow_up` and `interrupt_redirect` alongside `POST /v1/admin/pause`.
- `REQ-UI-08` (**Domain-Neutral Connector Host Completion**): Plane 1 MUST expose `GET /v1/admin/connectors/catalog` and `POST /v1/admin/connectors/{name}/reconcile`, hydrate static actions across restarts for any adapter implementing `static_actions()`, keep `external/` secret-less via opaque `AuthContext` multi-header and HMAC signing methods, and share raw-body webhook verification via `external/webhook_verify.py`.
- `REQ-UI-09` (**Generic External View Rendering & CAS Settings**): `apps/client/src/external/` MUST render all four `ADR-28` layouts (`metrics`, `table`, `series`, `json`) including `stale-while-error` indicators with zero domain-specific code; `SettingsView` MUST consume `GET /v1/admin/config` (`json_schema`, `base_hash`, `env_overrides`, `backend_health`) and handle `409 Conflict` CAS retries cleanly on `PATCH /v1/admin/config`.
- `REQ-UI-10` (**Yogurt Craft & Native Desktop Packaging**): `apps/client/` MUST compose exclusively from `@openboa/yogurt` (`0.2.0`) and `@ui-sdk/react` primitives with zero gradients, zero static card shadows, zero literal color fallbacks, and zero committed binary `.tgz` packages; `apps/desktop/` MUST build cleanly via Native SDK (`app.zon` + Zig WebView) pinning navigation strictly to `zero://app` and local dev loopback.

---

## 6. Mandatory Boundary Review & Phased Verification Oracles

### 6.1 Boundary Review Checklist ([conventions.md §5](../conventions.md#5-mandatory-boundary-review-checklist))

| Boundary Invariant | Enforcement & Verification |
|---|---|
| **1. Unattended Autonomy** | Attach-First architecture (`ADR-32`): Control Plane runs as an independent service; closing `apps/desktop/` has zero effect on orchestrator loops, Shifts, timers, or webhooks. |
| **2. Plane & Isolation Integrity** | Plane 2 remains strictly on `:8000` (`sourdough_sandbox_internal`, `internal: true`) with zero reach to `:8080`, zero reach to `apps/client/`, and zero access to `SOURDOUGH_ADMIN_TOKEN`. |
| **3. Authorization & Fencing** | `:8080` Bearer guard protects remote admin routes; `interrupt_redirect` revokes active `ShiftToken` before starting the replacement Shift; `rollback` is scoped strictly to `agents/<agent_id>/`; `environment == "live"` connectors stay denied to employees by default. |
| **4. Strict DIP & Core Neutrality** | All new `:8080` routes route through `foundation/contracts/proxy.py` Protocols (`company/` ⊥ `runtime/proxy/` ⊥ `external/`); `test_architecture.py` enforces zero cross-tier imports and `<= 300`-LOC caps in `external/`; Core and `apps/client/` contain zero vertical domain code. |
| **5. Falsifiable Oracle** | Verified across three independent slices (`WP-P3.1`..`WP-P3.3`) using deterministic Python contract/flow suites, Vitest + TypeScript checks, live Light/Dark Desktop & Mobile browser screenshot inspections against a running `:8080` server, and a live `apps/desktop/` native binary build and launch. |

### 6.2 Implementation Slices (`WP-P3.1`..`WP-P3.3`)

1. **`WP-P3.1` (`:8080` Backend Readiness & Domain-Neutral Connector Host):**
   - Deliverables: CORS & optional `SOURDOUGH_ADMIN_TOKEN` guard, optional static SPA serving (`SOURDOUGH_CLIENT_DIST`), `AdminEventHub` SSE stream, `/v1/admin/repos/*` audit & rollback, `/v1/admin/shifts*` + transcript inspection, `/v1/admin/agents/{id}/steer`, opaque multi-header/HMAC `AuthContext`, `external/webhook_verify.py`, `GET /v1/admin/connectors/catalog`, universal `static_actions()` restart hydration, and `POST /v1/admin/connectors/{name}/reconcile`.
   - Oracle: `ruff`, `mypy --strict` (`linux` & `darwin`), `test_architecture.py`, unit/contract/flow `pytest` suites covering unauthorized `401`, authorized `200`, SSE replay & heartbeat, repo diff/rollback, Shift transcript + steer, catalog, restart hydration, and all 5 `reconcile()` outcomes.
2. **`WP-P3.2` (`apps/client/` React 19 + `@openboa/yogurt` `0.2.0` Board Client SPA):**
   - Deliverables: Connection manager, Day-0 Founding Wizard, 6 workspaces (`Overview` [Executive Desk] · `Channels` · `Work` · `Team & Repo` · `Finance` · `Connectors & Settings`), Shift Transcript Drawer, 3-Mode Steer UI, `/repo` Explorer, generic `apps/client/src/external/` Read-Through widgets, CAS `SettingsView`, `Cmd+K` palette, and Light/Dark toggle.
   - Oracle: `tsc --noEmit`, `vitest run`, `vite build`, and live browser visual QA across Light & Dark appearances at Desktop (`1440px`) and Mobile (`390px`) viewports connected to a running `:8080` Control Plane.
3. **`WP-P3.3` (`apps/desktop/` Native SDK Zig WebView Host):**
   - Deliverables: `apps/desktop/app.zon`, `apps/desktop/build.zig`, `apps/desktop/build.zig.zon`, `apps/desktop/src/main.zig`, and `apps/desktop/README.md` bundling `../client/dist` (`zero://app`) with strict origin pinning and native macOS/Linux WebView launch.
   - Oracle: `zig build test`, `zig build` (or `native check && native build`), and live native desktop launch attached to a running local Colima Sourdough `:8080` instance.

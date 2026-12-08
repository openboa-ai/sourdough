# Board Client & Desktop Host

**Purpose:** Provide an optional, calm, high-signal supervision surface for the human Board over `:8080`—without ever making any UI window a runtime dependency for unattended 24/7 company execution.

---

## 1. Headless-First Principle

The Control Plane (`sourdough-server`) owns 100% of state, authorization, scheduling, and recovery. Closing the browser tab or quitting the desktop application has zero effect on running shifts, timers, webhooks, or budget enforcement. Every Board action available in the UI maps directly to `:8080` Admin API routes and `sourdough` CLI commands.

---

## 2. Board Client SPA (`apps/client/`)

Built with React, TypeScript, and `@openboa/yogurt` (`1.0.0`) + `@ui-sdk/react` (enforced in CI via `npm run typecheck`, `npm run check:yogurt`, `npm test`, and `npm run build`).

### Typed API Client & Server-State Architecture
- **Generated OpenAPI Types (`openapi-typescript`):** `apps/client/src/api/schema.d.ts` is generated directly from the FastAPI `:8080` schema (`apps/client/src/api/openapi.json`) via `npm --prefix apps/client run generate:api`. Wire DTOs in `src/api/types.ts` derive from `components["schemas"]`, and Vitest verifies zero drift between `openapi.json` and `schema.d.ts`.
- **Typed Transport (`openapi-fetch`):** `SourdoughAdminClient` (`src/api/client.ts`) wraps `createClient<paths>` over dynamic `globalThis.fetch`, forwarding Bearer auth, `X-Sourdough-Actor`, and abort/timeout signals, and parsing RFC 9457 `application/problem+json` failures into `AdminApiError` (`status`, `code`, `detail`, `hint`, `retryable`, `retryClass`, `traceId`).
- **Query Cache & SSE Invalidation (`@tanstack/react-query`):** `CompanyProvider` mounts an isolated `QueryClientProvider` (`retry: false`, `refetchOnWindowFocus: false`), and `snapshotStore.tsx` maps live SSE topics (`GET /v1/admin/events/stream`, 15s heartbeats) deterministically to query-key slices (`state/queryKeys.ts`). Last-known-good snapshot data is preserved across transient 5xx/network errors while surfacing `syncError`, clearing automatically on recovery.
- **Plane 1 App Views & Lightweight Projections:** Company App Views come exclusively from Plane 1 `AppViewRegistry` (`/v1/admin/views` and `/v1/admin/views/{view_id}/render`) with zero client-side widget manifest parsing. Pure TypeScript projections (`state/graph.ts`, `workspaces/company/deskViewportModel.ts`, `workspaces/company/readinessModel.ts`) remain lightweight without heavyweight graph-canvas dependencies.

### Six-Workspace Company Factory IA (`<= 6` Primary Nav Items)

Primary navigation stays strictly at **6 workspaces**, with `System` placed as a compact utility item in `SidebarFooter`:

| Workspace | Sub-Views & Capabilities |
|---|---|
| **1. `Company`** *(default)* | **`Desks`** (grid / spatial floor, employee detail with 7-day scorecard, Direct CEO, Charter & Authority), **`Effectiveness`** (company-wide `company.scorecard` summary + full untruncated operational signals/alerts/dead-letter/outbox inbox), **`Readiness`** (8-pillar maturity gauge `L1`–`L5`, failing checks list, one-click **Assign Readiness Fix** prefilling Direct CEO). |
| **2. `Decisions`** | Unified Board governance inbox covering pending `in_review` work sign-offs, open elicitations, exhausted `outcome_unknown` outbox holds, conflict branches, and executive briefings. |
| **3. `Missions`** | `List \| Board \| DAG \| Routines` views with work detail threads, validation/verification entries, deliverable artifact/branch links, and fullscreen diff review. |
| **4. `Apps`** *(root route)* | Promoted root route (`kind: "apps"`, parenting `app_settings`, `app_connect`, `app_view`, and `company_widget` to `"apps"`). Three sub-tabs: **`Views`** (Plane 1 `AppViewRegistry` Company App Views + embedded `CompanyWidgetView` viewer + connector read-through views), **`Connectors`** (3-channel Outbound/Inbound/Views status, OAuth 2.1, 2-step SHA-256 tool pinning, settings), **`Outbox & Streams`** (outbox reconciliation, manual hold resolution for `outcome_unknown`, durable SSE cursor & stream status). Individual apps and views are also quick-jumpable via `Cmd+K`. |
| **5. `Finance`** | Budget guardrails (Company Hard Daily Ceiling + per-agent overrides), AI unit economics (`usage_records`), and corporate double-entry ledger. |
| **6. `Repo`** | `Files \| Branches \| History` with quick-jump filter buttons for Company Contracts (`.sourdough/checks.json`, `protected_paths.json`, `company/widgets/`, `CHARTER.md`, `AGENTS.md`) and shift transcript traces. |
| *Footer Utility:* **`System`** | Compact 4-tab utility surface: **`General & Runtime`**, **`Policies & Recovery`**, **`Audit Log`**, and **`Backup & Export`** (explicitly separating secret-free Portable Template Export from host-managed Operational Backup). |

### Legacy URL Redirects (`uiStateStore.tsx`)
Deep links from earlier client layouts resolve deterministically:
- `?ws=briefings` -> `decisions`
- `?ws=flow` -> `missions` (`view: "dag"`)
- `?ws=work` -> `missions`
- `?ws=app` -> `apps`
- `?ws=system&section=apps` -> `apps` (`tab: "connectors"`, or `tab: "outbox"` when `&tab=outbox` is present)

---

## 3. Attach-First Native Desktop Host (`apps/desktop/`)

Built on the Apache-2.0 **Native SDK** (`@native-sdk/cli`, Zig + native OS WebView):
- Attaches to a local or remote `:8080` Control Plane without embedding Python or SQLite inside the desktop binary.
- Preserves identical security boundaries: authentication tokens and company secrets stay strictly on Plane 1.

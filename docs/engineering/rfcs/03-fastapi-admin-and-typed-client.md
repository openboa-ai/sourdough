# RFC 03: FastAPI `:8080` Admin API, Generated Typed Client & 6-Workspace Company Factory IA

- **Status:** Proposed
- **Target Schema Impact:** **0 new Core tables** (consumes live 20-table Core schema plus RFC 04).
- **Owning Wiki Pages (on merge):** `platform/board-client.md`, `reference/control-plane-api.md`, `decisions/D-12-optional-board-client-host.md`.

---

## 1. Purpose & Problem Statement

1. **Manual Wire & Client Drift (`~3,478` LOC boilerplate):** `:8080` `admin_ingress` is currently 5 raw Starlette modules (`1,092` LOC) performing manual JSON dict validation with zero OpenAPI specification, forcing `apps/client/src/api/{types,client}.ts` (`1,423` LOC) to mirror every DTO manually and `snapshotStore.tsx` (`963` LOC) to hand-roll polling, aborts, caching, and SSE merges.
2. **Board Client IA Fragmentation:** The current UI reflects a desk/ticket viewer rather than a Company Factory supervision tower:
   - Zero company-wide **Readiness** or **Effectiveness / Signals** view (`company.scorecard` is buried inside a single employee's `Overview` tab, and header alerts truncate at 2 items).
   - External apps are split across a dynamic Sidebar `Apps` list, `ExternalAppWorkspace`, `AppConnectPage`, `AppSettingsPage` (parented to `system`), and `System -> Apps & Outbox`, while `setWorkspace("app")` redirects to `"company"`.
   - Missions lack validation checklists, artifact trays, and Delivery Budget burn meters.

---

## 2. Target Architectural Contracts

### 2.1 FastAPI Strictly on `:8080` (Keeping `:8000` Ultra-Thin Starlette)
- Migrate `:8080` `admin_ingress` (`runtime/proxy/admin_api.py`) to **FastAPI** (built directly on Sourdough's existing `Starlette` + `Pydantic v2` dependencies).
- Keep `:8000` `sandbox_proxy` on raw **Starlette** to preserve minimal hot-path proxy overhead and zero schema-generation exposure to Plane 2.
- Preserve every existing `:8080` route path, RFC 9457 `application/problem+json` error shape, SSE `/v1/admin/events/stream`, and `AdminSecurityConfig` middleware so `sourdough` CLI and `apps/desktop/` remain 100% compatible.
- Export deterministic `openapi.json` via a small CLI script (`scripts/export_openapi.py`) and check generated schema/client freshness in CI.

### 2.2 Generated TypeScript Client & `@tanstack/react-query` (`apps/client/`)
- Generate typed API contracts via **`openapi-typescript`** + **`openapi-fetch`**, retiring hand-maintained `src/api/{types,client}.ts`.
- Adopt **`@tanstack/react-query`** backed by SSE query-key invalidation, retiring monolithic `snapshotStore.tsx`.
- Keep pure TypeScript domain projections (`state/graph.ts`, `deskViewportModel.ts`) as lightweight domain code (do NOT introduce heavyweight graph-canvas libraries).
- Delete `apps/client/src/connectors/repoWidgets.ts` once the migrated Board Client consumes Plane 1 `AppViewRegistry` typed view payloads exclusively.

### 2.3 Six-Workspace Company Factory IA (`<= 6` Primary Nav Items)
Preserve `@openboa/yogurt` (`1.0.0`) visual craft and keep primary navigation strictly at **6 workspaces** (with `System` as a compact utility item in `SidebarFooter`):

| Primary Nav (6) | Sub-Views & Company Factory Capabilities |
|---|---|
| **1. `Company`** *(default)* | **`Desks`** (grid / spatial floor, employee detail, Direct CEO, Charter), **`Effectiveness`** (company-wide Scorecard v2, Intent alignment, full durable `operational_signals` inbox with ack/resolve), **`Readiness`** (8-pillar maturity gauge L1–L5, failing checks, custom criteria, one-click Assign Readiness Fix). |
| **2. `Decisions`** | Unified governance inbox: `approval_requests` (`require_approval` actions + `StageConfigChanges` JSON diff approval cards), `human_gate` / `in_review` work sign-offs, open elicitations, exhausted `outcome_unknown` outbox holds, and conflict branches. |
| **3. `Missions`** | `List | Board | DAG | Routines` with **Validation Contract assertion matrices & Plane 1 receipts**, **Deliverable Artifacts (`artifacts`)**, and **Mission Delivery Budget burn meters**. |
| **4. `Apps`** *(promoted root route)* | Real root route (`kind: "apps"`, fixing `app_settings` parent & redirect). 3 sub-tabs: **`Views`** (Plane 1 `AppViewRegistry`), **`Connectors`** (3-channel Outbound/Inbound/Views health, OAuth, SHA-256 pins, circuit breaker, settings), **`Outbox & Streams`** (auto-reconcile backoff, durable SSE cursor). Individual app quick-jump in `Cmd+K`. |
| **5. `Finance`** | 3-tier `BudgetGuardrailsCard` (Company Hard Daily Ceiling, SQLite Per-Agent Overrides w/ TTL, Mission Delivery Budgets rollup, 80% Soft Wrap-Up threshold), AI Unit Economics, and Corporate Double-Entry Ledger. |
| **6. `Repo`** | `Files | Branches | History` with quick-jump filter for Company Contracts (`.sourdough/checks.json`, `protected_paths.json`, `validations/`, `company/widgets/`) and artifact links. |
| *Footer Utility:* **`System`** | 4 tabs (`General & Runtime`, `Policies & Recovery` w/ `require_approval` editor, `Audit Log`, `Backup & Export` separating Portable Template Export vs. Operational Backup). |

Legacy query params (`?ws=briefings`, `?ws=flow`, `?ws=work`, `?ws=system&section=apps`) redirect deterministically in `uiStateStore.tsx`.

---

## 3. Acceptance Oracles

1. **Zero OpenAPI Drift:** CI verifies committed generated TypeScript types match FastAPI's exported `openapi.json`.
2. **Wire Compatibility:** All existing `sourdough` CLI commands, `:8080` integration tests, and `apps/desktop/` attach flows pass unchanged.
3. **Client Quality Gates:** `npm --prefix apps/client run typecheck`, `check:yogurt`, `test`, and `build` pass with zero client-side `repoWidgets.ts` parsing and verified legacy route redirects.

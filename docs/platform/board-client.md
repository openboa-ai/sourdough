# Board Client & Desktop Host

**Purpose:** Provide an optional, calm, high-signal supervision surface for the human Board over `:8080`—without ever making any UI window a runtime dependency for unattended 24/7 company execution.

---

## 1. Headless-First Principle

The Control Plane (`sourdough-server`) owns 100% of state, authorization, scheduling, and recovery. Closing the browser tab or quitting the desktop application has zero effect on running shifts, timers, webhooks, or budget enforcement. Every Board action available in the UI maps directly to `:8080` Admin API routes and `sourdough` CLI commands.

---

## 2. Board Client SPA (`apps/client/`)

Built with React, TypeScript, and `@openboa/yogurt` (`1.0.0`) + `@ui-sdk/react` (enforced in CI via `npm run check:yogurt`, `typecheck`, `vitest`, and `build`).

### Current Navigation & Surfaces (`main`)
- **Desks (`CompanyWorkspace`):** Grid and spatial floor overview of employees, live status, individual employee desks (`Overview` incl. per-employee scorecard, `Authority`, `Cycles`, `Files`), Direct CEO channel, and Charter/Authority editor.
- **Decisions (`BriefingsWorkspace`):** Board action inbox (pending reviews, escalations, elicitations, outbox holds) and executive briefings.
- **Work (`WorkWorkspace`):** List, Kanban Board, DAG, and Routines views with work detail threads and fullscreen diff review.
- **Apps (`ExternalAppWorkspace` & Repo Widgets):** Connected external apps (read-through connector views, OAuth connect flow, app settings) and declarative `/repo/company/widgets/*.json` dashboards.
- **Finance (`FinanceWorkspace`):** Budget guardrails, AI unit economics (`usage_records`), and corporate double-entry ledger.
- **Repo (`RepositoryWorkspace`):** File browser, branches, commit history, and shift transcript traces.
- **System (`SystemWorkspace`):** General & Runtime config, Apps & Outbox, Policies & Recovery, Audit Log, and Backup/Export.

### Live Transport
- Receives real-time updates via `:8080 GET /v1/admin/events/stream` (SSE with 15s heartbeats) and falls back gracefully on reconnect.

---

## 3. Attach-First Native Desktop Host (`apps/desktop/`)

Built on the Apache-2.0 **Native SDK** (`@native-sdk/cli`, Zig + native OS WebView):
- Attaches to a local or remote `:8080` Control Plane without embedding Python or SQLite inside the desktop binary.
- Preserves identical security boundaries: authentication tokens and company secrets stay strictly on Plane 1.

---

## Target Evolution (Proposed RFC)

Migrating `:8080` to **FastAPI** with auto-generated `openapi.json`, replacing the hand-synced TypeScript API client (`1,423` LOC) and monolithic `snapshotStore.tsx` (`963` LOC) with **`openapi-typescript` + `openapi-fetch` + `@tanstack/react-query`**, moving widget parsing to Plane 1 `AppViewRegistry`, and upgrading the Board Client to the **6-Workspace Company Factory IA** (`Company [Desks | Effectiveness | Readiness]`, `Decisions`, `Missions`, `Apps`, `Finance`, `Repo` + `System` footer) are specified in **[RFC 03: FastAPI Admin API & Company Factory Board Client](../engineering/rfcs/03-fastapi-admin-and-typed-client.md)**.

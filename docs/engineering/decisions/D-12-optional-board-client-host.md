# D-12: Headless-First Control Plane & Optional Attach-First Board Client / Desktop Host

- **Status:** Active
- **Owning Page:** [Board Client & Desktop Host](../../platform/board-client.md)

## Context & Forces
An autonomous company must keep running when human laptops sleep or close. Coupling Control Plane execution to an Electron/desktop process or putting business policy inside frontend code breaks unattended continuity and creates security bypasses.

## Chosen Boundary
1. **Headless Control Plane First:** `sourdough-server` (`:8080`) exposes every administrative capability via HTTP/SSE and `sourdough` CLI. Zero business or authorization logic lives in the client.
2. **Optional React SPA (`apps/client/`):** Built on `@openboa/yogurt` (`1.0.0`) + `@ui-sdk/react` and served over `:8080` with live SSE projection.
3. **Attach-First Native Desktop Host (`apps/desktop/`):** Lightweight Zig + OS WebView wrapper (`@native-sdk/cli`) attaching to any local or remote `:8080` Control Plane without bundling Python or SQLite inside the desktop shell.

## Rejected Alternatives
- **Desktop-Embedded Orchestrator:** Halts company operations whenever the user closes the desktop app.
- **Heavy Chromium/Electron Runtime:** Excessive memory overhead for an ambient supervision window.

## Accepted Trade-Offs
- All new UI workflows require clean `:8080` API contracts first (driving the FastAPI + OpenAPI typed SDK migration proposed in [RFC 03](../rfcs/03-fastapi-admin-and-typed-client.md)).

## Reconsideration Trigger
Need for native OS-level offline editing or multi-company fleet aggregation across dozens of independent Control Planes from a single desktop window.

# U1 · Optional Board Client

Document Class: **Normative Presentation Tier Index (v2)** · [System Specification (`SPEC.md ADR-07`)](../SPEC.md#adr-07-headless-control-plane-api-first-presentation-tier-deferred) · [Documentation Index](../README.md) · [Client Architecture](architecture.md) · [Client Build Contract](build.md) · [Usage Scenarios](scenarios.md) · [Glossary](../glossary.md)

The **Board Client** (`apps/client/`) is an optional, strictly decoupled presentation tier consuming versioned Control Plane APIs (`sourdough-server`). It owns ephemeral UI interaction state only—never read-model truth, credentials, or command authority. Autonomous company operation, isolated shift execution, reconciliation, and crash recovery MUST run completely with the client uninstalled or disconnected (`ADR-07`).

> **Delivery Sequencing (`ADR-07`):** Control Plane API and JSON Schema contracts (`config.get`, `config.patch`, projections, commands, `RepoStore` read APIs) are locked in Phase 1; Board Client UI additions (schema-driven `SettingsView`, read-only Desk & Workspace Explorer) execute in Phase 3 after Phase 1–2 isolated Agent Core qualification passes.

## Architecture & Build Contracts

- [Client Architecture](architecture.md) — Ownership boundaries (`Core Company OS` vs. dynamic `trading` `DomainModule`), `ClientWebBridge`, Modular IA (`Approvals`, dynamic `Trading`, `Company`, `System`), strict 4-slot header + `SidebarFooter` diagnostics, zero right slide-over drawers, Board-vs-CEO governance, host-lock privacy shield, and Phase 3 `config.get`/`config.patch` + `RepoStore` read integration.
- [Client Build Contract](build.md) — React 19, `@openboa/yogurt` (`0.2.0-local.1`), and `@ui-sdk/react` / `@ui-sdk/core` (`0.1.0-beta.13`) build and isolation rules.
- [Usage Scenarios](scenarios.md) — Ten operational scenarios verifying owner bootstrap, governance approvals, risk controls, checkpoints, Trading desk inspection, outbox recovery, privacy lock, Agent inspection, and core-only fallback.

## Presentation & Inspection

### [Inspect Authorized Company State](inspect/intent.md)
- [present](inspect/present/spec.md) — Authorized projections, Data State vs. Link State separation, 4-slot header + `SidebarFooter` telemetry, and `GET /v1/events` NDJSON streaming.
- [investment-panel](inspect/investment-panel/spec.md) — Dynamic `trading` module views (`/`, `/trading/live`, `/trading/paper`, `/orders/:orderId`, `/trading/strategies`) mounted strictly when `"trading"` is active.
- [office-floor-map](inspect/office-floor-map/spec.md) — Core Company OS agent inspection (`/agents`, `/agents/:agentId`) covering `Inbox` shift activity, conversations, published `Artifact`s, handoffs, and read-only `/desk` projections.
- [screens](inspect/screens/spec.md) — Modular IA route matrix, role gates, redaction rules, and required UI states.
- [flow-observability](inspect/flow-observability/spec.md) — Observability mapping across Core Company OS and dynamic `trading` views.

## Board Governance & Commands

### [Board Approvals, Controls & CEO Dialogue](governance/intent.md)
- [ceo-direct-line](governance/ceo-direct-line/spec.md) — Dedicated 1:1 `Founder · CEO` channel (`/messages`) and read-only internal channels.
- [approvals-and-custody](governance/approvals-and-custody/spec.md) — Dual-entry governance approvals (`/approvals`), read-only CEO-delegated HR custody (`/reports`), and scoped operational controls (`/controls`).

### [Submit Explicit Governance Commands](commands/intent.md)
- [submit](commands/submit/spec.md) — Write-ahead `0o600` `O_NOFOLLOW` pending command outbox, inline `ControlledInlineConfirm`, and idempotent receipt polling.

## Control Plane API & Design System Contracts

### [Consume the Control Plane API](control-plane/intent.md)
- [bridge-and-auth](control-plane/bridge-and-auth/spec.md) — Transport security, loopback host bridge, kernel peer verification, and RBAC admission.
- [projections](control-plane/projections/spec.md) — `GET /v1/meta` capability negotiation, `config.get` JSON Schema contract, and authorized read-only projections.
- [commands-and-events](control-plane/commands-and-events/spec.md) — Redacted NDJSON event streaming, idempotent `POST /v1/commands`, and `config.patch` CAS semantics.
- [paper-boundary](control-plane/paper-boundary/spec.md) — Core-only exclusion and three-tier Trading execution isolation (`agent_sandbox`, `company_paper`, Board-promoted `company_live`).

### [Client Design System Bindings](design-system/intent.md)
- [tokens-and-layout](design-system/tokens-and-layout/spec.md) — Layout tokens, palette discipline, and accessibility rules.
- [yogurt-components](design-system/yogurt-components/spec.md) — Verified `@openboa/yogurt` and `@ui-sdk/react` component compositions.

# Active Architecture Decisions

This directory curates Sourdough's **active, load-bearing architectural decisions** organized by topic. Superseded historical choices live in Git history rather than cluttering the live wiki.

Each decision records: **Context & Forces**, **Chosen Boundary**, **Rejected Alternatives**, **Accepted Trade-Offs**, and **Reconsideration Triggers**.

| ID | Decision | Owning Wiki Page |
|---|---|---|
| **[D-01](D-01-single-writer-three-plane.md)** | Single-Writer Three-Plane Control Plane & Immutable OCI Packaging | [Architecture](../../platform/architecture.md) |
| **[D-02](D-02-three-ssot-single-repo.md)** | Strict Three-SSOT Partition & Single Company Git Repository | [Custody & State](../../platform/custody-and-state.md) |
| **[D-03](D-03-dual-listener-zero-mcp-sdk.md)** | Dual-Listener Proxy (`:8000`/`:8080`) & Zero-MCP Plane 2 `sd` SDK | [Tools & Gateway](../../platform/tools-and-gateway.md) |
| **[D-04](D-04-dynamic-iam-and-pause.md)** | Dynamic Policy Engine, Non-Escalating Delegation & External Operational Pause | [Governance & Policy](../../security/governance-and-policy.md) |
| **[D-05](D-05-event-spine-and-timers.md)** | Decoupled EventTransport Port, Pure Cron Timers & Scope-Partitioned Inbox | [Workstreams & Routines](../../capabilities/workstreams-and-routines.md) |
| **[D-06](D-06-work-centric-collaboration.md)** | Unified 3-Table Work Graph, Deadlock-Free Elicitations & Plane 1 Merge Gate | [Missions & Validation](../../capabilities/missions-and-validation.md) |
| **[D-07](D-07-zero-secret-connectors.md)** | Zero-Secret `external/` Connector SPI, SHA-256 Pinning, SSRF & Read-Through Views | [External Connectors](../../extend/connectors.md) |
| **[D-08](D-08-observability-and-audit.md)** | Dual-Plane Observability (OTLP + Immutable SQL `audit_log`) & Mandatory Scrubbing | [Audit & Telemetry](../../security/audit-and-telemetry.md) |
| **[D-09](D-09-double-entry-ledger-budgets.md)** | Corporate Double-Entry Ledger, Usage Separation & Dual Budget Thermostat | [Economics & Budgets](../../capabilities/economics-and-budgets.md) |
| **[D-10](D-10-acp-harness-and-dreaming.md)** | Unified ACP Harness (`acpx --ttl 2`), Warm Sessions, Context VM & 3-Stage Dreaming | [Agent Harness](../../platform/agent-harness.md) |
| **[D-11](D-11-two-loop-blackbox-evals.md)** | Two-Loop Verification & Zero-Import Black-Box Evals | [Testing & Evals](../testing-and-evals.md) |
| **[D-12](D-12-optional-board-client-host.md)** | Headless-First Control Plane & Optional Attach-First Board Client / Desktop Host | [Board Client](../../platform/board-client.md) |
| **[D-13](D-13-delivery-budget-and-retry.md)** | Non-Refusing `:8000` Delivery Budget, 4-Way `retry_class`, `O(1)` Prompt & Two-Phase Deadlines | [Tools & Gateway](../../platform/tools-and-gateway.md) |
| **[D-14](D-14-readiness-effectiveness-rsi.md)** | Company Readiness (8 Pillars · L1–L5), Effectiveness v2 & Qualitative Signals RSI | [Company Readiness](../../capabilities/company-readiness.md) |

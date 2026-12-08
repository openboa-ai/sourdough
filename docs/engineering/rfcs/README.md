# Proposed RFCs (`docs/engineering/rfcs/`)

This directory holds **ephemeral, pre-implementation architectural proposals** (`Status: Proposed`) that specify target contracts, module names, schemas, and acceptance oracles before code mutation begins.

## Mandatory Lifecycle Rule (Fold-and-Delete on Merge)

1. Every RFC file in this directory (other than this `README.md`) MUST declare `Status: Proposed` in its header.
2. When an RFC's implementation and tests land on `main`, the merging PR MUST:
   - Fold the final accepted contracts directly into the owning evergreen wiki pages (`docs/product/`, `capabilities/`, `platform/`, `extend/`, `security/`, `reference/`, `engineering/`);
   - Add or update a topic decision under `docs/engineering/decisions/` if shared state, security boundaries, or public contracts changed;
   - **Delete** the completed RFC file from `docs/engineering/rfcs/`.
3. `.github/scripts/check_docs.py` enforces this lifecycle mechanically on every PR.

## Active Target Company Factory RFCs

| RFC | Target Scope | Owning Wiki Pages to Update on Merge |
|---|---|---|
| **[RFC 01](01-core-hardening-and-clean-naming.md)** | Core Correctness Fixes, Zero-I/O Config/Budgets, Durable ContextVM, Outbox/Stream/PKCE Durability, `httpx` `GitHubRepoStore`, Dependency Pruning & Clean-Slate Cohesive Refactor | `platform/{agent-harness,custody-and-state}`, `capabilities/economics-and-budgets`, `security/governance-and-policy`, `engineering/{package-topology,standards}` |
| **[RFC 02](02-composable-connectors-and-delivery-budget.md)** | Composable 3-Channel Connector SPI (`Outbound`/`Inbound`/`View`), Unified GitHub Preset, MCP/HTTP/SSRF Pool Fixes, Plane 1 `AppViewRegistry`, `:8000` `32 KiB` Delivery Budget & `artifacts` (`#21`), 4-Way `retry_class` & 2-Phase Deadlines | `extend/{connectors,app-views}`, `platform/{tools-and-gateway,agent-harness}`, `reference/{cli-and-actions,schema-and-config}`, `decisions/D-07`, new `D-13` |
| **[RFC 03](03-fastapi-admin-and-typed-client.md)** | `:8080` FastAPI Migration + Auto OpenAPI, Generated Typed Client (`openapi-typescript` + `openapi-fetch` + `@tanstack/react-query`) & 6-Workspace Company Factory Board Client IA | `platform/board-client`, `reference/control-plane-api`, `decisions/D-12` |
| **[RFC 04](04-validation-governance-readiness-and-signals.md)** | Domain-Agnostic 5-Kind `AssertionVerifier` & Information Wall, 6-Step `require_approval` Lattice & `approval_requests` (`#20`), `StageConfigChanges`, Per-Mission Delivery Budgets, Shift-Sticky Model Routing, `operational_signals` (`#22`), Company Readiness (8 Pillars · L1–L5 · L5 Live Gate), Effectiveness v2 & Qualitative Signals RSI | `capabilities/{company-readiness,missions-and-validation,effectiveness-and-signals,economics-and-budgets}`, `security/governance-and-policy`, `extend/model-providers`, `reference/schema-and-config`, `decisions/D-04,D-06`, new `D-14` |
| **[RFC 05](05-witness-evals-and-loopback-harness.md)** | 4-Stage Witness Meta-Verification (`seed`/`after_edit`/`near_miss`/`after_reset`), 3-State `undecided` Grading, `$0` Loopback Real-Client (`acpx`/`sd`) CI Harness & Adaptive `3-or-5` Difficulty Banding | `engineering/testing-and-evals`, `decisions/D-11` |

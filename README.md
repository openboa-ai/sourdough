<img src="https://raw.githubusercontent.com/openboa-ai/yogurt/main/design/assets/projects/sourdough.svg" alt="Sourdough project mark" width="96">

# sourdough

put the dough to work

Sourdough is an autonomous operating system for AI-staffed organizations. It combines an industry-neutral **Core Company OS**—institutional identity, single-grant authorization, fail-closed pause controls, actor inboxes, timers and event routing, channels, governance approvals, remote Git-backed desks and workspaces, double-entry corporate accounting, and crash reconciliation—with pluggable business domain plugins beginning with **Trading** (`agent_sandbox`, `company_paper`, and Board-promoted `company_live` execution with cost-inclusive net-return accounting).

---

## Canonical Documentation

| Document | Scope |
|---|---|
| **[System Specification (`docs/SPEC.md`)](docs/SPEC.md)** | Authoritative system specification: Architectural Decision Records (`ADR-01`..`ADR-07`), Three-Plane architecture, 5 Pluggable Infrastructure Ports, immutable OCI packaging, `RuntimeConfig` CAS/RFC 7396 contract, single-writer `/desk` + derived FTS5 search index, 10-step Shift state machine, and qualification matrix. |
| **[Product & System Intent (`docs/intent.md`)](docs/intent.md)** | Organizational mission, falsifiable operating hypothesis, custody invariants, four-tier proof hierarchy, and `trading` domain promotion boundaries. |
| **[Architecture Overview (`docs/architecture.md`)](docs/architecture.md)** | Structural summary of the Three-Plane runtime, ownership boundaries, and authority invariants. |
| **[Implementation Architecture (`docs/engineering/implementation-architecture.md`)](docs/engineering/implementation-architecture.md)** | Package boundaries (`src/sourdough/`), `deploy/` OCI artifacts, hash-pinned dependency contract, and storage transaction rules. |
| **[Code & Agentic SDLC Standards (`docs/engineering/code-standards.md`)](docs/engineering/code-standards.md)** | Code-level design patterns, 4 mechanical CI gates, deterministic vs. non-deterministic testing/eval discipline, and agent-assisted development loop. |
| **[Agent Harness Protocol (`docs/employee/agent/harness/protocol.md`)](docs/employee/agent/harness/protocol.md)** | Separate-plane Execution Plane model, 10-step Shift protocol, Code Mode + Streamable HTTP MCP mediation, and startup reconciliation. |
| **[Glossary (`docs/glossary.md`)](docs/glossary.md)** | Stratified Domain Layer vs. Systems & Infrastructure vocabulary. |
| **[Documentation Index (`docs/README.md`)](docs/README.md)** | Full navigation across [Architecture Views](docs/views.md), [Capabilities](docs/capabilities.md), [Operating Model](docs/company-agent-quant.md), [Roadmap](docs/engineering/development-roadmap.md), and [Work Packages](docs/engineering/work-packages.md). |

---

## Architecture Summary

Sourdough is packaged as **immutable OCI images** (`deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`) with **externalized configuration and secret injection** (`SOURDOUGH_DATA_DIR`, mounted `config.json`, pluggable `SecretStore`) and **zero ambient host state**:

1. **Plane 1 — Control Plane (`sourdough-server`):** Single-Writer Control Plane owning `StateStore` (`SQLAlchemy 2.0 Core + Alembic` across 16 Core tables + opt-in domain tables, or swappable cloud actor storage), 5-stage `CompanyGateway`, `SecretStore`, `RuntimeConfig`, `AgentStateDir`, derived FTS5 `MemoryIndex`, Shift Orchestration (`CompanyDispatcher` + `AgentRunner`), and the **Control Plane Proxy** (`/v1/gateway/*` Code Mode RPC, `/mcp` Streamable HTTP MCP, `/v1/llm/{provider}/*` Per-Provider Transparent LLM Proxy, `/v1/git/*` Git Proxy (Git Smart HTTP)).
2. **Plane 2 — Execution Plane (`SandboxRuntime` / `sourdough-agent`):** Fail-closed **Isolated Sandbox** with **Default-Deny Egress** (`OpenShellSandboxRuntime` default; `DockerSandboxRuntime` OCI fallback via restricted socket proxy; cloud sandboxes) with zero host filesystem mounts, zero upstream credentials, zero direct internet access, and strictly one L7 egress endpoint (Plane 1's `Control Plane Proxy`).
3. **Plane 3 — Repository Plane (`RepoStore`):** Remote-first Git (`GitHubRepoStore` default) mediated exclusively through Plane 1's Git Proxy (Git Smart HTTP) and serving as Single Source of Truth for per-agent `/desk` and shared `/workspace` repositories.

---

## Optional Board Client

The Board Client SPA (`apps/client/`, deferred to Phase 3 under `ADR-07`) is an optional presentation tier consuming versioned Control Plane APIs (`config.get`, `config.patch`, projections, commands). Autonomous company operation, shift execution, and crash reconciliation MUST function completely without the client installed or connected.

For client architecture and build instructions (`React 19`, `@openboa/yogurt`, `@ui-sdk/react`), see [Board Client Overview](docs/client/README.md), [Client Architecture](docs/client/architecture.md), and [Client Build Contract](docs/client/build.md).

---

## Contributing & Security

See [CONTRIBUTING.md](CONTRIBUTING.md) for branch conventions, pull request scopes, and required CI checks. Report security issues through [SECURITY.md](SECURITY.md).

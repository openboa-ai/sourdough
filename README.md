<img src="https://raw.githubusercontent.com/openboa-ai/yogurt/main/design/assets/projects/sourdough.svg" alt="Sourdough project mark" width="96">

# sourdough

put the dough to work

Sourdough is an autonomous operating system for AI-staffed organizations. It combines an industry-neutral **Core Company OS**—dynamic policy-based authorization with permissions boundaries, external operational kill-switch controls, pluggable event transport driving actor inboxes and timers, domain-neutral team collaboration, remote Git-backed `/agent` and `/company` repositories, dual-plane observability and security auditing, corporate double-entry accounting, and crash reconciliation—with a strictly decoupled **`external/` adapter layer** connecting independently operated external services (email, calendars, SaaS APIs, Remote MCP servers, and standalone execution engines) through Core-owned interfaces.

---

## Canonical Documentation

| Document | Scope |
|---|---|
| **[Product & System Intent (`docs/intent.md`)](docs/intent.md)** | Industry-neutral mission, institutional custody vs. employee execution boundaries, and four-tier falsifiable proof hierarchy. |
| **[System Specification (`docs/SPEC.md`)](docs/SPEC.md)** | Authoritative system specification: `ADR-01`..`ADR-21`, Three-Plane architecture, 5 Pluggable Infrastructure Ports + Dual-Listener Control Plane Proxy (`:8000`/`:8080`), immutable OCI packaging, `RuntimeConfig` CAS/RFC 7396 contract, single-writer `/agent` & shared `/company`, Shift state machine, and qualification matrix. |
| **[Core OS Zero-Base Design (`docs/engineering/core-os-design.md`)](docs/engineering/core-os-design.md)** | Locked 20-table Core Company OS specification (`ADR-08`..`ADR-16`): `1 Instance = 1 Company`, Git vs. ACID DB partition, 3-table Policy Engine, `Operational Pause`, Event Router & Scheduler, 5-table Collaboration, strict DIP `ConnectorAdapter` + `ConnectorService`, Dual-Plane OTel + `audit_log`, 4-table General Ledger & `usage_records`, and execution parity. |
| **[Agent Internal Architecture (`docs/engineering/agent-design.md`)](docs/engineering/agent-design.md)** | Locked employee-side architecture (`ADR-17`..`ADR-21`): 2-layer harness context split, 100% employee-owned `/agent` (`AGENTS.md`, `.agents/skills/`, `MEMORY.md`), immutable provider identity, unified ACP execution (`acpx --ttl 0`), warm sessions & 3-mode Steer, guardrailed `Memory Consolidation`, and Day-0 Founding Starter Kit. |
| **[Architecture Overview (`docs/architecture.md`)](docs/architecture.md)** | Structural summary of the Three-Plane runtime, 5 pluggable ports, Dual-Listener Proxy, `external/` DIP boundary, and authority invariants. |
| **[Implementation Architecture (`docs/engineering/implementation-architecture.md`)](docs/engineering/implementation-architecture.md)** | Strict DIP package topology (`foundation/contracts/` + mutually disjoint `runtime/`, `agent/`, `company/`, `external/`), `deploy/` OCI artifacts, hash-pinned dependency contract, and storage transaction rules. |
| **[Code & Agentic SDLC Standards (`docs/engineering/code-standards.md`)](docs/engineering/code-standards.md)** | Code-level design patterns, 4 mechanical CI gates, deterministic vs. non-deterministic testing/eval discipline, and agent-assisted development loop. |
| **[Shift Execution Protocol (`docs/engineering/shift-protocol.md`)](docs/engineering/shift-protocol.md)** | Separate-plane Execution Plane contract, 10-step Shift protocol, Stateless Streamable HTTP MCP mediation, and startup reconciliation. |
| **[Glossary (`docs/glossary.md`)](docs/glossary.md)** | Stratified Domain Layer vs. Systems & Infrastructure vocabulary. |
| **[Documentation Index (`docs/README.md`)](docs/README.md)** | Complete index across [Development Roadmap](docs/engineering/development-roadmap.md), [Work Packages](docs/engineering/work-packages.md), [Delivery Lifecycle](docs/engineering/lifecycle.md), and [Design Conventions](docs/conventions.md). |

---

## Architecture Summary

Sourdough is packaged as **immutable OCI images** (`deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`) with **externalized configuration and secret injection** (`SOURDOUGH_DATA_DIR`, mounted `config.json`, pluggable `SecretStore`, `1 Instance = 1 Company`) and **zero ambient host state**:

1. **Plane 1 — Control Plane (`sourdough-server`):** Single-Writer Control Plane owning bounded-context `StateStore` contracts (`SQLAlchemy 2.0 Core + Alembic` or swappable cloud actor storage), dynamic Policy Engine (`Permissions Boundary` + 3-tuple `policy_bindings`), external `Operational Pause (Kill Switch)`, `EventTransport` (`SqlEventTransport` default | `NatsJetStreamTransport` | `CloudflareQueueTransport`) + `Event Router` & `Scheduler`, `ActionGateway`, `ConnectorService` (strictly decoupled from `external/` via `foundation/contracts/connector.py`), Dual-Plane Observability (`OTLP` + `audit_log`), Corporate General `Ledger` & `usage_records`, `SecretStore` (`runtime/secrets/`), `RuntimeConfig`, `AgentStateDir`, Shift Orchestration (`CompanyDispatcher` + `AgentRunner`), and the **Dual-Listener Control Plane Proxy** (`runtime/proxy/`: `:8000` internal `sandbox_proxy` serving Stateless Streamable HTTP `POST /mcp`, Per-Provider LLM Proxy with OAuth lock, and `/v1/git/*`; `:8080` external `admin_ingress` serving Admin API, `/v1/webhooks/*`, `/v1/connectors/*/views/*`, and `/healthz`).
2. **Plane 2 — Execution Plane (`SandboxRuntime` / `sourdough-agent`):** Fail-closed **Isolated Sandbox** with **Default-Deny Egress** (`OpenShellSandboxRuntime` default; `DockerSandboxRuntime` OCI fallback via restricted socket proxy; cloud sandboxes) with zero host filesystem mounts, zero upstream credentials, zero direct internet access, and strictly one L7 egress endpoint (Plane 1's `:8000` `sandbox_proxy`).
3. **Plane 3 — Repository Plane (`RepoStore`):** Remote-first Git (`GitHubRepoStore` default) mediated exclusively through Plane 1's Git Proxy (Git Smart HTTP) and serving as Single Source of Truth for per-agent `/agent` and shared `/company` repositories.

---

## Optional Board Client

The optional Board Client SPA (`apps/client/`, deferred to Phase 3 under `ADR-07`) is a strictly decoupled presentation tier consuming versioned Control Plane Admin APIs (`config.get`, `config.patch`, projections, commands, and Read-Through connector views). Autonomous company operation, shift execution, and crash reconciliation MUST function completely without the client installed or connected.

---

## Contributing & Security

See [CONTRIBUTING.md](CONTRIBUTING.md) for branch conventions, pull request scopes, and required CI checks. Report security issues through [SECURITY.md](SECURITY.md).

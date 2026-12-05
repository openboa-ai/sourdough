<img src="https://raw.githubusercontent.com/openboa-ai/yogurt/main/design/assets/projects/sourdough.svg" alt="Sourdough project mark" width="96">

# sourdough

put the dough to work

Sourdough is an autonomous operating system for AI-staffed organizations. It combines an industry-neutral **Core Company OS**—dynamic policy-based authorization with permissions boundaries, external operational kill-switch controls, pluggable event transport driving actor inboxes and timers, domain-neutral team collaboration, a single Git repository per company (`/repo` with `company/` and per-employee `agents/<id>/`), dual-plane observability and security auditing, corporate double-entry accounting, and crash reconciliation—with a strictly decoupled **`external/` adapter layer** connecting independently operated external services (email, calendars, SaaS APIs, Remote MCP servers, and standalone execution engines) through Core-owned interfaces.

---

## Canonical Documentation

| Document | Scope |
|---|---|
| **[Product & System Intent (`docs/intent.md`)](docs/intent.md)** | Industry-neutral mission, institutional custody vs. employee execution boundaries, and four-tier falsifiable proof hierarchy. |
| **[System Specification (`docs/SPEC.md`)](docs/SPEC.md)** | Authoritative system specification: `ADR-01`..`ADR-49`, Three-Plane architecture, 5 Pluggable Infrastructure Ports + Dual-Listener Control Plane Proxy (`:8000`/`:8080`), immutable OCI packaging, `RuntimeConfig` CAS/RFC 7396 contract, single-repo `/repo` (`company/` & `agents/<id>/`), Shift state machine, and qualification matrix. |
| **[Core OS Zero-Base Design (`docs/engineering/core-os-design.md`)](docs/engineering/core-os-design.md)** | Locked 19-table Core Company OS specification (`ADR-08`..`ADR-16`, `ADR-41`..`ADR-49`): `1 Instance = 1 Company`, strict 3-SSOT partition, 3-table Policy Engine, `Operational Pause`, Event Router & Scheduler, 3-table Work-Centric Collaboration, strict DIP `ConnectorAdapter` + `ConnectorService`, Dual-Plane OTel + `audit_log`, durable `board_state`, 4-table General Ledger & `usage_records`, and execution parity. |
| **[Agent Internal Architecture (`docs/engineering/agent-design.md`)](docs/engineering/agent-design.md)** | Locked employee-side architecture (`ADR-17`..`ADR-21`, `ADR-45`..`ADR-49`): 2-layer harness context split, 100% employee-owned `/repo/agents/<id>/` (`AGENTS.md`, `.agents/skills/`, `MEMORY.md`), immutable DB provider identity, unified ACP execution (`acpx --ttl 2`), warm sessions & 3-mode Steer, 3-Stage Dreaming / `Memory Consolidation`, and Day-0 Founding Starter Kit. |
| **[Agent Interface & Admin API (`docs/engineering/interface-design.md`)](docs/engineering/interface-design.md)** | Locked Track B interface specification (`ADR-22`..`ADR-25`, `ADR-41`..`ADR-44`): `1 Company = 1 Single Repo` (`LocalGitRepoStore` default \| `GitHubRepoStore` swappable, plain standard `git` CLI + native `pre-receive` path gate), Agent-Native `sd` CLI + stdlib `sourdough_client` (Native Code Mode) + Layer 1 `SKILL.md`, 25 workflow-consolidated actions, `:8080` Admin API (RFC 9457, SSE, CLI parity), and idempotent `sourdough init` / `export`. |
| **[External Connectors & Data Sources (`docs/engineering/connector-design.md`)](docs/engineering/connector-design.md)** | Locked Track C connector specification (`ADR-26`..`ADR-28`): lean `McpConnectorAdapter` (SHA-256 schema pinning) & `HttpWebhookAdapter` (Standard Webhooks/HMAC), atomic resolve-and-pin SSRF `HttpClient`, outbox `request_hash` fingerprinting, `untrusted_external` framing, neutral `financial.settled` & 3-bucket reconciliation, and bounded LRU+TTL Read-Through view cache. |
| **[AI-Native SDLC & North-Star Evals (`docs/engineering/eval-design.md`)](docs/engineering/eval-design.md)** | Locked Track D verification specification (`ADR-29`..`ADR-30`): PR-blocking `$0`/`< 60s` contract- & boundary-first `tests/` vs. non-blocking async black-box `evals/` (`0` `src/` imports, agent-readable `report.json`), plus 3-axis North Star (OS safety floor, agent-native org mutual complementation & anti-reward-hacking checks/balances, cost-inclusive net value & held-out `pass^3`). |
| **[Architecture Overview (`docs/architecture.md`)](docs/architecture.md)** | Structural summary of the Three-Plane runtime, 5 pluggable ports, Dual-Listener Proxy, `external/` DIP boundary, and authority invariants. |
| **[Implementation Architecture (`docs/engineering/implementation-architecture.md`)](docs/engineering/implementation-architecture.md)** | Strict DIP package topology (`foundation/contracts/` + stdlib `sdk/` + mutually disjoint `runtime/`, `agent/`, `company/`, `external/`), `deploy/` OCI artifacts, hash-pinned dependency contract, and storage transaction rules. |
| **[Code & Agentic SDLC Standards (`docs/engineering/code-standards.md`)](docs/engineering/code-standards.md)** | Code-level design patterns, 4 mechanical CI gates, deterministic vs. non-deterministic testing/eval discipline, and agent-assisted development loop. |
| **[Shift Execution Protocol (`docs/engineering/shift-protocol.md`)](docs/engineering/shift-protocol.md)** | Separate-plane Execution Plane contract, 10-step Shift protocol, `:8000` JSON Actions & standard `git` CLI mediation, and startup reconciliation. |
| **[Glossary (`docs/glossary.md`)](docs/glossary.md)** | Stratified Domain Layer vs. Systems & Infrastructure vocabulary. |
| **[Documentation Index (`docs/README.md`)](docs/README.md)** | Complete index across [Development Roadmap](docs/engineering/development-roadmap.md), [Work Packages](docs/engineering/work-packages.md), [Delivery Lifecycle](docs/engineering/lifecycle.md), and [Design Conventions](docs/conventions.md). |

---

## Architecture Summary

Sourdough is packaged as **immutable OCI images** (`deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`) with **externalized configuration and secret injection** (`SOURDOUGH_DATA_DIR`, mounted `config.json`, pluggable `SecretStore`, `1 Instance = 1 Company = 1 Repo`) and **zero ambient host state**:

1. **Plane 1 — Control Plane (`sourdough-server`):** Single-Writer Control Plane owning bounded-context `StateStore` contracts (`SQLAlchemy 2.0 Core + Alembic` or swappable cloud actor storage), dynamic Policy Engine (`Permissions Boundary` + 3-tuple `policy_bindings`), external `Operational Pause (Kill Switch)`, `EventTransport` (`SqlEventTransport` default | `NatsJetStreamTransport` | `CloudflareQueueTransport`) + `Event Router` & `Scheduler`, `ActionGateway` (25 Core actions + dynamic external connectors), `ConnectorService` (strictly decoupled from `external/` via `foundation/contracts/connector.py`), Dual-Plane Observability (`OTLP` + `audit_log`), Corporate General `Ledger` & `usage_records`, `SecretStore` (`runtime/secrets/`), `RuntimeConfig`, `AgentStateDir`, Shift Orchestration (`CompanyDispatcher` + `AgentRunner`), and the **Dual-Listener Control Plane Proxy** (`runtime/proxy/`: `:8000` internal `sandbox_proxy` serving Stateless JSON Actions `/v1/actions*`, Per-Provider LLM Proxy with OAuth lock, and single-repo `/v1/git/repo.git/*` with native `pre-receive` path gate; `:8080` external `admin_ingress` serving RFC 9457 Admin API, SSE `/v1/admin/events/stream`, `/v1/webhooks/*`, `/v1/connectors/*/views/*`, and `/healthz`).
2. **Plane 2 — Execution Plane (`SandboxRuntime` / `sourdough-agent`):** Fail-closed **Isolated Sandbox** with **Default-Deny Egress** (`OpenShellSandboxRuntime` default; `DockerSandboxRuntime` OCI fallback via restricted socket proxy; cloud sandboxes) pre-packaging `acpx`, ACP adapters/CLIs, `sd` CLI, stdlib `sourdough_client`, and `git`, with zero host filesystem mounts, zero Plane 2 MCP servers, zero upstream credentials, zero direct internet access, and strictly one L7 egress endpoint (Plane 1's `:8000` `sandbox_proxy`).
3. **Plane 3 — Repository Plane (`RepoStore`):** One single Git repository per company defaulting to Plane 1 bare `LocalGitRepoStore` (`/data/repo.git`) with 1-line upgrade to `GitHubRepoStore`, mediated exclusively through Plane 1's Git Proxy (`/v1/git/repo.git/*`) and serving as sole file SSOT for shared `company/` and per-employee `agents/<id>/` directories.

---

## Optional Board Client & Desktop Host

The optional Board Client SPA (`apps/client/`) and Attach-First Native Desktop Host (`apps/desktop/`, `ADR-31`..`ADR-34`) form a strictly decoupled presentation tier consuming versioned Control Plane `:8080` Admin APIs & SSE stream (`config.get`, `config.patch`, projections, commands, and Read-Through connector views). Autonomous company operation, shift execution, and crash reconciliation MUST function completely without any client installed or connected.

---

## Contributing & Security

See [CONTRIBUTING.md](CONTRIBUTING.md) for branch conventions, pull request scopes, and required CI checks. Report security issues through [SECURITY.md](SECURITY.md).

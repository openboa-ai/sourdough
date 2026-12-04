# Sourdough Documentation Index

Document Class: **Canonical Navigation Map** · Start with **[Product & System Intent (`intent.md`)](intent.md)** and **[System Specification (`SPEC.md`)](SPEC.md)**.

---

## 1. Normative Architecture & Product Suite

| Document | Normative Scope |
|---|---|
| **[`intent.md`](intent.md)** | **Authoritative Product Intent:** Industry-neutral mission, institutional custody vs. employee execution boundaries, and four-tier falsifiable proof hierarchy. |
| **[`SPEC.md`](SPEC.md)** | **Authoritative System Specification:** `ADR-01`..`ADR-44`, Three-Plane architecture, immutable OCI packaging (`deploy/`), multi-instance isolation & environment parity, 5 Pluggable Infrastructure Ports + Dual-Listener Control Plane Proxy (`:8000`/`:8080`), `RuntimeConfig` (CAS + RFC 7396), single company repo `/repo` (`company/` & `agents/<id>/`), Transactional Shift FSM, Context VM, Unified Work OS (`work_items`, `work_entries`, `work_relations`, `elicitation`, post-completion `outcomes`), Deliverable Contract, Live `Memory Consolidation`, Unified Onboarding, and qualification matrix. |
| **[`engineering/core-os-design.md`](engineering/core-os-design.md)** | **Zero-Base Core Company OS Design (Locked):** Complete 18-table Core OS specification (`ADR-08`..`ADR-16`, superseded collaboration `ADR-12 -> ADR-41`..`ADR-44`: `1 Instance = 1 Company`, strict 3-SSOT partition, 3-table Policy Engine, `Operational Pause`, `EventTransport` + `Event Router` & `Scheduler`, 3-table Work-Centric Collaboration, strict DIP `ConnectorAdapter` + `ConnectorService`, Dual-Plane OTel + `audit_log`, 4-table General Ledger & `usage_records`, and execution parity). |
| **[`engineering/agent-design.md`](engineering/agent-design.md)** | **Agent Internal Architecture & Operating Model (Locked):** Employee-side zero-base design (`ADR-17`..`ADR-21`, `REQ-AGT-01..10`): 2-layer harness context split (Company Global/System Layer outside `/repo` vs. 100% employee-owned `/repo/agents/<id>/`), immutable DB provider identity, unified ACP single adapter (`acpx --ttl 0`, zero Plane 2 MCP), warm-sandbox sessions & 3-mode Steer, Git-native file memory & outcome-grounded `Memory Consolidation`, intra-shift Tool-Repeat Guard, 4-tier self-modification safety, and role-free Day-0 Founding Starter Kit. |
| **[`engineering/interface-design.md`](engineering/interface-design.md)** | **Agent Interface, Single-Repo Layout, Action Catalog & Admin API (Locked):** Track B specification (`ADR-22`..`ADR-25`, `ADR-41`..`ADR-44`, `REQ-API-01..09`): `1 Company = 1 Single Repo` (`LocalGitRepoStore` default \| `GitHubRepoStore` swappable, plain standard `git` CLI + native `pre-receive` path gate, 3-SSOT split), Agent-Native `sd` CLI + stdlib `sourdough_client` (Native Code Mode) + 4 Layer 1 `SKILL.md` playbooks over `:8000 /v1/actions*`, 25 workflow-consolidated Core actions + dynamic connectors, `:8080` Admin API (RFC 9457, cursor pagination, SSE, Board action reuse), operator CLI parity, and idempotent `sourdough init` / `export`. |
| **[`engineering/connector-design.md`](engineering/connector-design.md)** | **External Connectors, Security Guardrails, Financial Data Sources & Read-Through Views (Locked):** Track C specification (`ADR-26`..`ADR-28`, `REQ-CEXT-01..08`): lean `McpConnectorAdapter` (SHA-256 schema pinning) & `HttpWebhookAdapter` (`<= 150` LOC Standard Webhooks/HMAC + key rotation), atomic resolve-and-pin SSRF `HttpClient`, `connector_outbox.request_hash`, `untrusted_external` framing, neutral `financial.settled` & 3-bucket Finance reconciliation, and bounded LRU+TTL Read-Through view cache. |
| **[`engineering/eval-design.md`](engineering/eval-design.md)** | **AI-Native SDLC Verification & North-Star Evaluation (Locked):** Track D specification (`ADR-29`..`ADR-30`, `REQ-EVAL-01..06`): Two-Loop split (PR-blocking `$0`/`< 60s` contract- & boundary-first `tests/` vs. non-blocking async black-box `evals/` with `0` `src/` imports & agent-readable `report.json`) and 3-axis North Star (OS safety floor, agent-native org mutual complementation & anti-reward-hacking checks/balances, cost-inclusive net value & held-out `pass^3` MVE). |
| **[`engineering/client-design.md`](engineering/client-design.md)** | **Board Client UI, Always-On Desktop Host & `:8080` Observability:** Phase 3 specification (`ADR-31`..`ADR-34`, `REQ-UI-01..10`): Chairman ↔ Executive single-contact autonomous model, 6-workspace `@openboa/yogurt` React SPA (`apps/client/`), Attach-First Native SDK Zig WebView host (`apps/desktop/`), optional `SOURDOUGH_ADMIN_TOKEN` + CORS, live `:8080` SSE `AdminEventHub`, `/repo` audit & rollback, Shift transcript viewer & 3-mode Steer, and flat `external/` connector host completion (`catalog`, restart hydration, `reconcile()`, opaque multi-header/HMAC `AuthContext`, generic `ADR-28` UI widgets). |
| **[`architecture.md`](architecture.md)** | Structural overview mapping `ADR-01`..`ADR-44` onto the Three-Plane runtime, 5 pluggable ports, Dual-Listener Proxy, `external/` DIP boundary, and authority invariants. |
| **[`engineering/implementation-architecture.md`](engineering/implementation-architecture.md)** | Strict DIP package topology (`foundation/contracts/` + stdlib `sdk/` + mutually disjoint `runtime/`, `agent/`, `company/`, `external/`), `deploy/` OCI layout, hash-pinned dependency contract, and storage transaction rules. |
| **[`engineering/shift-protocol.md`](engineering/shift-protocol.md)** | Separate-plane Execution Plane contract, 10-step Shift protocol, `:8000` JSON Action & standard `git` CLI mediation, startup reconciliation, and qualification ladder. |
| **[`engineering/code-standards.md`](engineering/code-standards.md)** | Code-level design patterns, 4 mechanical CI gates (`ruff`, strict typing, AST import guard, `pytest`/contracts/`Hypothesis`), dual deterministic vs. non-deterministic discipline, and the agentic SDLC loop. |
| **[`glossary.md`](glossary.md)** | Stratified Domain Layer vs. Systems & Infrastructure vocabulary enforced across specifications, APIs, and code. |
| **[`conventions.md`](conventions.md)** | RFC 2119 specification rules, mandatory ADR rationale structure, ownership organization, and boundary review criteria. |
| **[`engineering/lifecycle.md`](engineering/lifecycle.md)** | Stage-gated engineering delivery controls and evidence non-substitution rules. |
| **[`engineering/development-roadmap.md`](engineering/development-roadmap.md)** | Phased delivery sequence (`Phase 1A/1B`..`Phase 4`) and domain-neutral qualification ladder (`Q1`..`Q5`). |
| **[`engineering/work-packages.md`](engineering/work-packages.md)** | Concrete Phase 1–4 implementation slices (`WP-P1.1`..`WP-P1.7`) mapped to specifications and verification oracles. |
| **[`engineering/autonomous-runtime-architecture/spec.md`](engineering/autonomous-runtime-architecture/spec.md)** | **Verified Change Specification (`Verified`: PR 0..PR 4 Complete):** Structural runtime architecture upgrades (`ADR-35`..`ADR-40`, `REQ-SYS-01`..`18`: Shift FSM & disposable sandbox reconciliation, `ShiftReceipt` SSOT & `HealthWatchdog`, work-scoped sessions & context rollover, Blackboard `WorkItem` state machine & causal kernel, atomic deliverable/SoD/Plane 2 verification contract, live `Memory Consolidation` & unified onboarding with 4-field identity, and black-box North-Star autonomy/economics eval + live `gpt-6-luna` rehearsal receipts). |
| **[`engineering/work-centric-collaboration/spec.md`](engineering/work-centric-collaboration/spec.md)** | **Work-Centric Collaboration Change Specification (`ADR-41`..`ADR-44`, `REQ-WRK-01`..`14`):** Retires free-form channels (`channels`, `channel_members`, `messages`, `collab.*`) and `work_dependencies` cleanly (`20 -> 18` Core tables, `27 -> 25` Core actions); introduces typed `work_entries`, `work_relations` (`blocks`/`follows_up`/`relates_to`/`duplicates`), `needs_input` peer/Board `elicitation` with DFS mutual-wait deadlock prevention, post-completion `outcome` timers & `work.record_outcome` feeding outcome-grounded `Memory Consolidation`, `shifts.work_id` attribution, and Work-projected Board Briefings. |

---

## 2. System Hierarchy

```text
Sourdough
├─ Plane 1: Control Plane (sourdough-server — 1 Instance = 1 Company, Single-Writer Control Plane)
│  ├─ Core Company OS (18-Table Zero-Base Modular Core — engineering/core-os-design.md):
│  │    Agents · Dynamic Policy Engine · Operational Pause · Event Router & Scheduler
│  │    Work-Centric Collaboration · ActionGateway (25 Actions) · ConnectorService · AuditService · Corporate Ledger & Usage
│  ├─ Shift Orchestration (CompanyDispatcher + AgentRunner via foundation/contracts/execution.py)
│  ├─ 5 Pluggable Infrastructure Ports: SandboxRuntime · RepoStore · StateStore · SecretStore · EventTransport
│  ├─ Dual-Listener Control Plane Proxy (runtime/proxy/: :8000 sandbox_proxy | :8080 admin_ingress)
│  └─ Strictly Isolated External Adapters (src/sourdough/external/: implements foundation/contracts/connector.py)
├─ Plane 2: Execution Plane (SandboxRuntime — OpenShell default | Docker OCI | Cloud Sandboxes; mounts single /repo, cwd=/repo/agents/<id>; pre-installed sd CLI & sourdough_client)
├─ Plane 3: Repository Plane (Single-Repo RepoStore — LocalGit /data/repo.git default | GitHub | GenericGit | Cloud Artifacts)
└─ Optional Presentation Tier: Board Client SPA (`apps/client/`) & Native Desktop Host (`apps/desktop/`, `engineering/client-design.md`; decoupled Attach-First consumer of `:8080` Admin API & SSE)
```

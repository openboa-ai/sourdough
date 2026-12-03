# Development Work Packages & Specification Ownership

Document Class: **Normative Work-Package Map** · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Development Roadmap](development-roadmap.md) · [Implementation Architecture](implementation-architecture.md) · [Feature Boundaries](feature-boundaries.md)

Each work package below maps concrete deliverables to its authoritative specification and verification boundary. Platform & Core OS packages (`WP-P1`..`WP-P4`) establish the 3-Plane / 6-Port / 20-Table runtime with strict DIP external contracts; organizational and workload acceptance packages (`WP-D1`..`WP-D6`) qualify business outcomes on top of that runtime.

---

## Phase 1 · Core 6-Port Runtime, 20-Table Core OS & Immutable OCI Packaging

### WP-P1.1 · Dependency Supply Chain, Foundation Contracts & Immutable OCI Packaging
- **Governing Spec:** [SPEC.md §4](../SPEC.md#4-packaging-storage-layout--multi-instance-isolation) · [Implementation Architecture §1–§3](implementation-architecture.md) · [Code Standards](code-standards.md)
- **Deliverables:** `pyproject.toml` core/optional extras (`mcp`, `uvicorn`, `httpx`, `sqlalchemy`, `alembic`, `croniter`, `structlog`, `opentelemetry-api`; extras `openshell`, `docker`, `github`, `postgres`, `nats`, `otel`), hash-pinned `requirements-dev.lock`, `src/sourdough/foundation/contracts/{state,secrets,connector}.py`, `src/sourdough/foundation/telemetry.py`, `deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`, `deploy/docker-compose.yml` (two-network isolation, `:8000`/`:8080`, restricted Docker socket proxy, opt-in `--profile postgres`, `--profile nats`, `--profile otel`, `--profile trading`), `deploy/.env.example`, and `tests/unit/test_architecture.py` AST import-boundary guard.

### WP-P1.2 · `RuntimeConfig`, `SecretStore` (Port 5) & `StateStore` (Port 4 — 20-Table Core OS)
- **Governing Spec:** [SPEC.md §5, §6.5–§6.6, §7](../SPEC.md#7-runtimeconfig-sourdough_data_dirconfigjson-specification) · [Core OS Design](core-os-design.md)
- **Deliverables:** `src/sourdough/runtime/config.py` (`RuntimeConfig`: Pydantic v2 `extra="forbid"`, `llm.rate_cards`, `sandbox_proxy`, `admin_ingress`, `base_hash` CAS, RFC 7396 Merge Patch + `replace_paths`, `SecretRef`, `__SOURDOUGH_REDACTED__` sentinel rejection, atomic persistence), `src/sourdough/runtime/secrets/` (`FileSecretStore`, `EnvSecretStore`, explicitly scoped `KeychainSecretStore`), and `src/sourdough/foundation/storage/` (`SQLAlchemy 2.0 Core + Alembic` 20-table schema across SQLite WAL & PostgreSQL + `WriterLease` `flock`).

### WP-P1.3 · `SandboxRuntime` (Port 1) & Fail-Closed Registry
- **Governing Spec:** [SPEC.md §6.2](../SPEC.md#62-port-1-sandboxruntime-srcsourdoughruntimesandbox) · [Agent Configuration](../employee/agent/configuration/compose/spec.md)
- **Deliverables:** `src/sourdough/runtime/sandbox/{protocol,openshell,docker,registry}.py` (8-method protocol, `no-stdin` `ExecRequest`, `OpenShellSandboxRuntime` default, `DockerSandboxRuntime` hardened OCI fallback via restricted socket proxy, fail-closed registry, `reconcile_instance(instance_id)`) and `tests/fakes/` + `tests/contracts/` suites.

### WP-P1.4 · Remote-First `RepoStore` (Port 2) & Single-Writer `/agent`
- **Governing Spec:** [SPEC.md §6.3, §8](../SPEC.md#63-port-2-repostore-srcsourdoughruntimerepos) · [Desk Reopen](../employee/agent/desk/reopen/spec.md) · [Desk Publish](../employee/agent/desk/publish/spec.md)
- **Deliverables:** `src/sourdough/runtime/repos/{protocol,github,git_sync,local_git,registry}.py` (env-only `GIT_CONFIG_*` auth, empty-repo bootstrap, non-destructive `conflict/{agent_id}/{shift_id}` recovery) and `src/sourdough/agent/{state_dir,sessions,consolidation}.py` (`AgentStateDir`, canonical JSONL sessions, scheduled `memory.consolidation_due` shift helper).

### WP-P1.5 · `EventTransport` (Port 6), `Event Router` & `Scheduler`, Dynamic Policy Engine & Collaboration
- **Governing Spec:** [Core OS Design §1–§4](core-os-design.md) · [SPEC.md §6.7](../SPEC.md#67-port-6-eventtransport-srcsourdoughruntimeevents)
- **Deliverables:** `src/sourdough/runtime/events/{protocol,sql,nats,registry}.py`, `src/sourdough/company/{agents,pause,audit}.py`, `src/sourdough/company/access/` (5-step pure evaluator, `Permissions Boundary`, non-escalating delegation + `Hypothesis` tests), `src/sourdough/company/{events,scheduler}/` (`EventRouter`, `TimerScheduler`, `InboxCoordinator` + `Hypothesis` lease/fencing tests), and `src/sourdough/company/collab/` (5 domain-neutral collaboration tables).

### WP-P1.6 · Strict DIP `external/` Connectors, `ConnectorService`, Corporate General Ledger & `usage_records`
- **Governing Spec:** [Core OS Design §5–§7](core-os-design.md)
- **Deliverables:** `src/sourdough/external/{mcp,http_webhook}.py` (strictly outside `company/`, zero `company/` imports, `entry_points("sourdough.connectors")` discovery), `src/sourdough/company/connectors/` (`ConnectorService`, OAuth 2.1 / `SecretStore` injection, SSRF protection, `connector_outbox` `Prepare -> Dispatch -> Finalize / Reconcile`, webhook verification, Read-Through view proxy), and `src/sourdough/company/ledger/` (3-table corporate General Ledger + `usage_records`, `billing_mode` separation, `Hypothesis` double-entry conservation tests).

### WP-P1.7 · Dual-Listener Control Plane Proxy (Port 3), CLI-First Adapters & 10-Step Shift Runner
- **Governing Spec:** [SPEC.md §6.4, §9](../SPEC.md#64-port-3-control-plane-proxy-srcsourdoughruntimegateway_httppy-codemodepy-git_proxypy-tokenspy) · [Harness Protocol](../employee/agent/harness/protocol.md) · [Core OS Design §8](core-os-design.md#8-execution-plane-dual-listener-proxy-isolation--deployment-parity-part-5--locked-adr-16)
- **Deliverables:** `src/sourdough/runtime/proxy/{server,tokens,codemode,llm,git}.py` (`:8000` `sandbox_proxy` with Code Mode Python SDK, Stateless Streamable HTTP `/mcp`, Per-Provider LLM Proxy with OAuth refresh lock, Git Smart HTTP Proxy with `pkt-line` policy; `:8080` `admin_ingress` for Board API, `/v1/webhooks/*`, `/v1/connectors/*/views/*`, `/healthz`), `src/sourdough/agent/runner.py` + thin CLI-first adapters (`codex_cli`, `claude_cli`, `gemini_cli`), `src/sourdough/company/{gateway,handlers/,dispatcher}.py` (`ActionGateway` + Startup Reconciliation).

---

## Phase 2 · Live Isolated Canaries & Shared `/company`

- **Governing Spec:** [SPEC.md §8, §10](../SPEC.md#10-falsifiable-qualification-matrix--phased-delivery) · [Harness Protocol §5](../employee/agent/harness/protocol.md#5-qualification-ladder)
- **Deliverables:** Shared `/company` checkout with employee Git authorship, feature-branch enforcement, Gateway-gated `company.publish` + `team.situation`, co-located two-instance `docker-compose.yml` live `OpenShell` / `Docker` canary suite (verifying TCP denial from Plane 2 to `:8080`), and lightweight-tier live model continuity check.

---

## Phase 3 · Optional Board Client UI (`apps/client/`)

- **Governing Spec:** [SPEC.md ADR-07](../SPEC.md#adr-07-headless-control-plane-api-first-presentation-tier-deferred) · [Client Architecture](../client/architecture.md) · [Client Build Contract](../client/build.md)
- **Owning Specs:**
  - [client/control-plane/bridge-and-auth](../client/control-plane/bridge-and-auth/spec.md) · [projections](../client/control-plane/projections/spec.md) · [commands-and-events](../client/control-plane/commands-and-events/spec.md) · [paper-boundary](../client/control-plane/paper-boundary/spec.md)
  - [client/commands/submit](../client/commands/submit/spec.md) · [client/governance/ceo-direct-line](../client/governance/ceo-direct-line/spec.md) · [approvals-and-custody](../client/governance/approvals-and-custody/spec.md)
  - [client/inspect/present](../client/inspect/present/spec.md) · [screens](../client/inspect/screens/spec.md) · [investment-panel](../client/inspect/investment-panel/spec.md) · [office-floor-map](../client/inspect/office-floor-map/spec.md) · [flow-observability](../client/inspect/flow-observability/spec.md)
  - [client/design-system/tokens-and-layout](../client/design-system/tokens-and-layout/spec.md) · [yogurt-components](../client/design-system/yogurt-components/spec.md)

---

## Phase 4 · Cluster & Cloud Deployment Packs

- **Governing Spec:** [SPEC.md §4, §6.1](../SPEC.md#61-port-portability-matrix)
- **Deliverables:** `deploy/cloud/k8s/` (Kubernetes manifests/Helm, `PostgreSQL` `StateStore`, `NATS JetStream`, External Secrets `/run/secrets/*`, `OpenShell` K8s driver / Kubernetes Agent Sandbox CRD + `NetworkPolicy`) and `deploy/cloud/edge/` (Durable Actor SQLite, `CloudflareQueueTransport`, Cloud OCI Sandboxes, Git Artifact store).

---

## Subsystem Specifications (Core Company OS & Opt-In Quantitative Trading Workload)

### WP-D1 · Core Organization, Authority & Work Custody
- [organization/found-company/bootstrap](../company/systems/organization/found-company/bootstrap/spec.md) · [amend](../company/systems/organization/found-company/amend/spec.md)
- [organization/organize-work/staffing-decision](../company/systems/organization/organize-work/staffing-decision/spec.md) · [hire/issue-grant](../company/systems/organization/hire/issue-grant/spec.md) · [hire/onboard](../company/systems/organization/hire/onboard/spec.md)
- [organization/offboard/fence](../company/systems/organization/offboard/fence/spec.md) · [settle-custody](../company/systems/organization/offboard/settle-custody/spec.md)
- [authority/authorize-actor/bind](../company/systems/authority/authorize-actor/bind/spec.md) · [check](../company/systems/authority/authorize-actor/check/spec.md) · [revoke-access/retire](../company/systems/authority/revoke-access/retire/spec.md)
- [work/discover-work/decide](../company/systems/work/discover-work/decide/spec.md) · [activate](../company/systems/work/discover-work/activate/spec.md) · [continue-after-result](../company/systems/work/discover-work/continue-after-result/spec.md)
- [work/conversations/publish](../company/systems/work/conversations/publish/spec.md) · [notify](../company/systems/work/conversations/notify/spec.md) · [collaborate/handoff](../company/systems/work/collaborate/handoff/spec.md) · [respond](../company/systems/work/collaborate/respond/spec.md)
- [work/resume-work/supervise](../company/systems/work/resume-work/supervise/spec.md) · [recover-shift](../company/systems/work/resume-work/recover-shift/spec.md)

### WP-D2 · Core Resources, Connectors, Finance, Accounting & Operations
- [resources/company-assets/assign](../company/systems/resources/company-assets/assign/spec.md) · [transfer](../company/systems/resources/company-assets/transfer/spec.md) · [provision-resource/provision](../company/systems/resources/provision-resource/provision/spec.md)
- [connectors/connect-resource/register](../company/systems/connectors/connect-resource/register/spec.md) · [invoke](../company/systems/connectors/connect-resource/invoke/spec.md)
- [finance/capital-budget/allocate](../company/systems/finance/capital-budget/allocate/spec.md) · [reserve-spend](../company/systems/finance/capital-budget/reserve-spend/spec.md) · [treasury/forecast](../company/systems/finance/treasury/forecast/spec.md)
- [accounting/general-ledger/post-journal](../company/systems/accounting/general-ledger/post-journal/spec.md) · [accounting-close/reconcile-period](../company/systems/accounting/accounting-close/reconcile-period/spec.md)
- [operations/work-timeline/read](../company/systems/operations/work-timeline/read/spec.md) · [monitor-company/incident](../company/systems/operations/monitor-company/incident/spec.md) · [restore-company/restore](../company/systems/operations/restore-company/restore/spec.md) · [manage-change/activate](../company/systems/operations/manage-change/activate/spec.md) · [request-maintenance/track](../company/systems/operations/request-maintenance/track/spec.md)

### WP-D3 · Agent Execution, `/agent` Custody, Adapters & Learning
- [configuration/compose](../employee/agent/configuration/compose/spec.md) · [desk/reopen](../employee/agent/desk/reopen/spec.md) · [desk/publish](../employee/agent/desk/publish/spec.md)
- [harness/adapters/register](../employee/agent/harness/adapters/register/spec.md) · [qualify](../employee/agent/harness/adapters/qualify/spec.md)
- [harness/execute/context-pack](../employee/agent/harness/execute/context-pack/spec.md) · [tool-turn](../employee/agent/harness/execute/tool-turn/spec.md) · [settle-run](../employee/agent/harness/execute/settle-run/spec.md)
- [learning/evaluate/run-trials](../employee/agent/learning/evaluate/run-trials/spec.md) · [methods/distill](../employee/agent/learning/methods/distill/spec.md) · [methods/evaluate](../employee/agent/learning/methods/evaluate/spec.md)

### WP-D4 · Quantitative Trading Workload: Investments & Execution Tiers *(External Connector Profile)*
- [investments/market-snapshot/snapshot](../company/profiles/quant/investments/market-snapshot/snapshot/spec.md) · [research/decision-note](../company/profiles/quant/investments/research/decision-note/spec.md) · [experiment](../company/profiles/quant/investments/research/experiment/spec.md) · [compare-operating-revisions](../company/profiles/quant/investments/research/compare-operating-revisions/spec.md)
- [investments/backtest/replay](../company/profiles/quant/investments/backtest/replay/spec.md) · [portfolio-target/adopt](../company/profiles/quant/investments/portfolio-target/adopt/spec.md) · [strategy/register](../company/profiles/quant/investments/strategy/register/spec.md) · [activate](../company/profiles/quant/investments/strategy/activate/spec.md)
- [trading/paper-account/bind](../company/profiles/quant/trading/paper-account/bind/spec.md) · [execution-environment/bind](../company/profiles/quant/trading/execution-environment/bind/spec.md) · [launch](../company/profiles/quant/trading/execution-environment/launch/spec.md) · [qualify-engine](../company/profiles/quant/trading/execution-environment/qualify-engine/spec.md)
- [trading/admit-intent/reserve](../company/profiles/quant/trading/admit-intent/reserve/spec.md) · [continue-execution](../company/profiles/quant/trading/admit-intent/continue-execution/spec.md) · [board-control/apply-control](../company/profiles/quant/trading/board-control/apply-control/spec.md)
- [trading/simulated-venue/orders](../company/profiles/quant/trading/simulated-venue/orders/spec.md) · [live-paper/run](../company/profiles/quant/trading/live-paper/run/spec.md) · [cancel-order/cancel](../company/profiles/quant/trading/cancel-order/cancel/spec.md) · [recover-order/reconcile](../company/profiles/quant/trading/recover-order/reconcile/spec.md) · [reconcile-external](../company/profiles/quant/trading/recover-order/reconcile-external/spec.md) · [venue-qualification/observe](../company/profiles/quant/trading/venue-qualification/observe/spec.md) · [testnet](../company/profiles/quant/trading/venue-qualification/testnet/spec.md)

### WP-D5 · Quantitative Trading Workload: Fund Books & Economics
- [fund-books/book-fills/post](../company/profiles/quant/fund-books/book-fills/post/spec.md) · [journal-source](../company/profiles/quant/fund-books/book-fills/journal-source/spec.md) · [decision-trace/project](../company/profiles/quant/fund-books/decision-trace/project/spec.md)
- [fund-books/fund-economics/reconcile-sources](../company/profiles/quant/fund-books/fund-economics/reconcile-sources/spec.md) · [total-return](../company/profiles/quant/fund-books/fund-economics/total-return/spec.md) · [close-period](../company/profiles/quant/fund-books/fund-economics/close-period/spec.md) · [projection](../company/profiles/quant/fund-books/fund-economics/projection/spec.md)

### WP-D6 · Cross-Domain Acceptance Qualification
- [acceptance/episodes](../acceptance/episodes.md) · [first-shift](../acceptance/first-shift/spec.md) · [hired-agent-continuity](../acceptance/hired-agent-continuity/spec.md) · [execution-parity](../acceptance/execution-parity/spec.md) · [net-return](../acceptance/net-return/spec.md) · [recursive-learning](../acceptance/recursive-learning/spec.md)

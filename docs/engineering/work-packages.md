# Development Work Packages & Specification Ownership

Document Class: **Normative Work-Package Map** · [System Specification (`SPEC.md`)](../SPEC.md) · [Development Roadmap](development-roadmap.md) · [Implementation Architecture](implementation-architecture.md) · [Feature Boundaries](feature-boundaries.md)

Each work package below maps concrete deliverables to its authoritative specification and verification boundary. Platform infrastructure packages (`WP-P1`..`WP-P4`) establish the 3-Plane / 5-Port runtime; domain and acceptance packages (`WP-D1`..`WP-D6`) qualify organizational and `trading` domain outcomes on top of that runtime.

---

## Phase 1 · Core 5-Port Runtime & Immutable OCI Packaging

### WP-P1.1 · Dependency Supply Chain & Immutable OCI Packaging
- **Governing Spec:** [SPEC.md §4](../SPEC.md#4-packaging-storage-layout--multi-instance-isolation) · [Implementation Architecture §1, §3](implementation-architecture.md)
- **Deliverables:** `pyproject.toml` core/optional extras (`mcp`, `uvicorn`, `openshell`, `docker`, `github`), hash-pinned `requirements-dev.lock`, `deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`, `deploy/docker-compose.yml`, `deploy/.env.example`, and `SOURDOUGH_DATA_DIR` directory/lock layout.

### WP-P1.2 · `RuntimeConfig` & Pluggable `SecretStore` (Port 5)
- **Governing Spec:** [SPEC.md §6.6, §7](../SPEC.md#7-runtimeconfig-sourdough_data_dirconfigjson-specification)
- **Deliverables:** `src/sourdough/runtime/config.py` (Pydantic v2 `extra="forbid"`, `base_hash` SHA-256 CAS, RFC 7396 Merge Patch + `replace_paths`, `SecretRef`, `__SOURDOUGH_REDACTED__` sentinel rejection, atomic persistence), `config.get` / `config.patch` Control Plane routes, and `src/sourdough/company/vault.py` (`FileSecretStore`, `EnvSecretStore`, explicitly scoped `KeychainSecretStore`).

### WP-P1.3 · `SandboxRuntime` (Port 1) & Fail-Closed Registry
- **Governing Spec:** [SPEC.md §6.2](../SPEC.md#62-port-1-sandboxruntime-srcsourdoughruntimesandbox) · [Agent Configuration](../employee/agent/configuration/compose/spec.md)
- **Deliverables:** `src/sourdough/runtime/sandbox/{protocol,openshell,docker,registry}.py` (8-method protocol, `no-stdin` `ExecRequest`, `OpenShellSandboxRuntime` default, `DockerSandboxRuntime` hardened OCI fallback, fail-closed registry, `reconcile_instance(instance_id)`) and `tests/fakes/` test doubles.

### WP-P1.4 · Remote-First `RepoStore` (Port 2), Single-Writer `/desk` & Derived `MemoryIndex`
- **Governing Spec:** [SPEC.md §6.3, §8](../SPEC.md#63-port-2-repostore-srcsourdoughruntimerepos) · [Desk Reopen](../employee/agent/desk/reopen/spec.md) · [Desk Publish](../employee/agent/desk/publish/spec.md)
- **Deliverables:** `src/sourdough/runtime/repos/{protocol,github,git_sync,local_git,registry}.py` (env-only `GIT_CONFIG_*` auth, empty-repo bootstrap, non-destructive `conflict/{agent_id}/{run_id}` branch recovery), `src/sourdough/agent/{desk,sessions,dreamer}.py` (`AgentStateDir`, legacy `.harness/` migration, Consolidation Shift), and `src/sourdough/company/memory_index.py` (derived FTS5 search index).

### WP-P1.5 · Control Plane Proxy (Port 3), Code Mode, MCP, Git Proxy & 10-Step Shift Runner
- **Governing Spec:** [SPEC.md §6.4, §9](../SPEC.md#64-port-3-control-plane-proxy-srcsourdoughruntimegateway_httppy-codemodepy-git_proxypy-tokenspy) · [Harness Protocol](../employee/agent/harness/protocol.md)
- **Deliverables:** `src/sourdough/runtime/{tokens,codemode,git_proxy,gateway_http}.py` (`ShiftTokenRegistry`, Code Mode `/v1/gateway/*`, Streamable HTTP `/mcp`, `/v1/llm/*`, Git Proxy (Git Smart HTTP) `/v1/git/*` with pkt-line ref policy, `bind_host` vs `advertised_url`), `src/sourdough/agent/runner.py` + `adapters/{codex_cli,gemini_cli,proxy_http}.py`, `src/sourdough/company/dispatcher.py` Startup Reconciliation, and retirement of legacy UDS/stdio/per-CLI confinement wrappers.

---

## Phase 2 · Live Isolated Canaries & Shared `/workspace`

- **Governing Spec:** [SPEC.md §8, §10](../SPEC.md#10-falsifiable-qualification-matrix--phased-delivery) · [Harness Protocol §5](../employee/agent/harness/protocol.md#5-qualification-ladder)
- **Deliverables:** Shared `/workspace` checkout with employee Git authorship, feature-branch enforcement, Gateway-gated `workspace.publish` + `team.situation`, co-located two-instance `docker-compose.yml` live `OpenShell` / `Docker` canary suite, and lightweight-tier live model continuity check.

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
- **Deliverables:** `deploy/cloud/k8s/` (Kubernetes manifests/Helm, `PostgreSQL` `StateStore`, mounted KMS/Vault secrets, `OpenShell` cluster workspace) and `deploy/cloud/edge/` (Durable Actor SQLite, Cloud OCI Sandboxes, Git Artifact store).

---

## Domain & Subsystem Specifications (Core Company OS & `trading` Plugin)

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

### WP-D3 · Agent Execution, Desk, Adapters & Learning
- [configuration/compose](../employee/agent/configuration/compose/spec.md) · [desk/reopen](../employee/agent/desk/reopen/spec.md) · [desk/publish](../employee/agent/desk/publish/spec.md)
- [harness/adapters/register](../employee/agent/harness/adapters/register/spec.md) · [qualify](../employee/agent/harness/adapters/qualify/spec.md)
- [harness/execute/context-pack](../employee/agent/harness/execute/context-pack/spec.md) · [tool-turn](../employee/agent/harness/execute/tool-turn/spec.md) · [settle-run](../employee/agent/harness/execute/settle-run/spec.md)
- [learning/evaluate/run-trials](../employee/agent/learning/evaluate/run-trials/spec.md) · [methods/distill](../employee/agent/learning/methods/distill/spec.md) · [methods/evaluate](../employee/agent/learning/methods/evaluate/spec.md)

### WP-D4 · Trading Domain: Investments & Execution Tiers
- [investments/market-snapshot/snapshot](../company/profiles/quant/investments/market-snapshot/snapshot/spec.md) · [research/decision-note](../company/profiles/quant/investments/research/decision-note/spec.md) · [experiment](../company/profiles/quant/investments/research/experiment/spec.md) · [compare-operating-revisions](../company/profiles/quant/investments/research/compare-operating-revisions/spec.md)
- [investments/backtest/replay](../company/profiles/quant/investments/backtest/replay/spec.md) · [portfolio-target/adopt](../company/profiles/quant/investments/portfolio-target/adopt/spec.md) · [strategy/register](../company/profiles/quant/investments/strategy/register/spec.md) · [activate](../company/profiles/quant/investments/strategy/activate/spec.md)
- [trading/paper-account/bind](../company/profiles/quant/trading/paper-account/bind/spec.md) · [execution-environment/bind](../company/profiles/quant/trading/execution-environment/bind/spec.md) · [launch](../company/profiles/quant/trading/execution-environment/launch/spec.md) · [qualify-engine](../company/profiles/quant/trading/execution-environment/qualify-engine/spec.md)
- [trading/admit-intent/reserve](../company/profiles/quant/trading/admit-intent/reserve/spec.md) · [continue-execution](../company/profiles/quant/trading/admit-intent/continue-execution/spec.md) · [board-control/apply-control](../company/profiles/quant/trading/board-control/apply-control/spec.md)
- [trading/simulated-venue/orders](../company/profiles/quant/trading/simulated-venue/orders/spec.md) · [live-paper/run](../company/profiles/quant/trading/live-paper/run/spec.md) · [cancel-order/cancel](../company/profiles/quant/trading/cancel-order/cancel/spec.md) · [recover-order/reconcile](../company/profiles/quant/trading/recover-order/reconcile/spec.md) · [reconcile-external](../company/profiles/quant/trading/recover-order/reconcile-external/spec.md) · [venue-qualification/observe](../company/profiles/quant/trading/venue-qualification/observe/spec.md) · [testnet](../company/profiles/quant/trading/venue-qualification/testnet/spec.md)

### WP-D5 · Trading Domain: Fund Books & Economics
- [fund-books/book-fills/post](../company/profiles/quant/fund-books/book-fills/post/spec.md) · [journal-source](../company/profiles/quant/fund-books/book-fills/journal-source/spec.md) · [decision-trace/project](../company/profiles/quant/fund-books/decision-trace/project/spec.md)
- [fund-books/fund-economics/reconcile-sources](../company/profiles/quant/fund-books/fund-economics/reconcile-sources/spec.md) · [total-return](../company/profiles/quant/fund-books/fund-economics/total-return/spec.md) · [close-period](../company/profiles/quant/fund-books/fund-economics/close-period/spec.md) · [projection](../company/profiles/quant/fund-books/fund-economics/projection/spec.md)

### WP-D6 · Cross-Domain Acceptance Qualification
- [acceptance/episodes](../acceptance/episodes.md) · [first-shift](../acceptance/first-shift/spec.md) · [hired-agent-continuity](../acceptance/hired-agent-continuity/spec.md) · [execution-parity](../acceptance/execution-parity/spec.md) · [net-return](../acceptance/net-return/spec.md) · [recursive-learning](../acceptance/recursive-learning/spec.md)

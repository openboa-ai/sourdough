# Development Work Packages & Specification Ownership

Document Class: **Normative Work-Package Map** · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Agent Internal Architecture](agent-design.md) · [Agent Interface & Admin API](interface-design.md) · [External Connectors & Data Sources](connector-design.md) · [AI-Native SDLC & Evals](eval-design.md) · [Development Roadmap](development-roadmap.md) · [Implementation Architecture](implementation-architecture.md) · [Code Standards](code-standards.md)

Each work package below maps concrete, single-slice PR deliverables to its authoritative specification and verification oracle.

---

## Phase 1A · Minimal Viable Control Plane, Strict DIP & Immutable OCI Packaging

### WP-P1.1 · Dependency Supply Chain, `foundation/contracts/`, Scrubbing, Telemetry & OCI Packaging
- **Governing Spec:** [SPEC.md §4](../SPEC.md#4-packaging-storage-layout--multi-instance-isolation) · [Implementation Architecture §1–§3](implementation-architecture.md) · [Code Standards](code-standards.md)
- **Deliverables:** `pyproject.toml` core/optional extras (`starlette`, `pydantic`, `httpx`, `uvicorn`, `sqlalchemy`, `alembic`, `croniter`, `structlog`, `opentelemetry-api`; extras `openshell`, `docker`, `github`, `mcp`, `postgres`, `nats`, `otel`), `src/sourdough/py.typed`, hash-pinned `requirements-dev.lock`, `src/sourdough/foundation/contracts/{sandbox,repos,state,secrets,events,execution,proxy,connector}.py`, `src/sourdough/foundation/{errors,scrubbing,telemetry}.py`, `src/sourdough/sdk/{cli,client}.py` (stdlib-only `sd` CLI & `sourdough_client`), `deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile` (bundling `acpx` + CLIs + `sd` CLI + `sourdough_client`), `deploy/docker-compose.yml` (two-network isolation, `:8000`/`:8080`, restricted Docker socket proxy, opt-in `--profile postgres`, `--profile nats`, `--profile otel`), `deploy/.env.example`, and `tests/unit/test_architecture.py` AST 3-tier import-boundary guard.

### WP-P1.2 · `RuntimeConfig`, `SecretStore` (`Port 4`) & `StateStore` (`Port 3` — Bounded-Context Stores)
- **Governing Spec:** [SPEC.md §5, §6.4–§6.5, §7](../SPEC.md#7-runtimeconfig-sourdough_data_dirconfigjson-specification) · [Core OS Design](core-os-design.md)
- **Deliverables:** `src/sourdough/foundation/config.py` (`RuntimeConfig`: Pydantic v2 `extra="forbid"`, single `repo` block, `llm.rate_cards`, `sandbox_proxy`, `admin_ingress`, `base_hash` CAS, RFC 7396 Merge Patch + `replace_paths`, `SecretRef`, `__SOURDOUGH_REDACTED__` rejection, atomic persistence), `src/sourdough/runtime/secrets/` (`FileSecretStore`, `EnvSecretStore`, explicitly scoped `KeychainSecretStore` + `tests/contracts/`), and `src/sourdough/foundation/storage/` (`SQLAlchemy 2.0 Core + Alembic` 19-table schema across SQLite WAL & PostgreSQL + `WriterLease` `flock` + bounded-context Store implementations, including `agents.{agent_dir,mission,adapter,provider}` and `board_state`).

### WP-P1.3 · `SandboxRuntime` (`Port 1`) & Single-Repo `RepoStore` (`Port 2`)
- **Governing Spec:** [SPEC.md §6.2–§6.3, §8](../SPEC.md#62-port-1-sandboxruntime-foundationcontractssandboxpy--runtimesandbox) · [Agent Interface & Admin API §1](interface-design.md#1-1-company--1-single-git-repository--strict-3-ssot-model-adr-22)
- **Deliverables:** `src/sourdough/runtime/sandbox/{openshell,docker,registry}.py` (7-method compute-only Protocol, `no-stdin` `ExecRequest`, `OpenShellSandboxRuntime` default, `DockerSandboxRuntime` hardened OCI fallback via restricted socket proxy, fail-closed registry, `reconcile_instance(instance_id)`), `src/sourdough/runtime/repos/{local_git,github,git_sync,registry}.py` (`LocalGitRepoStore` `/data/repo.git` default + `GitHubRepoStore` sharing Plane 1 bare cache & native `pre-receive` path/size gate, env-only `GIT_CONFIG_*` auth, empty-repo bootstrap, standard `git` CLI Shift-end safety net, non-destructive `conflict/<agent_id>/<shift_id>` recovery), and `tests/fakes/` + `tests/contracts/` suites.

### WP-P1.4 · Dual-Listener Control Plane Proxy, Unified `AcpAdapter` (`acpx --ttl 2`) & 10-Step Shift Runner
- **Governing Spec:** [SPEC.md §6.7, §9](../SPEC.md#67-dual-listener-control-plane-proxy-srcsourdoughruntimeproxy) · [Agent Internal Architecture](agent-design.md) · [Agent Interface & Admin API §2–§4](interface-design.md) · [Shift Protocol](shift-protocol.md) · [Core OS Design §8](core-os-design.md#8-execution-plane-dual-listener-proxy-isolation--deployment-parity-part-5--locked-adr-16)
- **Deliverables:** `src/sourdough/runtime/proxy/{server,tokens,actions,llm,git}.py` (`:8000` `sandbox_proxy` with Stateless JSON Actions `/v1/actions*`, Per-Provider LLM Proxy with OAuth refresh lock, single-repo Git Smart HTTP Proxy `/v1/git/repo.git/*` with native `pre-receive` gate; `:8080` `admin_ingress` with RFC 9457, cursor pagination, SSE `/v1/admin/events/stream`, `POST /v1/admin/actions/call`, `/v1/webhooks/*`, `/v1/connectors/*/views/*`, `/healthz` wired solely via `foundation/contracts/proxy.py`), `src/sourdough/agent/{state_dir,sessions,consolidation,runner}.py` + unified `src/sourdough/agent/adapters/acp.py` (`acpx --ttl 2`, zero `--mcp-config`, Layer 1 + 4 `SKILL.md` out-of-repo staging, warm `resume -> load -> fresh`, 3-mode Steer, disabled CLI local auto-memory, idle-skip + anti-wipeout Consolidation gates), `src/sourdough/company/dispatcher.py` (invoking `ShiftRunner` Protocol + Startup Reconciliation), and `src/sourdough/{server,cli}.py` Composition Root & thin `:8080` operator CLI.

---

## Phase 1B · Complete 19-Table Core Company OS

### WP-P1.5 · Dynamic Policy Engine, `Operational Pause`, `EventTransport` (`Port 5`) & Event Spine
- **Governing Spec:** [Core OS Design §1–§3](core-os-design.md) · [SPEC.md §6.6](../SPEC.md#66-port-5-eventtransport-foundationcontractseventspy--runtimeevents)
- **Deliverables:** `src/sourdough/runtime/events/{sql,nats,registry}.py` (+ `tests/contracts/`), `src/sourdough/company/{agents,pause,audit}.py`, `src/sourdough/company/access/` (5-step pure evaluator, `Permissions Boundary`, non-escalating delegation + `Hypothesis` tests), and `src/sourdough/company/{events,scheduler}/` (`EventRouter`, `TimerScheduler`, `InboxCoordinator` + `Hypothesis` lease/fencing tests).

### WP-P1.6 · Domain-Neutral Work-Centric Collaboration Layer (`ActionGateway` 25-Action Catalog + 3 Tables)
- **Governing Spec:** [Core OS Design §4](core-os-design.md#4-domain-neutral-work-centric-collaboration-layer-part-2--locked-adr-41adr-44-supersedes-adr-12) · [Agent Internal Architecture §4](agent-design.md#4-operational-hygiene-subagent-layering--4-tier-self-modification-safety-adr-20) · [Agent Interface & Admin API §3](interface-design.md#3-workflow-consolidated-25-action-catalog--self-correcting-error-contract-adr-24-adr-41adr-44)
- **Deliverables:** `src/sourdough/company/{gateway,handlers/}` (`ActionGateway` admission pipeline, 25 workflow-consolidated Core actions, cursor pagination, `concise` mode, `--dry-run`, 11 canonical error codes + fuzzy command steering, intra-shift Tool-Repeat Guard `>= 3 -> thrashing_detected`) and `src/sourdough/company/collab/` (`work_items` with `idempotency_key` & CAS `version`, `work_entries` with `idempotency_key` & elicitation/outcomes, acyclic `work_relations` emitting `work.unblocked`).

### WP-P1.7 · Strict DIP `external/` Connectors, `ConnectorService`, Corporate Ledger, `usage_records` & Day-0 `sourdough init` / `export`
- **Governing Spec:** [Core OS Design §5–§7](core-os-design.md) · [Agent Internal Architecture §5](agent-design.md#5-role-free-founding-team-starter-kit-adr-21) · [Agent Interface & Admin API §4](interface-design.md#4-8080-admin-api-operator-cli-parity--idempotent-day-0-sourdough-init--export-adr-25) · [External Connectors & Data Sources](connector-design.md)
- **Deliverables:** `src/sourdough/external/{mcp,http_webhook}.py` (strictly outside `company/`, zero `company/` imports: `McpConnectorAdapter` with SHA-256 schema pinning, lean `<= 150`-LOC `HttpWebhookAdapter` with Standard Webhooks/Stripe/GitHub HMAC & key rotation, `entry_points("sourdough.connectors")` discovery + `tests/contracts/`), `src/sourdough/company/connectors/` (`ConnectorService`, atomic resolve-and-pin SSRF `HttpClient`, OAuth 2.1 / `SecretStore` injection, `connector_outbox` with `request_hash` fingerprinting, bounded 35-LOC LRU+TTL Read-Through view cache with `stale-while-error`, `untrusted_external` framing), `src/sourdough/company/ledger/` (3-table Corporate General Ledger + `usage_records`, `billing_mode` separation, neutral `financial.settled` settlement schema, `Hypothesis` conservation tests), `src/sourdough/company/admin/` (`AdminHandler`, idempotent `bootstrap` & secret-free `export`), and `templates/founding/` (external role-free Executive + Finance/Accounting SoD starter bundle).

---

## Phase 2 · Live Isolated Canaries, Shared Collaboration & Async `evals/` MVE

- **Governing Spec:** [SPEC.md §8, §10](../SPEC.md#10-falsifiable-qualification-matrix--phased-delivery) · [AI-Native SDLC & Evals](eval-design.md) · [Shift Protocol §5](shift-protocol.md#5-qualification-ladder)
- **Deliverables:** Multi-agent `work/<id>/<slug>` collaboration in `/repo` with employee Git authorship, native `pre-receive` path enforcement, `ActionGateway`-gated `company.publish` (`propose`/`merge` on `LocalGitRepoStore` & PR/CI on `GitHubRepoStore`) + `company.status`, co-located two-instance `docker-compose.yml` live `OpenShell` / `Docker` canary suite (verifying TCP denial from Plane 2 to `:8080` and `403` sibling write denial), lightweight-tier live model continuity check, and the lean non-blocking black-box `evals/` MVE (`0` `src/sourdough/` imports: 3–5 crisp binary scenarios + `evals/simulators/` + `--max-cost-usd`/`--max-turns` caps + `report.json`).

---

## Phase 3 · Optional Board Client UI (`apps/client/`) & Native Desktop Host (`apps/desktop/`)

### WP-P3.1 · `:8080` Admin Readiness, Live SSE, Repo Audit, Shift Transcripts, Steer & Connector Host
- **Governing Spec:** [Board Client & `:8080` Observability (`ADR-32`..`ADR-34`, `REQ-UI-03`..`08`)](client-design.md) · [Agent Interface & Admin API §4](interface-design.md#4-8080-admin-api-operator-cli-parity--idempotent-day-0-sourdough-init--export-adr-25) · [External Connectors](connector-design.md)
- **Deliverables:** `:8080` CORS & optional constant-time `SOURDOUGH_ADMIN_TOKEN` Bearer guard, optional static SPA hosting (`SOURDOUGH_CLIENT_DIST`), `AdminEventHub` live SSE (`/v1/admin/events/stream`, 500-event ring, `Last-Event-ID` replay, 15s heartbeat), `/v1/admin/repos/{files,file,log,diff}` & `POST /v1/admin/repos/agents/{id}/rollback`, `/v1/admin/shifts` & `/v1/admin/shifts/{id}/transcript`, `POST /v1/admin/agents/{id}/steer`, opaque multi-header & HMAC `AuthContext`, shared `src/sourdough/external/webhook_verify.py`, `GET /v1/admin/connectors/catalog`, universal `static_actions()` restart hydration, and `POST /v1/admin/connectors/{name}/reconcile`.

### WP-P3.2 · `apps/client/` React 19 + `@openboa/yogurt` Board Client SPA
- **Governing Spec:** [Board Client & `:8080` Observability (`ADR-31`, `ADR-34`, `REQ-UI-01`..`10`)](client-design.md) · [SPEC.md ADR-07](../SPEC.md#adr-07-headless-control-plane-api-first-presentation-tier-deferred)
- **Deliverables:** Decoupled `@openboa/yogurt` (`0.2.0`) + `@ui-sdk/react` SPA with local/remote HTTPS connection manager, Day-0 Founding Wizard, Chairman ↔ Executive `Company` workspace, autonomous observability surfaces (`Briefings`, `Work`, first-class `Apps` with generic `apps/client/src/external/` `ADR-28` Read-Through widgets, `Finance`, `Repository` with Shift Transcript Drawer & `/repo` Explorer, and quiet `System` with schema-driven `Settings`, `audit_log`, `export`), `Cmd+K` palette, Light/Dark toggle, Vitest suite, and live Light/Dark Desktop & Mobile visual verification.

### WP-P3.3 · `apps/desktop/` Attach-First Native SDK Zig WebView Host
- **Governing Spec:** [Board Client & `:8080` Observability (`ADR-32`, `REQ-UI-01`, `REQ-UI-03`, `REQ-UI-10`)](client-design.md)
- **Deliverables:** Native SDK (`app.zon`, `build.zig`, `build.zig.zon`, `src/main.zig`, `README.md`) bundling `../client/dist` (`zero://app`, `web_engine = "system"`, strict origin pinning, `restore_state = true`, dev HMR support) verified via `zig build test`, release build, and live attach to a local `:8080` Control Plane.

---

## Phase 4 · Cluster & Cloud Deployment Packs

- **Governing Spec:** [SPEC.md §4, §6.1](../SPEC.md#61-port-portability-matrix)
- **Deliverables:** `deploy/cloud/k8s/` (Kubernetes manifests/Helm, `PostgreSQL` `StateStore`, `NATS JetStream`, External Secrets `/run/secrets/*`, `OpenShell` K8s driver / Kubernetes Agent Sandbox CRD + `NetworkPolicy`) and `deploy/cloud/edge/` (Durable Actor SQLite, `CloudflareQueueTransport`, Cloud OCI Sandboxes, Git Artifact store).

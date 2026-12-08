# Package Topology & Naming Canon

**Purpose:** Keep Sourdough structurally acyclic, testable offline at `$0`, and simple at any scale by enforcing strict 3-Tier Dependency Inversion across packages and naming every module after its bounded context.

---

## 1. Strict Three-Tier Acyclic DIP (`tests/unit/test_architecture.py`)

```mermaid
flowchart TB
  T2["Tier 2 · Composition & Entrypoints\nserver.py · composition.py · cli.py"]
  subgraph T1["Tier 1 · Mutually Disjoint Domain & Adapter Packages (Zero Cross-Imports)"]
    COMP["company/\nCompany OS Kernel"]
    AGT["agent/\nHarness, Receipts, Dreaming"]
    RT["runtime/\n5 Ports + Dual-Listener Proxy"]
    EXT["external/\nZero-Secret, Zero-Net Connector Drivers"]
  end
  T0["Tier 0 · foundation/\nContracts (Protocols) · Config · Errors · Scrubbing · Telemetry · storage/"]
  SDK["Independent Stdlib Package · sdk/\nsd CLI · sourdough_client (Zero Plane 1 Imports)"]

  T2 --> COMP & AGT & RT & EXT & T0
  COMP --> T0
  AGT --> T0
  RT --> T0
  EXT --> T0
```

### Mechanically Enforced Boundary Rules
1. **Tier 0 (`foundation/`):** Stdlib + `pydantic` + `structlog` + `opentelemetry-api`. Database drivers (`sqlalchemy`/`alembic`) are allowed **strictly inside `foundation/storage/`**; OTLP SDK exporters lazily inside `foundation/telemetry.py`.
2. **Tier 1 (`runtime/`, `agent/`, `company/`, `external/`):** **100% mutually disjoint**—zero imports between any two Tier 1 packages. `external/` may import ONLY `foundation/contracts/` (except `secrets`), `foundation/errors.py`, and `pydantic` (never `httpx`, `urllib`, `socket`, `subprocess`, or `SecretStore`).
3. **Tier 2 (`server.py`, `composition.py`, `cli.py`):** Single Composition Root (`server.py` + `composition.py`) wiring all Tier 1 packages and `entry_points("sourdough.connectors")` via staged constructor injection (zero post-construction `set_*` mutation hooks; `composition.py` stays strictly acyclic). Operator `cli.py` talks strictly over `:8080` and never imports `server.py`, `composition.py`, or DB drivers.
4. **Independent `sdk/` (`src/sourdough/sdk/`):** 100% Python stdlib, zero Plane 1 imports, packaged cleanly into Plane 2 sandboxes.
5. **Zero-Backdoor `evals/`:** Zero imports from `src/sourdough/` anywhere in `evals/`.

---

## 2. Cohesive Bounded-Context Package Layout

Every module is organized by bounded context under cohesion-preserving size ceilings (`<= 700` LOC standard / `<= 450` LOC thin adapter, zero `*_ops.py` or `*_inputs.py` shard files, zero post-construction `set_*` wiring hooks):

| Cohesive Package | Modules | Owned Bounded Context |
|---|---|---|
| **`company/work/`** | `models.py`, `transitions.py`, `events.py`, `board.py`, `entries.py`, `outcomes.py`, `publish.py` | Work Graph, CAS, 5-kind entries & outcomes, Plane 1 Merge Gate & branch verification |
| **`company/admin/`** | `bootstrap.py`, `overview.py`, `operations.py`, `recovery.py`, `oauth.py`, `handler.py` | Bootstrap & portable export, board overview & SSE hub, audit/production operations, recovery/repo views, OAuth PKCE, admin facade |
| **`company/dispatch/`** | `dispatcher.py`, `consolidation.py`, `context_vm.py`, `wake_context.py` | Shift FSM & settlement, consolidation & shift input builders, durable Context VM, bounded Wake Context |
| **`company/governance/`** | `policy.py`, `policy_service.py`, `agents.py`, `identity.py`, `pause.py`, `audit.py` | Pure clock-free/role-free Policy Engine & delegation, policy service, agent lifecycle & executive charter, identity catalog, external Operational Pause, immutable audit log |
| **`company/connectors/`** | `app_view_manifest.py`, `app_views.py`, `auth.py`, `catalog.py`, `composite.py`, `discovery.py`, `http_client.py`, `ingress.py`, `oauth_tokens.py`, `outbox.py`, `plugin_loader.py`, `service.py`, `startup_reconcile.py`, `stream_runner.py`, `sync.py`, `transport.py`, `view_cache.py` | Composable 3-channel orchestration, `SsrfPooledTransport` + resilience/pace caps, Plane 1 `AppViewRegistry`, transactional outbox, signed webhook ingress, sync/pinning, durable SSE cursors, view cache, plugin discovery |
| **`company/scorecard.py`** | `scorecard.py` | Coverage-tracked execution scorecard (planned expansion into `company/intelligence/` in [RFC 04](rfcs/04-validation-governance-readiness-and-signals.md)) |
| **`server.py` + `composition.py`** | `server.py`, `composition.py` | Staged immutable Composition Root builders (zero post-construction setters) |
| **`runtime/sandbox/`** | `docker.py`, `docker_exec.py`, `docker_http.py`, `openshell.py`, `registry.py` | `HttpDockerClient` over restricted `socket_proxy_url` and OpenShell driver |
| **`runtime/repos/`** | `local_git.py`, `github.py`, `pre_receive.py`, `protected_paths.py`, `skill_gate.py`, `verify_branch.py`, `git_sync.py`, `git_reconcile.py`, `direct_write.py`, `branches.py`, `registry.py` | Local bare Git store, `httpx`-backed `GitHubRepoStore`, and native `pre-receive` gate |
| **`runtime/proxy/`** | `server.py`, `actions.py`, `llm.py`, `llm_usage.py`, `llm_auth.py`, `llm_codec.py`, `llm_refreshers.py`, `admin.py`, `admin_audit.py`, `admin_connectors.py`, `admin_production.py`, `admin_schemas.py`, `admin_schemas_connectors.py`, `admin_schemas_ops.py`, `admin_security.py`, `body.py`, `git.py`, `tokens.py` | Thin Starlette `:8000` `sandbox_proxy` + FastAPI `:8080` `admin_ingress` with typed Pydantic v2 schemas and deterministic OpenAPI 3.1 export |

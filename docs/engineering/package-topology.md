# Package Topology & Naming Canon

**Purpose:** Keep Sourdough structurally acyclic, testable offline at `$0`, and simple at any scale by enforcing strict 3-Tier Dependency Inversion across packages and naming every module after its bounded context.

---

## 1. Strict Three-Tier Acyclic DIP (`tests/unit/test_architecture.py`)

```mermaid
flowchart TB
  T2["Tier 2 · Composition & Entrypoints\nserver.py · server_wiring.py · cli.py"]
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
2. **Tier 1 (`runtime/`, `agent/`, `company/`, `external/`):** **100% mutually disjoint**—zero imports between any two Tier 1 packages. `external/` may import ONLY `foundation/contracts/` and `pydantic` (never `httpx`, `urllib`, `socket`, or `SecretStore`).
3. **Tier 2 (`server.py`, `server_wiring.py`, `cli.py`):** Single Composition Root (`server.py` + `server_wiring.py`) wiring all Tier 1 packages and `entry_points("sourdough.connectors")`. Operator `cli.py` talks strictly over `:8080` and never imports `server.py` or DB drivers.
4. **Independent `sdk/` (`src/sourdough/sdk/`):** 100% Python stdlib, zero Plane 1 imports, packaged cleanly into Plane 2 sandboxes.
5. **Zero-Backdoor `evals/`:** Zero imports from `src/sourdough/` anywhere in `evals/`.

---

## 2. Clean-Slate Module Consolidation Target ([RFC 01](rfcs/01-core-hardening-and-clean-naming.md))

To eliminate historical shard files (`*_ops.py`, `*_inputs.py`, `server_wiring.py`), post-construction `set_*` hooks, and milestone test names (`test_wave*`/`test_phase*`), Sourdough is consolidating toward cohesive bounded-context packages that mirror this Wiki 1:1:

| Current Package / Shards | Target Cohesive Package | Owned Bounded Context |
|---|---|---|
| `company/collab/` (9 files) | `company/work/` (4 files) | Work Graph, CAS, 5-kind Validation, Information Wall, Plane 1 Merge Gate |
| `company/connectors/` (14 files) | `company/connectors/` (6 files) | SSRF Pool, OAuth, Outbox + Pace Caps, Ingress, `AppViewRegistry`, Facade |
| `company/admin/` (10 files) | `company/admin/` (4 files) | Bootstrap/Export, Overview, Ops, Handler + SSE Hub |
| `company/dispatcher*` + `context_vm` + `wake_context` | `company/dispatch/` (2 files) | Shift FSM + Shift-Sticky Router, Durable ContextVM + Wake Context |
| `company/access/` + `agents` + `pause` + `audit` | `company/governance/` (4 files) | 6-Step `require_approval` Policy Engine, Agents, Pause, Audit |
| `company/scorecard.py` | `company/intelligence/` (3 files) | Company Readiness, Effectiveness v2, Qualitative Signals RSI |
| `server.py` + `server_wiring.py` | `server.py` + `composition.py` | Immutable staged builders (zero post-construction setters, zero milestone names) |
| `runtime/sandbox/docker*` | `runtime/sandbox/docker.py` + `docker_exec.py` | Single `HttpDockerClient` path over restricted `socket_proxy_url` |
| `runtime/proxy/` (16 files) | `runtime/proxy/` (8 files) | `:8000` thin Starlette + `:8080` FastAPI OpenAPI |

# Sourdough v2 Master Architecture Specifications (`docs/engineering/rfcs/`)

This directory holds **pre-implementation architectural specifications** (`Status: Proposed`) defining Sourdough v2's complete target system—covering multi-tenant platform architecture, Open-Core repository layout, PostgreSQL data contracts, 100% GitHub custody, workload identity and multi-projection brokering, three-part financial controls, hybrid compute and deployment adapters, proactive always-on execution, company intelligence, the four-surface living web experience, and deterministic testing.

## Mandatory Lifecycle Rule (1:1 Parity Fold-and-Delete on Merge)

1. Every specification file in this directory (other than this `README.md`) MUST declare `- **Status:** Proposed` in its header.
2. As each vertical milestone lands code and tests on `main`, the merging PR MUST:
   - Promote the implemented contracts directly into the owning evergreen wiki pages listed in the **Target 17-Page Evergreen Wiki Map** below;
   - Retire superseded legacy docs and decision stubs whose underlying subsystems were deleted;
   - **Delete** the completed specification file from `docs/engineering/rfcs/`.
3. `.github/scripts/check_docs.py` enforces this lifecycle, link/anchor integrity, and AST-to-doc parity on every PR.

---

## Architecture Thesis

Sourdough v2 is a **domain-neutral, multi-tenant Autonomous Company Operating System**. A single human account owns or joins any number of independent autonomous companies (organizations) through a switch-only single-company interface. Each company operates continuously and proactively over **100% GitHub institutional custody**, **PostgreSQL multi-tenant state**, **zero-secret pluggable compute** (managed containers plus outbound-only customer machines), and **broker-mediated external capabilities**, minimizing human approval waits strictly to irreducible high-impact boundaries.

```mermaid
flowchart TD
    Surfaces["1. Human & Channel Surfaces\nWeb 4-Surface Living UI (/<org>/*) · CLI (sourdough) · GitHub (@mention/Webhook)"]
    ControlPlane["2. Stateless Multi-Tenant Control Plane (FastAPI + PostgreSQL 100%)\nAuth/Orgs · Bidirectional Policy · WIdP/WAG & Capability Broker\nSensory Mesh · 3-Mode Autonomy · Intelligence (Readiness/Effectiveness/Signals)\nCache-Aware Model Router · Outbound-WSS Relay"]
    ComputePlane["3. Pluggable Compute & Harness Plane (Zero Stored Secrets)\nManaged Docker Pool / Cloud Sandbox Adapter · Outbound-WSS BYOM Daemon\nOpen ACP Harness · 3-Way Projection (Code Mode/CLI · Workspace Tree · Deferred MCP)"]
    External["4. External World\nGitHub (COMPANY.md · company.yaml · Skills · Product Repos · PRs · CI)\nExternal Capabilities (Remote MCP · OpenAPI/REST · Financial Venues · Accounting Plugins)"]

    Surfaces --> ControlPlane
    ControlPlane <-->|"Short-Lived run_token + Outbound WSS"| ComputePlane
    ComputePlane -->|"Plane 1 Brokered Only"| External
    External -->|"Real-Time Webhooks"| ControlPlane
```

---

## Active Sourdough v2 Master Specification Suite (Reading Order)

| Spec | Domain & Contracts | Target Delivery | Owning Evergreen Wiki Pages on Promotion |
|---|---|---|---|
| **[v2-01: Platform, Multi-Org Tenancy & Open-Core Repo Architecture](v2-01-platform-tenancy-and-repo-architecture.md)** | Open-Core monorepo & extension seams (`src/`, `apps/client/`, `deploy/`, optional `ee/`), GitHub OAuth + OIDC + Dev-Login, complete PostgreSQL 100% DDL (`company_id` + RLS + `SKIP LOCKED` + `LISTEN/NOTIFY`), switch-only org isolation, explicit v1 deletion manifest | M1 | `docs/README.md`, `docs/product/overview.md`, `docs/architecture/system-topology.md`, `docs/architecture/tenancy-and-data.md` |
| **[v2-02: 100% GitHub Custody, Bidirectional Governance & Memory](v2-02-github-custody-governance-and-memory.md)** | Multi-repo GitHub App custody, flexible HQ binding (`COMPANY.md`, `.sourdough/company.yaml`, `AGENTS.md`, `.agents/skills/`), Top-Down DB Hard Controls vs. Bottom-Up Git blueprint clamping, dual-layer push defense, 5-invariant PostgreSQL memory blocks & dual-gate Dreaming | M2 | `docs/architecture/github-custody.md`, `docs/security/governance-and-safety.md` |
| **[v2-03: Workload Identity, Multi-Projection Broker & Three-Part Finance](v2-03-identity-broker-projection-and-finance.md)** | Zero-secret compute, Plane 1 WIdP (`joserfc` ES256), IETF WAG (`oauth-wag+jwt`), Cloud OIDC, `GitHubAppTokenBroker`, `0ms` principal eviction, Broker-First + 3-way agent projection (Code Mode/CLI, workspace file tree, Deferred MCP), 3-part finance architecture & pre-execution safety, 3 AM resilience matrix | M2 | `docs/security/identity-and-credentials.md`, `docs/security/connectors-and-egress.md`, `docs/security/governance-and-safety.md` |
| **[v2-04: Hybrid Compute, Open Harness & Vendor-Neutral Deployment](v2-04-compute-harness-and-deployment.md)** | Two-axis `ComputeTarget` (Managed Docker Pool + Outbound-WSS BYOM daemon `sourdough compute connect`) & `IsolationDriver` (hardened Docker + OS sandbox runtime), open ACP harness, cache-aware session-sticky model router, stateless ASGI server, `sourdough dev` & pluggable deployment adapters (`deploy/cloudflare/`) | M2 | `docs/architecture/compute-and-harness.md`, `docs/reference/config-and-deployment.md` |
| **[v2-05: Proactive Always-On Runtime & Company Intelligence](v2-05-proactive-runtime-and-intelligence.md)** | `$0` Sensory Mesh & Channel Gateway, hybrid org model (persistent employees + scope-attenuated ephemeral workers), domain-neutral 3-mode engine (`Automations`, `Workstreams`, `Missions`), minimal human approval floor + 2-stage verification wall, 2-tier Company Readiness (`L1–L5`), Effectiveness & Qualitative Signals | M3 | `docs/product/operating-model.md`, `docs/architecture/proactive-runtime.md`, `docs/architecture/intelligence-and-economics.md` |
| **[v2-06: Living Company Experience, API Contracts & v2 Testing](v2-06-living-experience-and-v2-testing.md)** | 4-surface Living Company web UI (`Live`, `Work`, `Intelligence`, `Company` + Switcher + `/account`), Kinetic Stream Stage, editorial employee avatars & active tool micro-badges, Focus Drawer, 30-second onboarding & starter blueprints, OpenAPI/SSE contracts, deterministic PostgreSQL + loopback twin testing (retiring legacy `evals/`) | M4 | `docs/product/experience.md`, `docs/reference/api-and-events.md`, `docs/engineering/testing.md` |

---

## Target 17-Page Evergreen Wiki Map (End State at M4)

Upon completion of M1–M4, the legacy 46-file documentation tree (including `docs/engineering/decisions/D-01..D-14`, `docs/extend/app-views.md`, and `docs/engineering/testing-and-evals.md`) collapses cleanly into **17 single-owner evergreen pages** with zero duplication and 100% AST-checked parity against `src/sourdough/` and `apps/client/`:

```text
docs/
├── README.md                              # Single entry point & architecture map
├── product/
│   ├── overview.md                        # What Sourdough is: Multi-Org Autonomous Company OS
│   ├── operating-model.md                 # Hybrid org, 3 autonomy modes, minimal human-on-the-loop
│   └── experience.md                      # 4-Surface Living UI, Switcher, Onboarding, Avatars & Drawer
├── architecture/
│   ├── system-topology.md                 # 4-Plane architecture & Open-Core extension seams
│   ├── tenancy-and-data.md                # Account/Auth, PostgreSQL 100% schema, RLS, SKIP LOCKED, SSE
│   ├── github-custody.md                  # 100% GitHub multi-repo custody, COMPANY.md, company.yaml, Memory
│   ├── compute-and-harness.md             # ComputeTarget, BYOM Outbound-WSS Relay, Isolation, ACP, Router
│   ├── proactive-runtime.md               # $0 Sensory Mesh, Automations/Workstreams/Missions, Verification Wall
│   └── intelligence-and-economics.md      # 2-Tier Readiness (L1-L5), Effectiveness, Signals, AI Spend & Finance
├── security/
│   ├── identity-and-credentials.md        # Zero-Secret Compute, WIdP, IETF WAG, Cloud OIDC, 0ms Revocation
│   ├── governance-and-safety.md           # Bidirectional Hard Controls, Secret Scan, Loop, Silence & Unattended Resilience
│   └── connectors-and-egress.md           # Broker-First + 3-Way Projection, SSRF, Financial Pre-Exec Controls
├── reference/
│   ├── api-and-events.md                  # Control Plane OpenAPI, Org SSE, Relay Wire Protocol, CLI
│   └── config-and-deployment.md           # Env/Config, sourdough dev, Portable & Cloudflare Reference Adapters
└── engineering/
    ├── standards.md                       # Retained: Zero-Ratchet Python & React/TS Tier 2 standards
    └── testing.md                         # v2 Testing Strategy (Memory Unit, Real PG Rollback, Loopback Twins)
```

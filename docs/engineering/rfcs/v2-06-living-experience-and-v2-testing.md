# RFC v2-06: Living Company Experience (4-Surface UI), OpenAPI/SSE Contracts & v2 Deterministic Testing

- **Status:** Proposed
- **Target Delivery:** Milestone 4 (Living Web Client, Pilot Proof & 17-Page Wiki Promotion)
- **Depends On:** [v2-01](v2-01-platform-tenancy-and-repo-architecture.md) through [v2-05](v2-05-proactive-runtime-and-intelligence.md)
- **Owning Wiki Pages (on merge):** `docs/product/experience.md`, `docs/reference/api-and-events.md`, `docs/engineering/testing.md`

---

## 1. Purpose & Experience Principles

Traditional enterprise SaaS dashboards (ticket queues, dense CRUD forms, multi-tab admin portals) assume a human operator manually dispatching work all day. Conversely, gamified pixel-office canvases trade clarity for novelty. Sourdough v2 designs an **AI-Native Living Company Experience** built on `@openboa/yogurt` (`1.0.0`, bidirectional top-lit Z-axis neutral staircase, crisp hairlines, disciplined semantic accents):

1. **Immediate Living Pulse (Under 1 Second):** Opening any company immediately reveals that the company is alive and processing work—not via a cluttered node graph or cartoon sprites, but through a **taut, cutting-edge Kinetic Stream Stage** where **modern editorial minimal portrait avatars** visibly work with sleek kinetic progress indicators and **active tool micro-badges** (`GitHub`, `Terminal`, `Test`, `Verify`, `Finance`, `Memory`) as work flows cleanly from incoming signals to verified outcomes.
2. **Taut Instrument Density & Strict Information Budgeting:** Avoid bloated empty marketing margins AND avoid noisy observability walls. Every screen maintains taut, purposeful instrument density with **at most three visual anchors**; raw tool JSON, execution trace waterfalls, and deep configuration stay tucked behind a 1-click right-hand **Focus Drawer**.
3. **Switch-Only Multi-Org Focus:** One active company at a time anchored by the top-left **Company Switcher** (`Cmd+Shift+O`, `/<company-slug>/*`). Account-wide settings live cleanly outside company context at `/account`.
4. **Exception-Only Judgment & Intent-First Steering:** Because human approval waits are minimized to the irreducible floor, the Exception Decision block **disappears completely when `0` exceptions exist**. Steering and setup happen through natural-language intent and **`StageSettingsChanges` 1-click diff cards** rather than nested form wizards.
5. **Clean v2 Verification (Zero Legacy Eval Debt):** Retires v1's single-tenant Witness evaluation harness (`evals/`) completely in favor of fast DB-free pure unit tests, real PostgreSQL transaction-rollback integration tests, deterministic `$0` loopback twins (GitHub, WAG AS, Financial Venue, BYOM Relay), and a lean end-to-end pilot smoke check.

---

## 2. Shell Architecture & 4-Surface Information Architecture

### 2.1 Persistent Minimal Shell
- **Left Navigation Rail (Compact, Fixed Width):**
  - **Top Anchor — Company Switcher (`Cmd+Shift+O`):** Displays active Company name + live status indicator (`Autonomous` / `Needs you (N)` / `Paused`). Dropdown switches cleanly across all member Companies (pinning 3 most recent) or launches `+ New Company` (`/orgs/new`).
  - **Primary 4 Surfaces (Strictly Scoped to `/<org>`):**
    1. **`Live`** (`/<org>`) — The Living Company Canvas
    2. **`Work`** (`/<org>/work`) — Living Workstreams, Missions & Automations
    3. **`Intelligence`** (`/<org>/intelligence`) — Readiness, Effectiveness & Signals, Economics & Finance
    4. **`Company`** (`/<org>/company`) — `COMPANY.md`, Team & Memory, Integrations & Compute, Guardrails
  - **Bottom Footer:** Global `Cmd+K` Command Palette trigger + User Avatar Menu (`/account` — Profile, Sessions, API Keys, All Companies, Light/Dark Appearance).

### 2.2 Surface 1: `Live` (`/<org>`) — Kinetic Stream Stage & Focus Drawer

```text
┌─ [Acme Software] ● Autonomous · 2 Active · $3.80/$50 today ────────── [Pause] ─┐
│  KINETIC STREAM STAGE (Taut Unidirectional Living Flow)                         │
│  ┌─ SENSORY ──────┐    ┌─ WORKING AVATARS ────────────────┐    ┌─ VERIFIED ──┐ │
│  │ • GitHub #42   │───▶│ [Avatar] Eng Lead   [GitHub] ◐   │───▶│ ✓ pull/41   │ │
│  │ • CI Check     │    │   Running auth-fix unit tests    │    │   Auto-done │ │
│  │ • Cron (09:00) │───▶│ [Avatar] Validator  [Verify] ◐   │───▶│ ✓ VAL-03    │ │
│  │                │    │   Auditing billing contract      │    │   Passed    │ │
│  └────────────────┘    │ [Avatar] Finance    Quiet ○      │    └─────────────┘ │
│                        └──────────────────────────────────┘                    │
├─ [ ▲ EXCEPTION DECISION CARD — ONLY RENDERS WHEN COUNT > 0 ] ──────────────────┤
│  [Avatar] Finance Ops requests approval: venue order cap ($500 -> $1k)         │
│  Semantic Diff Preview                      [Approve]  [Steer/Edit]  [Reject]  │
├─ INTENT BAR & RECENT VERIFIED OUTCOMES ────────────────────────────────────────┤
│  > Direct Acme or stage a setting change...                           [Cmd+K]  │
│  ✓ Merged pull/41: fix token refresh race · 4m ago · $0.38 · [Preview] [Undo]  │
│  ✓ Readiness L3 -> L4: added branch protection check · 1h ago · [Preview]      │
└────────────────────────────────────────────────────────────────────────────────┘
```

#### Visual & Motion Craft Rules (`@openboa/yogurt`)
- **Employee Avatars:** Modern editorial minimal portrait avatars (deterministic per-employee visual seed + restrained Yogurt-harmonized role palette, zero cartoon/pixel styling).
- **Kinetic Working Signal:** Active avatars display a refined, tactile activity indicator (subtle breathing ring or sleek micro-progress arc paired with a crisp **Active Tool Micro-Badge**: `GitHub`, `Terminal`, `Test`, `Verify`, `Finance`, `Broker`, `Memory`) plus a live 1-line streaming activity caption. Idle employees drop to quiet monochrome rings with zero visual noise.
- **Unidirectional Live Stream:** Active work visually pulses left-to-right (`Sensory Input → Working Avatar → Verified Output`) along crisp hairline rails—zero tangled multi-axis graph clutter.
- **Right-Hand Slide-Over Focus Drawer (On-Demand):** Clicking any working avatar, flowing item, or outcome opens a clean 3-tier drawer without leaving `Live`:
  1. *Header:* Avatar, role, active tool micro-badge, live cost & elapsed time, `[Pause / Stop]`, `[Expand Full]`.
  2. *Body (Default — Summary First):* Objective, human-readable step timeline, artifact/PR/financial diff preview or `VAL-*` checklist, and a **collapsed** `Inspect Raw Trace` toggle expanding the scrubbable tool/LLM waterfall only when requested.
  3. *Pinned Bottom `Steer Bar`:* Mid-run natural-language redirect without killing active context.
- **Intent Bar & `StageSettingsChanges`:** Natural-language directives either route straight into the right Workstream/Mission/Automation (showing a compact 3-way Preview Card `Proceed · Edit Constraints · Cancel` for high-impact plans) OR stage safe configuration proposals as an explicit reviewable **Settings Diff Card** requiring a human click to apply (zero secret arguments; protected Hard Controls deep-link directly to `Company → Guardrails`).

### 2.3 Surface 2: `Work` (`/<org>/work`) — Parent-Surface Primacy
Segmented cleanly into `Workstreams` · `Missions` · `Automations`:
- **`Workstreams`:** Grouped strictly by `Waiting on you → Working → Quiet`. Selecting a Workstream shows its Lead avatar, active collaborating avatars, anchored objective summary, ordered tasks (read-only status badge + linked artifacts), and a bottom Steer bar—collapsed Trace Drawer on demand.
- **`Missions`:** Shows active/completed Missions with milestone progress rail, locked **`validation-contract.md` (`VAL-*`) live checklist**, Orchestrator + Ephemeral Worker + Cross-Family Validator avatar cards, and verifiable deliverable previews.
- **`Automations`:** Trigger/schedule summary, pace-cap status, live health badge (`Active` / `Paused: consecutive_failures_exceeded` with `failure_reason`), and 1-click `[Run Now]` / `[Resume]`.

### 2.4 Surface 3: `Intelligence` (`/<org>/intelligence`) — Three Quiet Segments
Only one segment renders at a time to enforce zero clutter:
1. **`Readiness`:** Organization Level (`L1–L5`) staircase, active repository/pillar summary, category pass-rate bars (`passed`/`failed`/`skipped`), staleness indicator (`>30d`), and prioritized failing items with 1-click **`Remediate`** button.
2. **`Effectiveness & Signals`:** 5-KPI anti-vanity strip (`Cycle Time`, `Autonomy Ratio`, `Outcome Shelf Life`, `Cost / Verified Outcome`, `Cache Hit Rate`), Strategic Intent allocation bar (`core_value_delivery` vs. `noise_or_thrash`), deduplicated Attribution inventory, and Qualitative Friction/Delight Signal clusters with 1-click root-cause fix.
3. **`Economics & Finance`:** Live AI/Compute spend & daily/monthly budget thermostat (`80%` cushion indicator), cost breakdown by Workstream/Mission/Employee, and honest **Connected Financial Posture** (live balances/NAV/P&L from attached Venue/Accounting connectors—displaying a clean *"Connect Stripe, Xero, Binance, or GitHub Beancount"* prompt instead of fake `$0.00` cash when unconnected).

### 2.5 Surface 4: `Company` (`/<org>/company`) — Unified Organization Control
Clean left sub-navigation with four focused panes:
1. **`COMPANY.md`:** Crisp Markdown editor with GitHub HQ repository badge, live `blob_sha` CAS sync indicator, and `Commit to main` / `Open PR` save mode.
2. **`Team & Memory`:** Persistent Employee cards (editorial avatars, `workload_sub`, IAM role, model tier, active skills) and inspectable bounded `memory_blocks` (`company` / `employee` / `workstream`, showing live `lines / 200` usage and last Dreaming run).
3. **`Integrations & Compute`:**
   - *GitHub:* Connected GitHub App installation, HQ & product repo list, webhook health, Rulesets status.
   - *Connectors Catalog:* Curated 1-click presets (Finance: Stripe MCP, Xero MCP, QuickBooks MCP, Binance venue, GitHub Beancount ledger; Productivity/Dev; plus Custom Remote MCP URL / OpenAPI manifest) with visual `target_binding` and `effect_class` policy editors.
   - *Compute Nodes:* Managed Docker / Cloud Sandbox pool health + connected BYOM machines (`sourdough compute connect` pairing token generator, live `15s` heartbeat, isolation mode badge, `[Wind down]` / `[Revoke]`).
4. **`Guardrails`:** Visual **Autonomy Dial** (configuring low-risk auto-merge & irreversible release gates without raw JSON), Daily/Monthly AI Budget & Financial Pre-Execution Caps, Dynamic IAM / Permissions Boundaries (with testable rule checks), WIdP JWKS export/rotation, Human Members RBAC, Company `Operational Pause`, and scrubbed Audit Log.

### 2.6 30-Second Onboarding Wizard (`/orgs/new`)
Three taut steps transitioning directly into a live pulsing company:
1. **Identity & Starter Blueprint:** Company name & slug + Blueprint picker:
   - *Autonomous Software Company *(Default)*:* Pre-provisions `COMPANY.md`, `.sourdough/company.yaml`, `Engineering Lead`, `Quality Validator`, `Product Engineering` Workstream, and GitHub Issue Triage + Readiness Automations.
   - *Blank Company:* Clean minimal `COMPANY.md` and `Company Lead` for custom domains (trading, ops, research, commerce).
2. **Connect GitHub & HQ:** Install/select Sourdough GitHub App installation → pick `1..N` repositories → choose HQ location (`Primary repo .sourdough/` default, or `Dedicated HQ repository`).
3. **Compute & Model Key:** Pick Compute (`Managed Pool` or copy 1-line `sourdough compute connect` command) + enter BYOK LLM key (or select Platform-Managed tier when hosted) → **Launch Company** → lands directly on `/<slug>` (`Live`) as starter avatars initialize and begin scanning Readiness!

---

## 3. Control Plane API, Org-Scoped SSE & CLI Surface Contracts

### 3.1 REST & OpenAPI Contract
- Generated deterministically via `scripts/export_openapi.py` into `apps/client/src/api/schema.ts` (`openapi-fetch`); zero untyped `fetch()` or `as Type` casts anywhere in `apps/client`.
- **Canonical Route Groups:**
  - `/api/v1/auth/*` (OAuth start/callback, `/me`, logout, dev-login)
  - `/api/v1/companies` (list member orgs, create org + starter blueprint provisioning)
  - `/api/v1/companies/{company_id}/{live,intent,approvals,workstreams,missions,automations,runs,artifacts,employees,memory,readiness,effectiveness,signals,finance,github,connectors,compute,policies,widp,audit,members,company-md}`
  - `/api/v1/companies/{company_id}/events` (Org-scoped SSE stream emitting typed `pulse.updated`, `run.progress`, `run.tool_badge`, `approval.created`, `approval.resolved`, `artifact.verified`, `company.paused` events—bridged through `sseInvalidation.ts` to invalidate exact `["sourdough", companyId, ...]` query keys).

### 3.2 `sourdough` CLI Surface
One standalone CLI package (`uv tool install` / `pipx`) serving developers, operators, and BYOM compute hosts:
- `sourdough dev` — 1-command local stack (PostgreSQL + Control Plane + Web Client)
- `sourdough login` / `sourdough org [list|use|create]`
- `sourdough compute connect --org <slug> --token <tok> [--isolation docker|os_sandbox]`
- `sourdough status [--org <slug>]` / `sourdough pause [--org <slug>]`
- `sourdough direct "<intent>"` / `sourdough mission [list|watch <id>]`
- `sourdough widp export-jwks --org <slug>`

---

## 4. Clean v2 Testing & Verification Strategy (Retiring Legacy `evals/`)

Sourdough v2 permanently deletes the legacy v1 Witness evaluation harness (`evals/`, `.github/workflows/evals-live.yml`) and enforces four clean, fast, high-signal verification layers:

| Layer | Cost & Speed | What It Verifies |
|---|---|---|
| **1. Pure Domain Unit Tests (`tests/unit/`)** | `$0` · `< 2s` (Zero DB) | WIdP ES256/WAG/OIDC crypto (`joserfc`), scrubbing & URL redaction, Dynamic IAM & Bidirectional Hard-Control clamping, Readiness scoring math, Repeat Guard & Router selection, `company.yaml` parser |
| **2. Real PostgreSQL Integration & Isolation Tests (`tests/integration/`)** | `$0` · `< 15s` (Real PG + per-test rollback) | PostgreSQL RLS cross-tenant isolation across 2+ companies, `FOR UPDATE SKIP LOCKED` concurrency, `LISTEN/NOTIFY` SSE fan-out, `memory_blocks` optimistic locking & PG FTS `session_search`, financial idempotency outbox, Alembic upgrade/downgrade |
| **3. Loopback Twin Contract & Boundary Tests (`tests/contracts/`)** | `$0` · `< 15s` (Offline loopback HTTP/WSS twins) | **GitHub Twin** (App JWT → 1h installation token, multi-repo webhooks, `COMPANY.md` `blob_sha` CAS, pre-push secret scan), **WAG AS Twin** (RFC 7523/8707/9728, `0ms` eviction), **Financial Venue Twin** (notional caps, duplicate idempotency, drawdown pause), **BYOM Relay Twin** (outbound `wss://`, `15s` heartbeat, `45s` lease TTL revocation), **Frontend Vitest + Testing Library** (company switch cache purge, Focus Drawer, `COMPANY.md` CAS, Keyboard shortcuts) |
| **4. Zero-Ratchet CI & Lean Live Pilot Smoke** | CI `$0` + explicit opt-in lightweight smoke | `scripts/verify.py` (Ruff, strict `mypy`, Biome v2, strict TypeScript, OpenAPI drift check, `@openboa/yogurt` check, `check_docs.py`). Live end-to-end verification runs the **Autonomous Software Company** pilot on a real GitHub repository using lightweight smoke model budgets before major releases—zero heavyweight black-box eval infrastructure |

---

## 5. Acceptance Oracles (Milestone 4 Final Gate)

1. **4-Surface Living UI & Zero-Bleed Switcher:** Automated Vitest + browser E2E verifies `Live` Kinetic Stream Stage rendering with editorial avatars, active tool micro-badges, Focus Drawer slide-over + `Steer Bar`, 0-vanishing Exception Card, `StageSettingsChanges` diff card, and switching between two companies with zero cross-company cache or SSE leakage.
2. **30-Second Onboarding Proof:** Creating a new Autonomous Software Company via `/orgs/new` provisions `COMPANY.md` and `.sourdough/company.yaml` on GitHub, connects a Compute node, and transitions immediately to `Live` with active starter avatars.
3. **Autonomous Software Company End-to-End Pilot:** On a real connected GitHub repository with browser closed, an opened Issue triggers the Sensory Mesh → runs on Managed Docker or BYOM Relay (`sourdough compute connect`) → passes verification → delivers a verified PR & updates `Readiness`, `Effectiveness`, and `Economics` cleanly.
4. **17-Page Evergreen Wiki Completion:** All six `docs/engineering/rfcs/v2-*.md` files are promoted 1:1 into the 17 canonical wiki pages, all legacy v1 docs and `D-01..D-14` are deleted, and `check_docs.py` + `scripts/verify.py` pass with zero warnings.

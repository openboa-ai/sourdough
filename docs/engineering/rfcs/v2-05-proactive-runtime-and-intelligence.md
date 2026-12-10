# RFC v2-05: Proactive Always-On Engine, Domain-Neutral Autonomy & Two-Tier Company Intelligence

- **Status:** Proposed
- **Target Delivery:** Milestone 3 (Always-On Engine & Intelligence Core)
- **Depends On:** [v2-01](v2-01-platform-tenancy-and-repo-architecture.md), [v2-02](v2-02-github-custody-governance-and-memory.md), [v2-03](v2-03-identity-broker-projection-and-finance.md), [v2-04](v2-04-compute-harness-and-deployment.md)
- **Owning Wiki Pages (on merge):** `docs/product/operating-model.md`, `docs/architecture/proactive-runtime.md`, `docs/architecture/intelligence-and-economics.md`

---

## 1. Purpose & Design Principles

An autonomous company cannot be driven by idle polling LLM loops (which burn budget and invent busywork) nor bottlenecked by ceremonial human ticket approvals on every routine step. Nor can its core operating loop assume every company only writes software pull requests.

Sourdough v2 establishes five invariants for proactive, trustworthy, domain-neutral company operation:

1. **`$0` Always-On Sensory Mesh & Channel Gateway:** The Control Plane stays continuously alert at `$0` inference cost via verified webhooks, scheduled cadences, internal Readiness/Signal alerts, and pluggable inbound channels (Day-1: Web, CLI, GitHub `@mention`/Issues/PRs; extensible to messaging channels via the identical `ChannelGateway` port). Agents wake ONLY when a deduplicated, policy-matched signal crosses threshold.
2. **Hybrid Organization Model:** Persistent named Employees (`employees`, each holding an immutable `wl_*` WAG identity, private memory block, skills, avatar, and IAM Permissions Boundary) own standing Workstreams, Automations, and Validation duties. Multi-milestone Missions fan out strictly scope-attenuated **Ephemeral Workers** that cannot exceed their parent boundary and terminate cleanly on completion.
3. **Domain-Neutral Three-Mode Execution (`Automations`, `Workstreams`, `Missions`):** Core state machines operate over typed **`Deliverable / Artifact`** records (`github_pr`, `github_commit`, `connector_effect`, `document`, `report`, `ledger_reconciliation`, `external_record`) and pluggable **`Verification Oracles`**—never hardcoding software-only concepts into the core engine.
4. **Minimal Human Approval Floor + Two-Stage Verification Wall:** Human approval waits are driven down to the irreducible floor (real-money thresholds, authority/security/`COMPANY.md` expansion, explicitly-gated irreversible releases, or unresolvable deadlocks). Routine work auto-completes once cleared by deterministic checks + independent verification; high-stakes Missions require a locked `validation-contract` and an independent Cross-Family Validator behind a Two-Way Information Wall.
5. **Two-Tier Research-Grounded Company Intelligence:** Company Readiness (`L1–L5`, `Level N-1 >= 80%` unlock, 3-state `passed`/`failed`/`skipped`, hybrid `$0` deterministic + previous-report-grounded semantic checks, 1-click Auto-Fix), Anti-Vanity Effectiveness KPIs (with deduplicated `run_id` attribution and Strategic Intent drift), and Qualitative Signals RSI loop.

---

## 2. `$0` Always-On Sensory Mesh & Channel Gateway

```mermaid
flowchart LR
    subgraph Inbound["$0 Event & Channel Ingress"]
        GH["GitHub Webhooks\n(Issue · PR · Review · CI · @mention · Security)"]
        Ext["Connector Webhooks & Sync\n(Financial Venues · SaaS · Custom)"]
        Cron["Cron / Cadence Scheduler"]
        RSI["Internal Signals\n(Readiness Drift · Rework Cluster · Budget)"]
        Human["Web Intent Bar · CLI · Channel Plugins"]
    end

    Mesh["Deterministic Sensory Mesh (PostgreSQL SKIP LOCKED)\nHMAC Verify -> Dedupe (source, external_id) -> Policy & Cooldown -> Pace Cap"]

    subgraph Engine["Domain-Neutral 3-Mode Execution"]
        Auto["Automations\n(Bounded Trigger/Routine · 5-Fail Auto-Pause)"]
        WS["Workstreams\n(Standing Lead-Owned Team Loop)"]
        Mission["Missions\n(Validation-First Multi-Milestone Initiative)"]
    end

    Verify["2-Stage Verification Wall\nTier 1: Deterministic + Policy + Light Review -> Auto-Complete\nTier 2: validation-contract + Cross-Family Validator Wall"]

    HumanGate["Irreducible Human Exception Card\n(Only Money Cap · Authority/COMPANY.md · Irreversible Release · Deadlock)"]

    Inbound --> Mesh
    Mesh --> Auto
    Mesh --> WS
    Mesh --> Mission
    Auto -->|"Escalate complex work"| WS
    Auto -->|"Escalate multi-step"| Mission
    WS -->|"Spawn finite initiative"| Mission
    Auto --> Verify
    WS --> Verify
    Mission --> Verify
    Verify -->|"Routine Pass"| Done["Auto-Complete & Record Artifact/Effectiveness"]
    Verify -->|"Irreducible Boundary"| HumanGate
```

### 2.1 Sensory Mesh Rules
- **Idempotent Deduplication:** Every incoming event carries a deterministic `(company_id, source, external_id)` key; duplicate webhook deliveries are ignored atomically via `ON CONFLICT DO NOTHING`.
- **Pace Caps & Cooldowns:** Automations declare `pace_cap` (`max_runs_per_hour`, `max_open_outcomes`, `cooldown_seconds`) so bursts (e.g., 50 security alerts or noisy webhooks) queue smoothly without flooding compute or budgets.
- **Channel Gateway Port (`ChannelGateway`):** Normalizes external human directives and notifications into one event envelope (`channel_id`, `thread_ref`, `sender_identity`, `intent_text`, `attachments`). Day-1 implements **Web Intent Bar**, **CLI**, and **GitHub Channel** (`@sourdough` mention / `sourdough` issue label / PR review comment). Messaging channels (Slack, Telegram, Discord) attach later using the exact same connector contract.

---

## 3. Domain-Neutral Three-Mode Execution Engine

### 3.1 Mode 1 — Automations (Bounded Reactive & Scheduled Routines)
- **Structure:** `trigger` (`github_event` | `connector_event` | `schedule` | `signal` | `automation_chain`) + `instructions` + `owner_employee_id` + `pace_cap` + `dedicated_memory_block` + `referenced_skills`.
- **Escalation Path:** If a triggered task fits within a single bounded run, the Automation executes, passes Tier 1 verification, and completes autonomously. If scope exceeds configured bounds (e.g., multi-file architectural change or multi-step initiative), it cleanly escalates by creating a task in the owning **Workstream** or proposing/spawning a **Mission**.
- **Failure Taxonomy & 5-Failure Auto-Pause:** Every failed run records canonical machine-readable `FailureReason` (`infra_unavailable`, `auth_failed`, `policy_denied`, `budget_exceeded`, `loop_thrashing`, `verification_failed`, `upstream_timeout`, `invalid_config`). Reaching `5` consecutive failures transitions `status = 'paused'`, sets `paused_reason = 'consecutive_failures_exceeded'`, emits an alert signal, and stops further ticks until resumed.

### 3.2 Mode 2 — Workstreams (Always-On Persistent Company Functions)
- **Structure:** Long-lived operating departments (e.g., `Product Engineering`, `Quality & Reliability`, `Trading & Risk`, `Finance & Reconciliation`, `Customer Ops`).
- **Strict Ownership Invariant:** Each Workstream has one persistent **Lead Employee (Orchestrator)** with anchored summary memory (`memory_blocks(scope='workstream')`), a shared workspace/artifact folder, and ordered tasks (`todo`, `in_progress`, `in_review`, `done`, `canceled`). **Only the Workstream Lead may mutate task state; collaborating workers have read-only task visibility**, preventing status thrashing.
- **Presence States:** Computed cleanly for the UI as `waiting_on_you` (an irreducible exception awaits human judgment), `working` (one or more runs active), or `quiet` (idle, sensory triggers armed).
- **Domain Capability Skills (Zero Core Hardcoding):** Domain-specific standing behaviors—such as GitHub `PR Auto-Fix` (responding to CI failures or review comments up to a bounded cap) or scheduled financial venue reconciliation—attach as standard Workstream triggers/skills rather than core schema flags.

### 3.3 Mode 3 — Missions (Validation-First Multi-Agent Initiatives)
For high-stakes, multi-milestone objectives across any domain (shipping a new product subsystem, launching a new trading strategy with risk proof, executing a quarterly financial close):
1. **Strict Three-Role Separation:**
   - **Orchestrator** (Lead Employee, `orchestrator` model tier): Decomposes milestones, evaluates validator reports, schedules remediation work units. **Never implements deliverables directly and never self-certifies.**
   - **Ephemeral Feature/Task Workers** (`worker_standard` / `worker_light`): Fresh clean-room isolated sandbox per work unit, attenuated permissions bounded by the Mission, cannot mark milestones passed.
   - **Independent Cross-Family Validator** (`validator_cross_family`, guaranteed different model family from workers): Fresh isolated context at every milestone boundary. **Zero write/mutation rights on the deliverable**—emits structured `Blocking` / `Non-blocking` / `Suggestion` findings only.
2. **Validation-First Contract:** Before spawning any Worker, the Orchestrator locks `validation-contract.md` (explicit `VAL-*` assertions, required deterministic tools/oracles, and objective evidence requirements) and `features.json` (mapping every work unit to its target `VAL-*` criteria).
3. **Two-Way Information Wall:** High-risk evaluation oracles (golden test suites, financial stress-test harnesses, compliance checks) run behind the Validator boundary; Workers never inspect hidden oracle test cases directly and receive only clustered root-cause failure directives from the Orchestrator—eliminating test overfitting and reward hacking.

---

## 4. Minimal Human Approval Floor & Two-Stage Verification Wall

### 4.1 Irreducible Human Approval Boundary
To achieve genuine autonomous operation without notification fatigue, Sourdough **prohibits** routine approval pauses. A run pauses for human input (`approval_requests` → `Live` Exception Card) ONLY when crossing one of four irreducible boundaries:
1. **Financial Commitment Above Policy Threshold:** `effect_class = financial_mutation` exceeding `auto_approve_max_usd` or daily ceiling.
2. **Authority, Security or Charter Expansion:** Any agent-initiated modification to `COMPANY.md`, IAM/Permissions Boundaries, `hard_controls_json`, production connector secrets, or budget ceiling increases.
3. **Explicitly Gated Irreversible External Action:** Actions tagged `effect_class = irreversible_external` where org policy sets `require_human_approval = true` (e.g., production release promotion or public broadcast).
4. **Unresolvable Escalation / Deadlock:** Conflicting requirements not resolvable from `COMPANY.md`, or an Automation/Mission blocked after exhausting automated retries.

Every human decision supports **Three-Way Controls (`Approve` · `Steer / Edit Constraint` · `Reject`)**, and every human `Steer` note is captured cleanly as a high-priority input for Company Memory and Dreaming so the company learns and does not repeat the same escalation.

### 4.2 Two-Stage Verification Wall
| Tier | Applies To | Required Verification Oracles | Completion Action |
|---|---|---|---|
| **Tier 1 (Fast Autonomous)** | Routine Automations, small Workstream tasks, Readiness auto-fixes, standard low-risk deliverables | ① Deterministic domain check passes (e.g., GitHub Actions CI, `bean-check`, schema/lint check) + ② Plane 1 Secret/Policy Gate passes + ③ Lightweight independent review passes with `0` blocking findings | **Auto-complete / Auto-merge with `0` human wait** + record `work_artifact` & reversible `rollback_ref` |
| **Tier 2 (High-Stakes Mission / Sensitive Path)** | Multi-milestone Missions, protected/sensitive paths, high-impact external strategies | ① Locked `validation-contract.md` (`100%` `VAL-*` satisfied) + ② Deterministic oracles pass + ③ Independent **Cross-Family Validator** behind Two-Way Information Wall certifies `0` blocking findings | Auto-complete if inside org autonomy ceiling; otherwise surface single consolidated Exception Card with semantic diff & validator evidence |

---

## 5. Two-Tier Company Intelligence (Readiness · Effectiveness · Qualitative Signals)

Grounded in empirical autonomy maturity and outcome-attribution research, tailored strictly to an Agent-Native Company OS:

### 5.1 Two-Tier Company Readiness (`L1–L5`)
- **Level Unlock Rule:** Every company starts at `L1`. Passing **`>= 80%` of applicable Level `N-1` criteria unlocks Level `N`** (`L1 Bootstrapped` → `L2 Documented & Guarded` → `L3 Production Autonomous` [minimum line for 24/7 unattended Workstreams] → `L4 Mission-Ready` [minimum line for long-horizon Missions] → `L5 Sovereign Live-Ready` [objective gate before raising high-value `financial_mutation` / `irreversible_external` autonomy ceilings]).
- **3-State Scoring (`passed` / `failed` / `skipped`):** Inapplicable criteria mark `skipped` and are excluded from denominators so non-software companies are never penalized by software-only checks.
- **Hybrid `$0` + Grounded Scoring:**
  - `~70%` structural checks execute deterministically at `$0` (`0.0%` variance) directly against PostgreSQL state, GitHub API metadata, and connector/compute probes.
  - `~30%` semantic checks (`COMPANY.md` clarity, runbook completeness, validation-contract rigor) execute on `worker_light` **grounded against the company's immediately preceding Readiness snapshot** (eliminating run-to-run scoring drift).
- **Two-Tier Pillar Architecture:**
  - **Tier A — Universal Company OS Core (6 Pillars, active for EVERY company):**
    1. *Charter & Governance:* `COMPANY.md` present & fresh, valid Lead employee, non-escalating Permissions Boundaries, protected paths configured.
    2. *Identity & Credential Hygiene:* Plane 1 WIdP active, active mutating/financial connectors using per-principal credentials (`wag_oauth`, `oidc_federation`, `scoped_token_broker`) rather than static shared keys, `allowed_hosts`/`allowed_auth_hosts` pinned.
    3. *Verification & Independence:* Deterministic verification oracles configured, Cross-Family Validator configured with distinct model family, Two-Way Information Wall active for Mission oracles.
    4. *Economics, Risk & Pace Controls:* Daily/monthly AI budget ceilings set, `80%` downgrade cushion profile configured, financial connectors bound with notional caps & idempotency, `Operational Pause` tested, Automation pace caps active.
    5. *Memory, Skills & Context Hygiene:* `AGENTS.md` valid, `.agents/skills/` passing `skill_gate`, bounded `memory_blocks` healthy, dual-gate Dreaming enabled.
    6. *Compute & Resilience:* At least one healthy `ComputeTarget` (Managed Docker/Cloud or BYOM Relay), hardened isolation verified, 5-failure auto-pause active, structured audit/telemetry flowing.
  - **Tier B — Pluggable Domain Packs (Auto-Activated by Connected Integrations):**
    - *GitHub Software Repository Pack (activates per connected `product` repo):* Linter/formatter/typecheck, fast unit & integration tests, fast CI (`< 10m`), GitHub Branch Protection / Rulesets, secret scanning, single-command dev setup, `AGENTS.md` command validation, dependency pinning, issue/PR templates (evaluating `repo` vs `app` scopes).
    - *Financial & Venue Safety Pack (activates when `financial_mutation` connectors attach):* Explicit `target_binding` separation, drawdown circuit breaker configured, reconciliation automation active, accounting plugin balanced (`bean-check` / remote ledger sync).
- **Custom Org Criteria & 1-Click Auto-Fix:** Owners may add custom domain criteria (excluded from core `L1–L5` scoring to prevent score gaming). Every failing criterion offers a **1-click `Remediate`** action dispatching a targeted Automation/Mission and re-scoring on completion; reports older than 30 days display a staleness banner.

### 5.2 Anti-Vanity Company Effectiveness & Attribution
Rejects vanity counts (raw tokens, LOC) in favor of five outcome KPIs computed strictly via SQL (`$0`):
1. **Cycle Time (`p50`/`p90`):** Signal/intent intake → verified outcome completion.
2. **Autonomy Ratio:** Percentage of completed outcomes delivered with **zero human intervention**, plus median brokered tool calls per human turn.
3. **Outcome Shelf Life:** Median days completed deliverables remain stable without rollback, hotfix, or rework.
4. **Cost per Verified Outcome:** Total USD (LLM + compute) divided by verified completed deliverables.
5. **Router Cache Savings & Strategic Intent Allocation:** Prompt cache hit rate (`cached_input_tokens / input_tokens`), router savings vs. all-frontier baseline, and spend distribution across 8 domain-neutral `intent_category` buckets (`core_value_delivery`, `research_and_experimentation`, `quality_and_verification`, `ops_and_maintenance`, `org_and_tooling`, `incident_recovery`, `governance_and_compliance`, `noise_or_thrash`) so founders spot budget drift mid-cycle.
- **Zero Double-Counting Invariant:** Parent Mission/Workstream ROI aggregates strictly over the **deduplicated union of `run_id`s** across workers, retries, validators, and dreaming runs, exposing explicit `coverage_status` (`complete` | `partial` | `unknown`).

### 5.3 Qualitative Friction & Delight Signals (RSI Loop)
- Clean routine runs incur `$0` extra analysis.
- Only anomalous runs (failed, high-step, high-cost, reopened, escalated, or human-steered) pass scrubbed summaries through a bounded `worker_light` classifier detecting **Friction** (`context_churn`, `backtracking`, `charter_drift`, `connector_friction`, `policy_stall`, `escalation_loop`) with `root_cause` (`environment`, `connector`, `policy`, `model_provider`, `agent_behavior`, `company_md_ambiguity`) and **Delight** (`high_leverage_recovery` candidates for Dreaming skill promotion).
- When `>= 3` friction signals cluster on the same `(root_cause, resource_ref)` within 7 days, Plane 1 emits a `company.signal_cluster` event into the Sensory Mesh to propose or auto-dispatch a root-cause fix.

---

## 6. Acceptance Oracles (Milestone 3 Gate)

1. **Unattended End-to-End Autonomous Loop:** With zero open browser tabs, an incoming GitHub Issue webhook deduplicates in `sensory_events`, triggers triage Automation → escalates/dispatches to `Product Engineering` Workstream → executes in Compute → passes Tier 1 deterministic CI + lightweight independent verification → auto-merges or opens PR and records `work_artifact`, `usage_records`, and `Effectiveness` metrics with zero human clicks.
2. **Domain-Neutral Mission with Information Wall:** A non-software Mission (e.g., financial venue policy/reconciliation report) locks `validation-contract.md` before Worker launch, denies Worker access to hidden validator checks, fails and iterates on a simulated `Blocking` finding from a Cross-Family Validator, and succeeds cleanly once resolved.
3. **5-Failure Auto-Pause & Signal Clustering:** Five consecutive failed Automation runs pause the Automation with `paused_reason='consecutive_failures_exceeded'` and emit an alert; three clustered connector friction signals automatically emit `company.signal_cluster`.
4. **Two-Tier Readiness Scoring:** A non-software company marks software repo criteria `skipped` (never penalized) and accurately computes `L1–L5` using `N-1 >= 80%` unlock; a software company evaluates both Universal Core + GitHub Repo Pack and dispatches a working 1-click Remediation run.

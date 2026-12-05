# Agent Internal Architecture & Operating Model (`agent-design.md`)

Document Class: **Normative Agent Design Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Agent Interface & Admin API](interface-design.md) · [Shift Execution Protocol](shift-protocol.md) · [Implementation Architecture](implementation-architecture.md) · [Glossary](../glossary.md)

This specification defines how autonomous **Employees (Agents)** operate inside Sourdough's isolated Execution Plane (`ADR-17`..`ADR-21`): physical separation between Control-Plane-enforced rules and employee-owned `/repo/agents/<id>/` state, immutable provider identity, unified ACP (`Agent Client Protocol`) execution without Plane 2 MCP bloat (`ADR-23`), warm-sandbox session continuity and 3-mode steering, Git-native file memory and guardrailed `Memory Consolidation`, intra-shift operational hygiene, 4-tier self-modification governance, and the role-free Day-0 founding starter kit.

---

## Design Review Status

All five Track A design decisions (`ADR-17`..`ADR-21`) are locked prior to implementation:

| ADR | Scope | Status |
|---|---|---|
| **`ADR-17`** | Two-Layer Harness Context Separation (Company Global/System Layer + 4 `SKILL.md` Playbooks Outside `/repo` vs. 100% Employee-Owned `/repo/agents/<id>/` & Shared `/repo` Conventions) | **LOCKED (Normative)** |
| **`ADR-18`** | Immutable Provider Identity, Unified ACP Single-Adapter Execution (`acpx --ttl 2` + drain per `ADR-45`, Zero Plane 2 MCP), Two-Line Session Lifecycle & Clean 3-Mode Steer | **LOCKED (Normative)** |
| **`ADR-19`** | Git-Native File Memory (`/repo/agents/<id>/MEMORY.md` + `memory/YYYY-MM-DD.md` + `memory/<topic>.md`), Disabled Ephemeral CLI Memory & Guardrailed `Memory Consolidation` | **LOCKED (Normative)** |
| **`ADR-20`** | Operational Hygiene (`NO_OP`, Intra-Shift Tool-Repeat Guard), Ephemeral Subagent vs. Company Delegation Layering & 4-Tier Self-Modification Safety | **LOCKED (Normative)** |
| **`ADR-21`** | Role-Free Founding Team Starter Kit (Executive + Finance/Accounting Day-1 Separation of Duties, Starter Chart of Accounts & Founding Policies) | **LOCKED (Normative)** |
| **`ADR-35`..`ADR-37`, `ADR-40`** | Shift Lifecycle FSM, Taint Isolation, Boundary `ShiftReceipt` SSOT, Work-Scoped Sessions (`-s work-<id>`), Context-Pressure Rollover, Operational Turn Ceiling, Wired `Memory Consolidation` Flywheel & Unified Onboarding ([autonomous-runtime-architecture/spec.md](autonomous-runtime-architecture/spec.md)) | **LOCKED (Normative)** |
| **`ADR-45`..`ADR-49`** | Self-Healing Execution Kernel (`acpx --ttl 2` + drain, `Init: True`/`tini`), Unified Company Events, Pure Cron Universal 2-Rhythm (`work-checkin` + `dreaming`), Structured Desk + 4 Prebuilt Shared Skills, 3-Stage Dreaming Engine, Redaction Gate, KV-Frozen Layer 1 Cheat-Sheet, Self-Contained Wake Context/Radar/Memory Hydration & Event-Class Adaptive Turn Limits ([runtime-and-agent-evolution/spec.md](runtime-and-agent-evolution/spec.md)) | **LOCKED (Normative)** |

---

## 1. Two-Layer Harness Context Separation & 100% Employee-Owned `agents/<id>/` (`ADR-17`)

### 1.1 Architectural Decision (`ADR-17`)
- **Objective:** Maximize native capabilities of external coding-agent harnesses (`codex`, `claude`, `gemini` via ACP) while allowing every employee to freely edit and optimize its own operating instructions (`/repo/agents/<id>/AGENTS.md`) and procedural skills (`/repo/agents/<id>/.agents/skills/`)—without allowing prompt injection or self-modification to overwrite company-enforced rules or assigned mission boundaries.
- **Forces & Rejected Alternatives:**
  - *Writing Control-Plane-enforced read-only files directly inside `agents/<id>/` Git* (and discarding employee edits during `git_sync.py`) creates dual-ownership conflicts and prevents employees from refining their own `AGENTS.md` or procedural skills.
  - *Re-implementing custom skill frontmatter parsers or prompt-index generators in Plane 1* duplicates native Progressive Disclosure already built into frontier coding-agent harnesses.
- **Decision:** Separate instructions and skills strictly into **two physical layers** aligned with native external harness monorepo discovery (`cwd = /repo/agents/<id>`, `ADR-22`):
  1. **Layer 1 — Company/OS-Enforced Layer (Read-Only, Staged Outside `/repo` in Container Runtime Global/System Scope):**
     - Staged fresh per Shift by Plane 1 (`AgentRunner` + `AgentAdapter`) into the harness's native global/system paths outside `/repo`:
       - **Codex:** `~/.codex/AGENTS.md` + `~/.codex/skills/`
       - **Claude:** `--append-system-prompt` (inline Layer 1 prompt) + `~/.claude/skills/` (+ untracked `.claude/skills -> .agents/skills` symlinks excluded via `.git/info/exclude`)
       - **Gemini:** `~/.gemini/GEMINI.md` + `~/.gemini/skills/` (with `settings.json` `"context": {"fileName": ["GEMINI.md", "AGENTS.md"]}`)
     - Contains strictly: (a) company security, honesty, `sd` CLI / `sourdough_client`, standard `git` branch rules, and `NO_OP` operating contract, (b) the employee's Control-Plane-governed official **Mission (`agents.mission`) & Active Capability Summary**, and (c) the 4 Layer 1 OS `SKILL.md` playbooks (`sourdough-core`, `sourdough-org`, `sourdough-finance`, `sourdough-connectors`, `ADR-23`).
     - Never committed to `/repo` Git and never writable by the employee.
  2. **Layer 2 — Single Company Git Repo (`/repo`, Native Up-Tree Discovery from `cwd = /repo/agents/<id>`):**
     - **Employee Directory (`/repo/agents/<id>/`, 100% Employee-Owned R/W):** Zero Control-Plane-projected files inside `agents/<id>/`:
       - `/repo/agents/<id>/AGENTS.md` — Employee-authored and self-optimizable operating manual (`<= 200 lines / 16 KiB` cap).
       - `/repo/agents/<id>/.agents/skills/<name>/SKILL.md` — Open-standard skill bundles natively discovered with Progressive Disclosure.
       - `/repo/agents/<id>/MEMORY.md` — Curated semantic memory index (`<= 200 lines / 16 KiB` cap).
       - `/repo/agents/<id>/memory/YYYY-MM-DD.md` & `/repo/agents/<id>/memory/<topic>.md` — Daily working logs and deep topic notes.
     - **Shared Company Conventions (`/repo/AGENTS.md`, `/repo/.agents/skills/`):** Natively walked up from `cwd = /repo/agents/<id>` and gated by `work/<id>/<slug>` + `company.publish` independent review. (For `anthropic_claude`, `AcpAdapter` creates ephemeral `.git/info/exclude`d symlinks mapping `.claude/skills` -> `.agents/skills` so Git stays 100% vendor-neutral.)
- **Consequences & Trade-Offs:**
  - *Gained:* Zero split-ownership inside `agents/<id>/`; full employee self-optimization of `AGENTS.md` and `.agents/skills/` with instant Git rollback; 100% native hierarchical Progressive Disclosure across Codex, Claude, and Gemini with zero custom skill indexer in Plane 1.
  - *Accepted Trade-Off:* `AgentAdapter` MUST map Layer 1 staging paths accurately for each supported harness and verify they remain outside `/repo`.

### 1.2 Physical Workspace & Ownership Layout

```text
Plane 2 Container Runtime (Ephemeral per Sandbox — Never Committed to /repo Git)
├── <CLI Global/System Layer>                  # Layer 1 [READ-ONLY]: Company OS contract, agents.mission,
│   ├── global instructions (system/AGENTS/GEMINI.md)   # active capability summary (KV-cache stable prefix: 0 timestamps)
│   └── global skills/                         # 4 Layer 1 OS SKILL.md playbooks (~320 index tokens)
└── /tmp/
    └── shift_prompt.md                        # Dynamic Suffix: claimed Inbox trigger events + active work_items summary

/repo/ (Single Company Git Repo — main · cwd = /repo/agents/<id> · Plain standard git clone)
├── CHARTER.md                                 # Founding mandate (work/<id>/* -> company.publish + Board)
├── AGENTS.md                                  # Shared company conventions (work/<id>/* -> independent review)
├── .sourdough/checks.json                     # Deterministic sd verify check catalog (Tier 3 protected)
├── .agents/skills/<skill-name>/SKILL.md       # Shared company skills (4 Day-0 prebuilt + promoted; Tier 3 Redaction Gate)
├── company/                                   # Shared company workspace (projects/, reports/, docs/)
└── agents/<id>/                               # Layer 2 [100% EMPLOYEE-OWNED R/W via standard git CLI]
    ├── AGENTS.md                              # Employee-owned operating manual (<= 200 lines / 16 KiB)
    ├── MEMORY.md                              # Curated semantic memory index (<= 200 lines / 16 KiB)
    ├── memory/
    │   ├── daily/                             # Daily append-only working logs (YYYY-MM-DD.md)
    │   └── topics/                            # Deep topic notes (<topic>.md, searched on demand via rg/cat)
    ├── state/
    │   └── progress.json                      # Compact structured cross-shift working state
    └── .agents/skills/<skill-name>/SKILL.md   # Employee procedural skills (native Progressive Disclosure)
```

---

## 2. Immutable Provider Identity, Unified ACP Execution & 3-Mode Steer (`ADR-18`)

### 2.1 Architectural Decision (`ADR-18`)
- **Objective:** Leverage open-source ACP (`Agent Client Protocol`) tooling (`acpx`, MIT) to drive all frontier coding-agent harnesses through **one single adapter** with zero Plane 2 MCP config overhead, keep session continuity effortless and aligned with KV prompt-cache windows, preserve strict per-shift `ShiftToken` fencing, and support clean operator steering without brittle tool-response hacks or vendor-specific duplex daemons.
- **Forces & Rejected Alternatives:**
  - *Treating an employee's provider/harness as freely swappable on an existing `agents` row* contradicts employee identity: changing from one provider's model/harness family to another produces a different agent rather than the same employee.
  - *Maintaining three separate vendor CLI adapters* (`codex exec`, `claude -p`, `gemini -p`) duplicates JSONL stream parsers, session-resume flags, and crash-fallback logic across every provider.
  - *Running `acpx` with a long-lived background daemon (`--ttl 300`) across shifts* locks the daemon to the previous shift's revoked `ShiftToken` (failing Shift 2 with `401 Unauthorized`) and introduces idle socket-daemon crash and zombie process-tree risks.
  - *Attaching Plane 2 `--mcp-config` servers* adds permanent schema context tax and cross-adapter HTTP Bearer forwarding fragility (`ADR-23`).
  - *Piggybacking steer messages onto unrelated tool JSON responses* corrupts schemas, misses non-tool stretches, and leaves ambiguous `Inbox` acknowledgment state.
  - *Requiring persistent `stdin` streams or vendor-specific RPC servers* breaks uniform `no-stdin` cloud sandbox portability and fails on harnesses lacking headless live-steer support.
- **Decision:** Lock four cohesive execution invariants:
  1. **Immutable Provider Identity:** Every `agents` record binds immutable `(adapter, provider)` columns directly in DB at `agent.hire` time. `agent.update` MAY update `execution_profile_ref` (model version, `reasoning_effort`, billing tier, `context_window_tokens`, `sandbox_image`) strictly within the **same `(adapter, provider)`**; any cross-provider change MUST fail closed (`DomainRefused`) and be executed as `agent.update(retire)` + `agent.hire`.
  2. **Unified `AcpAdapter` via `acpx --ttl 2` (`src/sourdough/agent/adapters/acp.py`, `ADR-45`):**
     - Standardizes Phase 1 execution on **one** adapter driving `codex` (`@agentclientprotocol/codex-acp`), `claude` (`@agentclientprotocol/claude-agent-acp`), `gemini` (`gemini --acp`), and future ACP-compliant harnesses through identical `no-stdin` commands (`acpx --ttl 2 --format json <agent> ...`, `cwd = /repo/agents/<id>`, zero `--mcp-config`; actions execute via pre-installed `sd` CLI & stdlib `sourdough_client`, `ADR-23`, `ADR-45`).
     - **`--ttl 2` Lifetime & Drain Rule (`ADR-45`):** Because `acpx --ttl 0` keeps the queue owner alive forever, `AcpAdapter` invokes `acpx --ttl 2` (2-second idle shutdown) paired with a bounded shift-end queue drain (`build_drain_request`) before warm container reuse. The queue owner flushes its ACP session snapshot cleanly to `~/.acpx/sessions/` and exits with all child threads (zero `PidsLimit` exhaustion, zero zombie processes under `Init: True`/`tini`), ensuring every subsequent Shift launches with the freshly minted `ShiftToken` env while natively reusing the warm session ledger (`resume -> load -> fresh` automatic fallback).
     - **Three-Harness Parity (`ADR-45`):** `openai_codex` uses `~/.codex/AGENTS.md` + `config.toml`; `anthropic_claude` receives Layer 1 via `--append-system-prompt` and mounts untracked `.claude/skills -> .agents/skills` symlinks excluded via `.git/info/exclude`; `google_gemini` configures `settings.json` `context.fileName: ["GEMINI.md", "AGENTS.md"]`.
     - `AgentAdapter` Protocol remains extensible so a direct-CLI or future ACP v2 HTTP/WS adapter can be plugged in without modifying Core OS if a specific provider requires it.
  3. **Work-Scoped Session Virtualization, Taint Isolation & Context-Pressure Rollover (`ADR-35`, `ADR-37`):**
     - **Scoped Sessions (`acpx -s <scope>`):** `CompanyDispatcher` (`company/context_vm.py`) routes every shift deterministically to `work-<short_work_id>` (single primary `work_id`), `consolidation` (always fresh), or `ops` (general coordination) rather than sharing one immortal `-s main` session across unrelated tasks.
     - **Warm Resume vs. Deterministic Fresh Reset (`sessions new`):** Within the same healthy scope on a warm sandbox, `AcpAdapter` resumes (`sessions ensure -> prompt`) to retain provider KV caches. A fresh session (`reset_session=True`) is triggered automatically on: (a) cold sandbox acquisition, (b) `consolidation` shifts, (c) tainted `(agent_id, session_scope)` after any abnormal termination (`failed`, `timed_out`, `interrupted`, hydrated across restarts via `AgentStateDir` JSONL), (d) closed terminal `WorkItem` scopes (`done`/`cancelled`), or (e) **profile-proportional context rollover** whenever the prior shift's `peak_context_tokens > int(context_window_tokens * session_rollover_ratio)`, injecting a bounded **Session Rollover Handoff** (`ShiftReceipt.outcome_summary` + pointer to `/repo/agents/<id>/memory/YYYY-MM-DD.md`) into `/tmp/shift_prompt.md`.
     - **Operational Turn Ceiling (`max_llm_requests_per_shift` & Adaptive `event_turn_limits`, `ADR-37`, `ADR-49`):** `CompanyDispatcher` resolves per-event-class turn ceilings (`work.input_requested`/`work.triaged_in`: `8`, `memory.consolidation_due`: `14`, general `work.*`/`timer.due`: `20`, capped by `SandboxPolicyConfig.max_llm_requests_per_shift`, default `24`, `0` disables), passing `--max-turns <N>` to `acpx` and enforcing the identical ceiling fail-closed (`HTTP 429 shift_turn_limit`) inside `LlmProxyService` across all providers (`REQ-FIN-04` telemetry-only preserved). Optional `CompanyConfig.dreaming_profile_ref` allows lighter same-`(adapter, provider)` models for consolidation shifts.
  4. **Clean 3-Mode Operator Steer (Zero Hacks):**

| Mode | Trigger | Normative Behavior |
|---|---|---|
| **1. `Follow-up`** *(Default)* | Standard work entry or directive (`work.comment` or `board.steer` `follow_up`) while employee is mid-shift | Does **NOT** interrupt the active Shift. Enqueues into `Inbox` (Board directives carry `priority = 0`). Immediately after the active Shift finishes cleanly, the next Shift runs via warm ACP resume with the new input. |
| **2. `Interrupt & Redirect`** *(Explicit Steer)* | Explicit operator steer (`POST /v1/admin/agents/{id}/steer`, `mode="interrupt_redirect"`) requiring immediate course correction | (1) Plane 1 issues cooperative `acpx <agent> cancel -s <scope>` (`session/cancel`, escalating to `SIGINT` -> `SIGTERM` after grace window); (2) settles current Shift as `status = 'interrupted'` while preserving the Warm Sandbox working tree without pushing partial `agents/<id>/` edits; (3) immediately dispatches the next Shift with the `priority = 0` steer directive (`acpx` automatically executes `resume -> load -> fresh`, and any partial disk edits remain inspectable via `git diff`). |
| **3. `Emergency Pause`** *(Kill Switch)* | `Operational Pause` (`company:all`, `agent:<id>`, `connector:<name>`) | Synchronous `0ms` `ShiftToken` revocation + `ExecHandle.kill()` + dispatch halt until explicitly released. |

- **Consequences & Trade-Offs:**
  - *Gained:* Single adapter covering all 3 frontier harnesses + future ACP harnesses; uniform NDJSON telemetry, cooperative `cancel`, and `resume -> load -> fresh` recovery; zero per-shift token staleness (`--ttl 2` + drain); zero `--mcp-config` fragility; zero cold-cache rewrite bills.
  - *Accepted Trade-Off:* `deploy/agent-sandbox.Dockerfile` bundles `tini`, `acpx`, official ACP adapter packages, provider CLIs, `sd` CLI, and `sourdough_client` (verified in Phase 1A/Phase 2 live container smoke tests; direct-CLI fallback remains cleanly supported via `AgentAdapter`).

### 2.2 Shift Execution, Warm Resume & 3-Mode Steer Flow

```mermaid
flowchart TB
  IN["New Event -> Inbox"] --> BUSY{"Employee currently\nrunning a Shift?"}
  BUSY -->|"No"| WARM{"Warm Sandbox alive &\nnot post-Consolidation?"}
  WARM -->|"Yes"| RES["acpx --ttl 2 --format json\nprompt -s <scope> (resume -> load -> fresh)\nwith fresh ShiftToken env (0 MCP config)"]
  WARM -->|"No (Cold / Reset)"| FRESH["acpx --ttl 2 --format json\nsessions new -> prompt -s <scope>\n(Clean Fresh Context)"]

  BUSY -->|"Yes: Follow-up (Default)"| Q["Stay queued in Inbox (Board priority=0)\nRuns immediately after current Shift finishes"]
  BUSY -->|"Yes: Interrupt & Redirect"| CANCEL["acpx cancel -s <scope> (fallback SIGINT/SIGTERM)\nSettle Shift='interrupted' (keep Warm tree)\n-> Immediate next Shift with priority=0 steer"]
  BUSY -->|"Yes: Emergency Pause"| PAUSE["0ms ShiftToken Revoke + ExecHandle.kill()\nHalt all dispatch until released"]
```

---

## 3. Git-Native File Memory & Guardrailed `Memory Consolidation` (`ADR-19`)

### 3.1 Architectural Decision (`ADR-19`)
- **Objective:** Keep employee memory 100% transparent, portable, inspectable via native tools (`rg`/`cat`/`git diff`), and immune to container loss or memory wipeouts—without deploying black-box vector databases or custom memory servers.
- **Forces & Rejected Alternatives:**
  - *External vector memory servers* introduce extra stateful infrastructure, opacity, and sync drift against Git-versioned work.
  - *Allowing external CLIs to write to their default container-home auto-memory paths* (`~/.claude/projects/.../memory/`, `~/.codex/memories/`, `~/.gemini/`) silently loses employee memory whenever a sandbox container recycles.
  - *Unbounded append-only `MEMORY.md` files* degrade attention and trigger intra-shift autocompact thrashing; conversely, unguarded LLM consolidation runs risk accidentally deleting essential memory.
- **Decision:** Standardize memory exclusively on **Git-backed plain Markdown inside `/repo/agents/<id>/`** paired with a **guardrailed scheduled consolidation Shift**:
  1. **Disable Ephemeral Container-Local CLI Memory:** Staged CLI configs MUST disable container-local auto-memory persistence (`~/.claude/.../memory/`, `~/.codex/memories/`, `~/.gemini/`) so 100% of durable memory is written into `/repo/agents/<id>/` and persisted to `RepoStore`.
  2. **Three-File Personal Memory Layout:**
     - `/repo/agents/<id>/MEMORY.md`: Curated long-term semantic index strictly capped at **`<= 200 lines` and `<= 16 KiB`**.
     - `/repo/agents/<id>/memory/YYYY-MM-DD.md`: Append-only daily working notes recording active context, decisions, and observations during regular shifts.
     - `/repo/agents/<id>/memory/<topic>.md`: Deep reference notes searched on demand via `rg`/`cat`.
  3. **Wired End-to-End 3-Stage Dreaming Engine & Guardrailed `Memory Consolidation` (`src/sourdough/agent/consolidation.py`, `ADR-40`, `ADR-48`, `REQ-SYS-15`, `REQ-EVL-13`):**
     - **Universal 2-Rhythm Timer Emission (`ADR-46`):** Every employee hired via `AgentService.hire()` (both founding bootstrap and runtime hiring) atomically receives two staggered universal rhythms: `work-checkin` (`timer.due`) and `dreaming` (daily staggered `memory.consolidation_due` carrying `min_shifts=3`). `TimerScheduler` remains 100% pure cron/interval (zero DB backlog inspection) and allowlists `_ALLOWED_LIFECYCLE_TOPICS = {"memory.consolidation_due", "work.outcome_due"}`.
     - **Self-Loop-Free Idle Skip (`$0`) via `ConsolidationPlannerPort`:** Wired into `CompanyDispatcher` in `server.py`. Before acquiring any sandbox or minting tokens, `ConsolidationPlanner.plan(agent_id, min_shifts=...)` inspects non-consolidation, non-`no_op` `ShiftReceipt` entries (newest-first bounded scan), post-completion `work_entries(kind="outcome")` (for both assigned and `created_by` delegated works), and recent critique/denial feedback (`review_feedback`, `escalation`, failed `verification`) since the persisted `(last_consolidated_shift_id, last_consolidated_entry_id, last_consolidated_feedback_entry_id)` cursors—suppressing re-runs while a prior `consolidation-review/*` diversion remains unreviewed without new activity. When thresholds are unmet, `CompanyDispatcher` short-circuits immediately (`0` container execs, `0` LLM calls, `$0`), marks the inbox item `done`, and preserves cursors.
     - **Fresh Shift, Clean Line-Aligned Digests & 3-Stage Dreaming Guidance:** When `should_run` is `True`, the shift executes strictly as a Fresh Shift (`session_scope="consolidation"`, `reset_session=True`) on the employee's own `(adapter, provider)`. `AgentShiftRunner` stages compact line-aligned JSONL digests (omitting raw 4 KiB `stdout_tail`/`stderr_tail`) at `/tmp/consolidation_input/recent_shifts.jsonl`, `/tmp/consolidation_input/recent_outcomes.jsonl`, and `/tmp/consolidation_input/recent_feedback.jsonl` (`<= 12 KiB`, scrubbed in `finally`), appends 3-Stage Dreaming instructions (Stage 1: contrastive `ADD/PATCH/DEPRECATE` on `MEMORY.md` & `memory/topics/`; Stage 2: personal skill crystallization in `agents/<id>/.agents/skills/<name>/SKILL.md` with `negative_triggers`; Stage 3: cross-role shared skill promotion via `work/<id>/skill-*` PR + SoD merge into `/repo/.agents/skills/`), and resets the warm session afterward.
     - **Deterministic `pre-receive` Sanity & Redaction Gates (3 Rules):**
       1. **Size Ceiling:** Reject push (`403`) on both `main` and `work/*` if `MEMORY.md` or `AGENTS.md` exceeds `200 lines` or `16 KiB`.
       2. **Anti-Wipeout Guard & Clean Diversion:** If a single consolidation pass shrinks `MEMORY.md` line count by **`> 50%`**, `pre-receive` rejects `main`, `git_sync.py` diverts the commit cleanly onto `consolidation-review/<agent_id>/<shift_id>` without rebasing or `--force`, and `CompanyDispatcher` emits `agent.consolidation_flagged` while **holding cursors unadvanced** and recording a diversion marker to suppress redundant re-runs.
       3. **Private-to-Shared Redaction Gate (`runtime/repos/skill_gate.py`):** Reject push (`403`) on any branch modifying `.agents/skills/**` if content embeds private desk paths (`/repo/agents/<id>/`), credential patterns, or system-override prompt strings.
     - **Atomic Post-Push Cursor Advance:** `ConsolidationPlanner.advance_cursor()` runs strictly AFTER a clean `succeeded` consolidation shift commits and pushes to `main`.

---

## 4. Operational Hygiene, Subagent Layering & 4-Tier Self-Modification Safety (`ADR-20`)

### 4.1 Architectural Decision (`ADR-20`)
- **Objective:** Prevent runaway intra-shift token burn and unsafe company-wide self-modification using minimal, deterministic server controls—without adding fuzzy heuristics that false-positive on legitimate multi-shift work.
- **Decision:**
  1. **Silent Exit (`NO_OP`):** When a shift (such as a periodic check) determines zero action is needed and leaves `/repo/agents/<id>/` clean (`git status --porcelain == ""`), Shift-end `git_sync.py` MUST skip creating empty commits and emit zero channel noise.
  2. **Deterministic Intra-Shift Tool-Repeat Guard (`ActionGateway`):** Repeating the exact same `(action, canonical_args)` **`>= 3` consecutive times** within a single Shift MUST fail closed with `thrashing_detected`, instructing the employee to change strategy or escalate. *(Local shell/file loops are bounded by the external CLI's native loop detector and `shift_timeout_seconds`; cross-agent chat loops are bounded by `EventRouter` `loop_depth < max_loop_depth` (default `12`). Ambiguous cross-shift "no-progress" counters are intentionally omitted.)*
  3. **Ephemeral Subagents vs. Company Delegation:** External harnesses MAY spawn internal ephemeral subagents for context hygiene (e.g., parallel codebase search) strictly inside the employee's existing sandbox and `Permissions Boundary`. Any task requiring Separation of Duties, different permissions, or persistent multi-shift ownership MUST be delegated via company `work_items` or `agent.hire`.
  4. **Four-Tier Self-Modification Safety Model:**

| Tier | Paths / Surface | Employee Mutability & Governance |
|---|---|---|
| **Tier 1 · Working Logs** | `/repo/agents/<id>/memory/**` | Autonomous employee R/W via standard `git` CLI (Plane 1 `pre-receive` path-checked). |
| **Tier 2 · Personal Instructions & Skills** | `/repo/agents/<id>/AGENTS.md`, `/repo/agents/<id>/.agents/skills/**`, `/repo/agents/<id>/MEMORY.md` | Autonomous employee R/W subject to `<= 200 lines / 16 KiB` cap on `AGENTS.md`/`MEMORY.md`, Consolidation anti-wipeout guard, and instant Git rollback (`RepoStore.rollback()`). |
| **Tier 3 · Company Shared Instructions, Charter, Checks & Skills** | `/repo/CHARTER.md`, `/repo/AGENTS.md`, `/repo/.sourdough/**`, `/repo/.agents/skills/**` | Direct `main` push ALWAYS rejected (`403`). Promoted ONLY via feature branch (`work/<id>/<slug>`), `company.publish` (GitHub PR + CI or Local Git `propose` -> `merge`), Private-to-Shared Redaction Gate on `.agents/skills/**`, and independent reviewer approval (peer/Audit employee or Board). Self-merge strictly prohibited. |
| **Tier 4 · OS Guardrails, Mission, Policy & Secrets** | Layer 1 global/system staging, `agents.mission`, `StateStore` `policy_*`, `config.json`, `SecretStore` | Completely immutable to employees (enforced outside `/repo` and inside Plane 1). |

---

## 5. Role-Free Founding Team Starter Kit (`ADR-21`)

### 5.1 Architectural Decision (`ADR-21`)
- **Objective:** Launch every new company with immediate Day-1 organizational Separation of Duties and trustworthy financial books—providing a founding **Executive (`ceo`)** and **Finance & Accounting (`finance`)** pair without hardcoding a single role enum in Core Company OS (`REQ-CORE-02`, `REQ-FIN-06`).
- **Decision:** Package Day-0 company initialization as an external declarative starter bundle (`templates/founding/`) consumed once by `sourdough init` (`ADR-25`, never duplicating `team.yaml` inside the live `/repo`):
  1. **Founding Pair (Ordinary `agents` Rows + Disjoint `policy_bindings` & `Permissions Boundary`):**

| Seed Attribute | Executive (`ceo`) | Finance & Accounting (`finance`) |
|---|---|---|
| **Layer 1 Assigned Mission (`agents.mission`)** | Deliver `/repo/CHARTER.md`: decompose objectives into `work_items`, hire and delegate specialists within boundary, review outcomes, report to Board. | Maintain balanced double-entry Corporate Ledger (`ledger_*`), reconcile 4 authoritative sources (`usage.report`, `outbox.list`, `audit.list`, read-only external statements), post fixed subscription invoices and settled external revenues/fees, alert anomalies and unreconciled `outcome_unknown` items. |
| **Initial `/repo/agents/<id>/AGENTS.md`** *(Employee R/W)* | Prioritization checklist, least-privilege hiring rules, executive reporting format *(freely optimized over time)*. | Reconciliation checklist (rely strictly on authoritative data sources, never informal chat claims), reversal-only correction rules *(freely optimized over time)*. |
| **Granted Permissions (`grant` ∩ `boundary`)** | `work.*`, `timer.*`, `subscription.*`, `agent.list`/`hire`/`update`, `policy.list`/`upsert`/`binding` *(non-escalating)*, `company.status`/`publish`, read-only `ledger.accounts(list)`/`transactions`/`report`, `usage.report`, `outbox.list`, `audit.list`. | `ledger.*` (`accounts`, `post`, `transactions`, `report`), `usage.report`, `outbox.list`, `audit.list`, `work.*`, `timer.*`, `subscription.*`, `company.status`/`publish`, plus explicitly bound read-only external data/statement connector actions. |
| **Explicit Boundary Exclusions** | **ZERO `ledger.post` / ledger mutation rights**; no unapproved `live` external mutations. | **ZERO `agent.hire`/`update` or `policy.*` rights**; **ZERO mutating operational external connector actions**. |
| **Seeded `event_subscriptions`** | `agent.sync_conflict` (`resource_filter="agent:ceo"`), `connector.*.outcome_unknown`, `agent.consolidation_flagged`, `company.health_alert` *(+ direct work assignments, elicitations & mentions)*. | `connector.*.financial.settled`, `connector.*.outcome_unknown`, `agent.sync_conflict` (`resource_filter="agent:finance"`) *(+ direct work assignments, elicitations & mentions)*. |
| **Seeded `timers`** | Zero bespoke role timers in `team.yaml`. Universal staggered 2-rhythm baseline (`work-checkin` + `dreaming`) auto-provisioned by `AgentService.hire()`; self-manages domain routines via `timer.set`. | Zero bespoke role timers in `team.yaml`. Universal staggered 2-rhythm baseline (`work-checkin` + `dreaming`) auto-provisioned by `AgentService.hire()`; self-manages reconciliation/close routines via `timer.set`. |

  2. **Reusable Specialist Policy Presets (`templates/founding/team.yaml`, `ADR-40`):** Seeds ready-to-bind least-privilege templates (`specialist-contributor-policy` for autonomous delivery without `agent.hire`/`policy.*`/`ledger.post` and `independent-reviewer-policy` for independent peer review, verification, and `company.publish` merges) plus descriptive founding `role` labels (`Executive Lead`, `Finance & Accounting`) and immutable distinct `name` / `avatar { type, color }` allocation through unified `AgentService.hire()`.
  3. **Seeded Starter Chart of Accounts (`ledger_accounts`, USD default `minor_exponent = 6`):**
     `asset:cash:operating`, `liability:accounts_payable`, `equity:capital`, `revenue:operations`, `expense:ai:api_usage`, `expense:ai:subscription`, `expense:external:fees`.
  4. **Idempotent Founding `Initiative` Kickoff (`ADR-44`):** Zero free-form chat channels are seeded. When `--start` / `start=true` is passed to bootstrap, Control Plane idempotently creates the founding `Initiative` (`idempotency_key = "bootstrap:kickoff:v1"`, `assignee_id = "ceo"`, `reviewer_id = "board:owner"`) to kick off execution cleanly via `work.assigned`.
  5. **Explicit Authoritative Data-Source Binding (Default-Deny Preserved):** Whenever Board registers a new external connector providing financial statements or authoritative business data, Board explicitly binds that connector's Read-Only actions to the `finance` employee's policies (no implicit wildcard grant to arbitrary future connectors).

---

## 6. Normative Requirements (`REQ-AGT-01`..`10`)

- `REQ-AGT-01` (**Physical Two-Layer Context Split**): Company-enforced rules, `agents.mission`, and 4 Layer 1 OS `SKILL.md` playbooks MUST stage exclusively into the external harness's global/system layer outside `/repo`; `/repo/agents/<id>/` MUST remain 100% employee-owned R/W with zero Control-Plane-projected files.
- `REQ-AGT-02` (**Standard Hierarchical Skill Discovery Path**): Employee skills MUST reside under `/repo/agents/<id>/.agents/skills/<name>/SKILL.md` and company shared skills under `/repo/.agents/skills/<name>/SKILL.md`, relying on native external harness Progressive Disclosure from `cwd = /repo/agents/<id>` (with ephemeral `.git/info/exclude`d symlinks for `anthropic_claude` if needed so Git remains vendor-neutral).
- `REQ-AGT-03` (**Immutable Provider Identity**): `agents` MUST persist immutable `(adapter, provider)` columns at `agent.hire`; `agent.update` MUST reject cross-provider changes fail-closed (`DomainRefused`).
- `REQ-AGT-04` (**ACP Single-Adapter & `--ttl 2` Bounded Lifecycle**, updated by `ADR-45`): Default Phase 1 execution MUST use `AcpAdapter` (`acpx --ttl 2 --format json` + shift-end queue drain, zero `--mcp-config`) so every Shift receives a fresh `ShiftToken` env for `sd` CLI / `sourdough_client` and leaves zero immortal background queue owners after completion.
- `REQ-AGT-05` (**Two-Line Session Lifecycle**): `AcpAdapter` MUST resume the warm session (`resume -> load -> fresh`) while the sandbox stays alive, and MUST start a fresh session (`sessions new`) on cold sandbox acquisition or immediately following `Memory Consolidation`.
- `REQ-AGT-06` (**Clean 3-Mode Steer**): Control Plane MUST distinguish `Follow-up` (non-interrupting `Inbox` enqueue), `Interrupt & Redirect` (`acpx cancel` -> `interrupted` without pushing partial edits -> immediate `priority = 0` Shift), and `Emergency Pause` (`0ms` token revoke + `kill`), and MUST NOT inject steer text into unrelated action responses.
- `REQ-AGT-07` (**Git-Only Durable Memory**): Staged CLI configs MUST disable container-local ephemeral auto-memory directories; durable employee memory MUST reside exclusively in `/repo/agents/<id>/MEMORY.md` and `/repo/agents/<id>/memory/`.
- `REQ-AGT-08` (**Consolidation Idle Skip & Pre-Push Sanity Gates**): `Memory Consolidation` MUST skip when zero non-NO-OP shifts occurred since the last cursor, MUST run on the employee's own `(adapter, provider)`, MUST reject `MEMORY.md` or `AGENTS.md` exceeding `200 lines / 16 KiB`, MUST divert `> 50%` single-pass `MEMORY.md` line drops to `consolidation-review/<agent_id>/<shift_id>`, and MUST advance the cursor strictly post-push.
- `REQ-AGT-09` (**Intra-Shift Tool-Repeat Guard & `NO_OP` Hygiene**): `ActionGateway` MUST fail closed (`thrashing_detected`) when an identical `(action, canonical_args)` repeats `>= 3` consecutive times in a single Shift; `NO_OP` shifts with a clean `/repo/agents/<id>/` tree MUST produce zero empty Git commits.
- `REQ-AGT-10` (**4-Tier Self-Modification & Day-0 SoD Starter Kit**): Shared `/repo/CHARTER.md`, `/repo/AGENTS.md`, and `/repo/.agents/skills/**` mutations MUST pass independent peer/Board review via `work/<id>/<slug>` and `company.publish` (self-merge prohibited); Day-0 external starter bundles (`templates/founding/`) MUST provision disjoint Executive and Finance/Accounting policies with zero hardcoded role enums in Core OS.

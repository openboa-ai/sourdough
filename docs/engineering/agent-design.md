# Agent Internal Architecture & Operating Model (`agent-design.md`)

Document Class: **Normative Agent Design Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Shift Execution Protocol](shift-protocol.md) · [Implementation Architecture](implementation-architecture.md) · [Glossary](../glossary.md)

This specification defines how autonomous **Employees (Agents)** operate inside Sourdough's isolated Execution Plane (`ADR-17`..`ADR-21`): physical separation between Control-Plane-enforced rules and employee-owned `/agent` state, immutable provider identity, unified ACP (`Agent Client Protocol`) execution, warm-sandbox session continuity and 3-mode steering, Git-native file memory and guardrailed `Memory Consolidation`, intra-shift operational hygiene, 4-tier self-modification governance, and the role-free Day-0 founding starter kit.

---

## Design Review Status

All five Track A design decisions (`ADR-17`..`ADR-21`) are locked prior to implementation:

| ADR | Scope | Status |
|---|---|---|
| **`ADR-17`** | Two-Layer Harness Context Separation (Company Global/System Layer vs. 100% Employee-Owned `/agent` Git + `/company` Shared Conventions) | **LOCKED (Normative)** |
| **`ADR-18`** | Immutable Provider Identity, Unified ACP Single-Adapter Execution (`acpx --ttl 0`), Two-Line Session Lifecycle & Clean 3-Mode Steer | **LOCKED (Normative)** |
| **`ADR-19`** | Git-Native File Memory (`MEMORY.md` + `memory/YYYY-MM-DD.md` + `memory/<topic>.md`), Disabled Ephemeral CLI Memory & Guardrailed `Memory Consolidation` | **LOCKED (Normative)** |
| **`ADR-20`** | Operational Hygiene (`NO_OP`, Intra-Shift Tool-Repeat Guard), Ephemeral Subagent vs. Company Delegation Layering & 4-Tier Self-Modification Safety | **LOCKED (Normative)** |
| **`ADR-21`** | Role-Free Founding Team Starter Kit (Executive + Finance/Accounting Day-1 Separation of Duties, Starter Chart of Accounts & Channels) | **LOCKED (Normative)** |

---

## 1. Two-Layer Harness Context Separation & 100% Employee-Owned `/agent` (`ADR-17`)

### 1.1 Architectural Decision (`ADR-17`)
- **Objective:** Maximize native capabilities of external coding-agent harnesses (`codex`, `claude`, `gemini` via ACP) while allowing every employee to freely edit and optimize its own operating instructions (`/agent/AGENTS.md`) and procedural skills (`/agent/.agents/skills/`)—without allowing prompt injection or self-modification to overwrite company-enforced rules or assigned mission boundaries.
- **Forces & Rejected Alternatives:**
  - *Writing Control-Plane-enforced read-only files directly inside `/agent` Git* (and discarding employee edits during `git_sync.py`) creates dual-ownership conflicts inside `/agent` and prevents employees from refining their own `AGENTS.md` or procedural skills.
  - *Re-implementing custom skill frontmatter parsers or prompt-index generators in Plane 1* duplicates native Progressive Disclosure already built into frontier coding-agent harnesses.
  - *Mixing company-specific runtime rules into `/agent` Git* breaks clean portability when exporting or transferring an employee's `/agent` repository.
- **Decision:** Separate instructions and skills strictly into **two physical layers** aligned with native external harness discovery paths:
  1. **Layer 1 — Company/OS-Enforced Layer (Read-Only, Staged Outside `/agent` Git in Container Runtime Global/System Scope):**
     - Staged fresh per Shift by Plane 1 (`AgentRunner` + `AgentAdapter`) into the harness's native global/system paths outside `/agent`:
       - **Codex:** `~/.codex/AGENTS.md` + `~/.codex/skills/`
       - **Claude:** `--append-system-prompt-file /tmp/sourdough/system.md` + `~/.claude/skills/`
       - **Gemini:** `~/.gemini/GEMINI.md` + `~/.gemini/skills/` (with `settings.json` `"context": {"fileName": ["AGENTS.md"]}`)
     - Contains strictly: (a) company security, honesty, MCP usage, and `NO_OP` operating contract, (b) the employee's company-assigned official **Mission, Scope & Active Capability Summary**, and (c) company-wide baseline skills projected read-only from `/company/.agents/skills/`.
     - Never committed to `/agent` Git and never writable by the employee.
  2. **Layer 2 — Employee Self-Owned Layer (`100%` Read-Write Inside `/agent` Git):**
     - `/agent` is **exclusively owned by the employee** (zero Control-Plane-projected paths inside `/agent`; zero projected-path discard logic in `git_sync.py`):
       - `/agent/AGENTS.md` — Employee-authored and self-optimizable operating manual (`<= 200 lines / 16 KiB` cap).
       - `/agent/.agents/skills/<name>/SKILL.md` — Open-standard skill bundles natively discovered with Progressive Disclosure (YAML frontmatter `name`/`description` indexed automatically by the external harness; body and bundled `scripts/`/`references/` loaded on demand).
       - `/agent/MEMORY.md` — Curated semantic memory index (`<= 200 lines / 16 KiB` cap).
       - `/agent/memory/YYYY-MM-DD.md` & `/agent/memory/<topic>.md` — Daily working logs and deep topic notes.
  3. **Shared Company Conventions (`/company` Git):**
     - `/company/AGENTS.md` defines shared repository and operational conventions (loaded natively whenever working inside `/company`).
     - `/company/.agents/skills/<name>/SKILL.md` houses promoted company-wide shared skills (projected read-only into Layer 1 global skills per Shift).
- **Consequences & Trade-Offs:**
  - *Gained:* Zero split-ownership inside `/agent` Git; full employee self-optimization of `AGENTS.md` and `.agents/skills/` with instant Git rollback; 100% native Progressive Disclosure across Codex, Claude, and Gemini with zero custom skill indexer in Plane 1; clean employee portability.
  - *Accepted Trade-Off:* `AgentAdapter` MUST map Layer 1 staging paths accurately for each supported harness and verify they remain outside `/agent`.

### 1.2 Physical Workspace & Ownership Layout

```text
Plane 2 Container Runtime (Ephemeral per Sandbox — Never Committed to /agent Git)
├── <CLI Global/System Layer>                  # Layer 1 [READ-ONLY]: Company OS contract, assigned Mission/KPI,
│   ├── global instructions (system/AGENTS/GEMINI.md)   # active capability summary (KV-cache stable prefix: 0 timestamps)
│   └── global skills/                         # Company baseline skills staged from /company/.agents/skills/
└── /tmp/
    ├── shift_prompt.md                        # Dynamic Suffix: claimed Inbox trigger events + active work_items summary
    └── sourdough_mcp.json                     # Ephemeral ShiftToken MCP config (--mcp-config)

/agent/ (Per-Employee Remote Git — Layer 2 [100% READ-WRITE BY EMPLOYEE])
├── AGENTS.md                                  # Employee-owned operating manual (<= 200 lines / 16 KiB)
├── MEMORY.md                                  # Curated semantic memory index (<= 200 lines / 16 KiB)
├── memory/
│   ├── YYYY-MM-DD.md                          # Daily append-only working log
│   └── <topic>.md                             # Deep topic notes (searched on demand via rg/cat)
└── .agents/
    └── skills/<skill-name>/SKILL.md           # Employee procedural skills (native Progressive Disclosure)

/company/ (Shared Company Remote Git — Feature Branches agent/{id}/* -> PR)
├── CHARTER.md                                 # Founding mandate & verifiable institutional objective
├── AGENTS.md                                  # Shared company engineering & operational conventions
└── .agents/
    └── skills/<skill-name>/SKILL.md           # Peer-reviewed company-wide skills (main branch via company.publish)
```

---

## 2. Immutable Provider Identity, Unified ACP Execution & 3-Mode Steer (`ADR-18`)

### 2.1 Architectural Decision (`ADR-18`)
- **Objective:** Leverage open-source ACP (`Agent Client Protocol`) tooling (`acpx`, MIT) to drive all frontier coding-agent harnesses through **one single adapter**, keep session continuity effortless and aligned with KV prompt-cache windows, preserve strict per-shift `ShiftToken` fencing, and support clean operator steering without brittle tool-response hacks or vendor-specific duplex daemons.
- **Forces & Rejected Alternatives:**
  - *Treating an employee's provider/harness as freely swappable on an existing `agents` row* contradicts employee identity: changing from one provider's model/harness family to another produces a different agent rather than the same employee.
  - *Maintaining three separate vendor CLI adapters* (`codex exec`, `claude -p`, `gemini -p`) duplicates JSONL stream parsers, MCP config serializers, session-resume flags, and crash-fallback logic across every provider.
  - *Running `acpx` with a long-lived background daemon (`--ttl 300`) across shifts* locks the daemon to the previous shift's revoked `ShiftToken` and MCP headers (failing Shift 2 with `401 Unauthorized`) and introduces idle socket-daemon crash and zombie process-tree risks.
  - *Piggybacking steer messages onto unrelated MCP tool JSON responses* corrupts tool schemas, misses non-MCP work stretches, and leaves ambiguous `Inbox` acknowledgment state.
  - *Requiring persistent `stdin` streams or vendor-specific RPC servers (`codex app-server`, `claude --input-format stream-json`)* breaks uniform `no-stdin` cloud sandbox portability and fails on harnesses lacking headless live-steer support.
- **Decision:** Lock four cohesive execution invariants:
  1. **Immutable Provider Identity:** Every `agents` record binds an immutable `(adapter, provider)` tuple at `agent.hire` time. `agent.update_profile` MAY update model version, `reasoning_effort`, billing tier, or resource limits strictly within the **same `(adapter, provider)`**; any cross-provider change MUST fail closed (`DomainRefused`) and be executed as `agent.retire` + `agent.hire`.
  2. **Unified `AcpAdapter` via `acpx --ttl 0` (`src/sourdough/agent/adapters/acp.py`):**
     - Standardizes Phase 1 execution on **one** adapter driving `codex` (`@agentclientprotocol/codex-acp`), `claude` (`@agentclientprotocol/claude-agent-acp`), `gemini` (`gemini --acp`), and future ACP-compliant harnesses through identical `no-stdin` commands (`acpx --ttl 0 --format json --mcp-config /tmp/sourdough_mcp.json <agent> ...`).
     - **`--ttl 0` Lifetime Rule:** The `acpx` owner process stays alive strictly for the duration of the active Shift (supporting cooperative `acpx <agent> cancel -s main` mid-shift) and exits cleanly the instant the Shift ends (zero idle background daemons, zero zombie processes). Every subsequent Shift launches fresh with the newly minted `ShiftToken` env and `--mcp-config` while natively reusing the warm session ledger on sandbox disk (`resume -> load -> fresh` automatic fallback).
     - `AgentAdapter` Protocol remains extensible so a direct-CLI or future ACP v2 HTTP/WS adapter can be plugged in without modifying Core OS if a specific provider requires it.
  3. **Two-Line Session Lifecycle Policy:**
     - **Warm Sandbox alive:** Resume the active ACP session (`resume -> load -> fresh` built into `acpx`), leveraging warm provider KV caches, native multi-turn loops, and native intra-shift Auto-Compaction with zero Plane 1 session-file backup code.
     - **Cold Sandbox (recreated after `idle_timeout_seconds`) OR immediately after `Memory Consolidation`:** Start a brand-new ACP session (`sessions new`), hydrated cleanly from Layer 1 + `/agent/AGENTS.md` + `/agent/MEMORY.md` + recent `/agent/memory/YYYY-MM-DD.md` + Git + MCP Pull.
  4. **Clean 3-Mode Operator Steer (Zero Hacks):**

| Mode | Trigger | Normative Behavior |
|---|---|---|
| **1. `Follow-up`** *(Default)* | Standard message or directive (`message.post`) while employee is mid-shift | Does **NOT** interrupt the active Shift. Enqueues into `Inbox` (Board messages carry `priority = 0`). Immediately after the active Shift finishes cleanly, the next Shift runs via warm ACP resume with the new input. |
| **2. `Interrupt & Redirect`** *(Explicit Steer)* | Explicit operator steer (`shift.interrupt` + directive) requiring immediate course correction | (1) Plane 1 issues cooperative `acpx <agent> cancel -s main` (`session/cancel`, escalating to `SIGINT` -> `SIGTERM` after grace window); (2) settles current Shift as `status = 'interrupted'` while preserving the Warm Sandbox working tree without committing half-finished `/agent` edits; (3) immediately dispatches the next Shift with the `priority = 0` steer directive (`acpx` automatically executes `resume -> load -> fresh`, and any partial disk edits remain inspectable via `git diff`). |
| **3. `Emergency Pause`** *(Kill Switch)* | `Operational Pause` (`company:all`, `agent:<id>`, `connector:<name>`) | Synchronous `0ms` `ShiftToken` revocation + `ExecHandle.kill()` + dispatch halt until explicitly released. |

- **Consequences & Trade-Offs:**
  - *Gained:* Single adapter covering all 3 frontier harnesses + future ACP harnesses; uniform NDJSON telemetry, `--mcp-config`, cooperative `cancel`, and `resume -> load -> fresh` recovery; zero per-shift token staleness (`--ttl 0`); zero MCP response pollution; zero cold-cache rewrite bills.
  - *Accepted Trade-Off:* `deploy/agent-sandbox.Dockerfile` bundles `acpx` and official ACP adapter packages alongside provider CLIs (verified in Phase 1A/Phase 2 live container smoke tests; direct-CLI fallback remains cleanly supported via `AgentAdapter`).

### 2.2 Shift Execution, Warm Resume & 3-Mode Steer Flow

```mermaid
flowchart TB
  IN["New Event -> Inbox"] --> BUSY{"Employee currently\nrunning a Shift?"}
  BUSY -->|"No"| WARM{"Warm Sandbox alive &\nnot post-Consolidation?"}
  WARM -->|"Yes"| RES["acpx --ttl 0 --format json\nprompt -s main (resume -> load -> fresh)\nwith fresh ShiftToken & --mcp-config"]
  WARM -->|"No (Cold / Reset)"| FRESH["acpx --ttl 0 --format json\nsessions new -> prompt -s main\n(Clean Fresh Context)"]

  BUSY -->|"Yes: Follow-up (Default)"| Q["Stay queued in Inbox (Board priority=0)\nRuns immediately after current Shift finishes"]
  BUSY -->|"Yes: Interrupt & Redirect"| CANCEL["acpx cancel -s main (fallback SIGINT/SIGTERM)\nSettle Shift='interrupted' (keep Warm tree)\n-> Immediate next Shift with priority=0 steer"]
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
- **Decision:** Standardize memory exclusively on **Git-backed plain Markdown inside `/agent`** paired with a **guardrailed scheduled consolidation Shift**:
  1. **Disable Ephemeral Container-Local CLI Memory:** Staged CLI configs MUST disable container-local auto-memory persistence (`~/.claude/.../memory/`, `~/.codex/memories/`, `~/.gemini/`) so 100% of durable memory is written into `/agent` and synced to `RepoStore`.
  2. **Three-File `/agent` Memory Layout:**
     - `/agent/MEMORY.md`: Curated long-term semantic index strictly capped at **`<= 200 lines` and `<= 16 KiB`**.
     - `/agent/memory/YYYY-MM-DD.md`: Append-only daily working notes recording active context, decisions, and observations during regular shifts.
     - `/agent/memory/<topic>.md`: Deep reference notes searched on demand via `rg`/`cat`.
  3. **Guardrailed `Memory Consolidation` (`src/sourdough/agent/consolidation.py`):**
     - Triggered by recurring `memory.consolidation_due` timer, running strictly as a **standard Fresh Shift on the employee's own `(adapter, provider)`** (never cross-provider) and resetting the warm session afterward.
     - **Idle Skip (`$0`):** If zero non-NO-OP shifts have completed since the consolidation cursor in `AgentStateDir`, skip execution without starting a sandbox or calling any LLM.
     - **Redacted Digest Input:** Plane 1 stages compact, redacted summaries of recent `AgentStateDir` JSONL sessions (decisions, tool outcomes, errors, peer feedback) under `/tmp/consolidation_input/recent_shifts.jsonl` via `write_file()`.
     - **Deterministic Pre-Push Sanity Gate (2 Rules before `git_sync.py` pushes to `main`):**
       1. **Size Ceiling:** Reject push if `MEMORY.md` exceeds `200 lines` or `16 KiB` (and enforce the identical `200 lines / 16 KiB` cap on `/agent/AGENTS.md` across all shifts).
       2. **Anti-Wipeout Guard:** If a single consolidation pass shrinks `MEMORY.md` line count by **`> 50%`**, divert the commit off `main` onto `consolidation-review/{agent_id}/{shift_id}` and emit `agent.consolidation_flagged` for review or `RepoStore.rollback()`.
     - **Atomic Cursor Advance:** Advance the consolidation cursor in `AgentStateDir` strictly AFTER the Git push succeeds.

---

## 4. Operational Hygiene, Subagent Layering & 4-Tier Self-Modification Safety (`ADR-20`)

### 4.1 Architectural Decision (`ADR-20`)
- **Objective:** Prevent runaway intra-shift token burn and unsafe company-wide self-modification using minimal, deterministic server controls—without adding fuzzy heuristics that false-positive on legitimate multi-shift work.
- **Decision:**
  1. **Silent Exit (`NO_OP`):** When a shift (such as a periodic check) determines zero action is needed and leaves `/agent` clean (`git status --porcelain == ""`), `git_sync.py` MUST skip creating empty commits and emit zero channel noise.
  2. **Deterministic Intra-Shift Tool-Repeat Guard (`ActionGateway`):** Repeating the exact same `(action, canonical_args)` **`>= 3` consecutive times** within a single Shift MUST fail closed with `thrashing_detected`, instructing the employee to change strategy or escalate. *(Local shell/file loops are bounded by the external CLI's native loop detector and `shift_timeout_seconds`; cross-agent chat loops are bounded by `EventRouter` `loop_depth < 6`. Ambiguous cross-shift "no-progress" counters are intentionally omitted.)*
  3. **Ephemeral Subagents vs. Company Delegation:** External harnesses MAY spawn internal ephemeral subagents for context hygiene (e.g., parallel codebase search) strictly inside the employee's existing sandbox and `Permissions Boundary`. Any task requiring Separation of Duties, different permissions, or persistent multi-shift ownership MUST be delegated via company `work_items` or `agent.hire`.
  4. **Four-Tier Self-Modification Safety Model:**

| Tier | Paths / Surface | Employee Mutability & Governance |
|---|---|---|
| **Tier 1 · Working Logs** | `/agent/memory/**` | Autonomous employee R/W (Git-versioned). |
| **Tier 2 · Personal Instructions & Skills** | `/agent/AGENTS.md`, `/agent/.agents/skills/**`, `/agent/MEMORY.md` | Autonomous employee R/W subject to `<= 200 lines / 16 KiB` cap on `AGENTS.md`/`MEMORY.md`, Consolidation anti-wipeout guard, and instant Git rollback (`RepoStore.rollback()`). |
| **Tier 3 · Company Shared Instructions & Skills** | `/company/AGENTS.md`, `/company/.agents/skills/**` | Gated promotion ONLY via feature branch (`agent/{id}/*`), `work_item` (`in_review`) verified by an independent reviewer (peer/Audit employee or Board), and `company.publish` PR. Self-approval prohibited. |
| **Tier 4 · OS Guardrails, Mission, Policy & Secrets** | Layer 1 global/system staging, `StateStore` `policy_*`, `config.json`, `SecretStore` | Completely immutable to employees (enforced outside `/agent` and inside Plane 1). |

---

## 5. Role-Free Founding Team Starter Kit (`ADR-21`)

### 5.1 Architectural Decision (`ADR-21`)
- **Objective:** Launch every new company with immediate Day-1 organizational Separation of Duties and trustworthy financial books—providing a founding **Executive (`ceo`)** and **Finance & Accounting (`finance`)** pair without hardcoding a single role enum in Core Company OS (`REQ-CORE-02`, `REQ-FIN-06`).
- **Decision:** Package Day-0 company initialization as a declarative starter kit (`templates/founding/`) seeded by `sourdough init`:
  1. **Founding Pair (Ordinary `agents` Rows + Disjoint `policy_bindings` & `Permissions Boundary`):**

| Seed Attribute | Executive (`ceo`) | Finance & Accounting (`finance`) |
|---|---|---|
| **Layer 1 Assigned Mission** | Deliver `/company/CHARTER.md`: decompose objectives into `work_items`, hire and delegate specialists within boundary, review outcomes, report to Board. | Maintain balanced double-entry Corporate Ledger (`ledger_*`), reconcile 4 authoritative sources (`usage_records`, `connector_outbox`, `audit_log`, read-only external statements), post fixed subscription invoices and settled external revenues/fees, alert anomalies and unreconciled `outcome_unknown` items. |
| **Initial `/agent/AGENTS.md`** *(Employee R/W)* | Prioritization checklist, least-privilege hiring rules, executive reporting format *(freely optimized over time)*. | Reconciliation checklist (rely strictly on authoritative data sources, never informal chat claims), reversal-only correction rules *(freely optimized over time)*. |
| **Granted Permissions (`grant` ∩ `boundary`)** | `collab.*`, `work.*`, `timer.*`, `subscription.*`, `agent.hire`/`retire`/`update_profile`, `policy.create`/`bind` *(non-escalating)*, `company.publish`, read-only `ledger.read`, `usage.read`, `outbox.read`, `audit.read`. | `ledger.*` (`create_account`, `post_transaction`, `void_pending`, `reverse`, `read`), `usage.read`, `outbox.read`, `audit.read`, `collab.*`, `work.*`, `timer.*`, `subscription.*`, plus explicitly bound read-only external data/statement connector actions. |
| **Explicit Boundary Exclusions** | **ZERO `ledger.post_*` / ledger mutation rights**; no unapproved `live` external mutations. | **ZERO `agent.hire` / `policy.*` rights**; **ZERO mutating operational external connector actions**. |
| **Seeded `event_subscriptions`** | `agent.sync_conflict`, `connector.*.outcome_unknown`, `agent.consolidation_flagged` *(+ direct `@mention`/DM)*. | `connector.*.financial.settled`, `connector.*.outcome_unknown` *(+ direct `@mention`/DM)*. |
| **Seeded `timers`** | Daily operating review (`NO_OP`-capable); weekly `memory.consolidation_due`. | Daily ledger & usage reconciliation (`NO_OP`-capable); periodic financial close report PR; weekly `memory.consolidation_due`. |

  2. **Seeded Starter Chart of Accounts (`ledger_accounts`, USD default `minor_exponent = 6`):**
     `asset:cash:operating`, `liability:accounts_payable`, `equity:capital`, `revenue:operations`, `expense:ai:api_usage`, `expense:ai:subscription`, `expense:external:fees`.
  3. **Seeded Starter Channels (`channels`):** `#general` (`public`) and `#finance` (`public`).
  4. **Explicit Authoritative Data-Source Binding (Default-Deny Preserved):** Whenever Board registers a new external connector providing financial statements or authoritative business data, Board explicitly binds that connector's Read-Only actions to the `finance` employee's policies (no implicit wildcard grant to arbitrary future connectors).

---

## 6. Normative Requirements (`REQ-AGT-01`..`10`)

- `REQ-AGT-01` (**Physical Two-Layer Context Split**): Company-enforced rules, official assigned mission, and shared baseline skills MUST stage exclusively into the external harness's global/system layer outside `/agent`; `/agent` Git MUST remain 100% employee-owned R/W with zero Control-Plane-projected files.
- `REQ-AGT-02` (**Standard Skill Discovery Path**): Employee skills MUST reside under `/agent/.agents/skills/<name>/SKILL.md` and company shared skills under `/company/.agents/skills/<name>/SKILL.md`, relying on native external harness Progressive Disclosure.
- `REQ-AGT-03` (**Immutable Provider Identity**): `agents` MUST bind `(adapter, provider)` immutably at `agent.hire`; `agent.update_profile` MUST reject cross-provider changes fail-closed (`DomainRefused`).
- `REQ-AGT-04` (**ACP Single-Adapter & `--ttl 0` Fencing**): Default Phase 1 execution MUST use `AcpAdapter` (`acpx --ttl 0 --format json --mcp-config ...`) so every Shift receives a fresh `ShiftToken` and leaves zero idle background socket daemons after completion.
- `REQ-AGT-05` (**Two-Line Session Lifecycle**): `AcpAdapter` MUST resume the warm session (`resume -> load -> fresh`) while the sandbox stays alive, and MUST start a fresh session (`sessions new`) on cold sandbox acquisition or immediately following `Memory Consolidation`.
- `REQ-AGT-06` (**Clean 3-Mode Steer**): Control Plane MUST distinguish `Follow-up` (non-interrupting `Inbox` enqueue), `Interrupt & Redirect` (`acpx cancel` -> `interrupted` without committing partial `/agent` edits -> immediate `priority = 0` Shift), and `Emergency Pause` (`0ms` token revoke + `kill`), and MUST NOT inject steer text into unrelated MCP tool responses.
- `REQ-AGT-07` (**Git-Only Durable Memory**): Staged CLI configs MUST disable container-local ephemeral auto-memory directories; durable employee memory MUST reside exclusively in `/agent/MEMORY.md` and `/agent/memory/`.
- `REQ-AGT-08` (**Consolidation Idle Skip & Pre-Push Sanity Gates**): `Memory Consolidation` MUST skip when zero non-NO-OP shifts occurred since the last cursor, MUST run on the employee's own `(adapter, provider)`, MUST reject `MEMORY.md` or `AGENTS.md` exceeding `200 lines / 16 KiB`, MUST divert `> 50%` single-pass `MEMORY.md` line drops to `consolidation-review/{agent_id}/{shift_id}`, and MUST advance the cursor strictly post-push.
- `REQ-AGT-09` (**Intra-Shift Tool-Repeat Guard & `NO_OP` Hygiene**): `ActionGateway` MUST fail closed (`thrashing_detected`) when an identical `(action, canonical_args)` repeats `>= 3` consecutive times in a single Shift; `NO_OP` shifts with a clean `/agent` tree MUST produce zero empty Git commits.
- `REQ-AGT-10` (**4-Tier Self-Modification & Day-0 SoD Starter Kit**): Shared `/company/AGENTS.md` and `/company/.agents/skills/**` mutations MUST pass independent peer/Board review via `company.publish`; Day-0 founding starter templates (`templates/founding/`) MUST provision disjoint Executive and Finance/Accounting policies with zero hardcoded role enums in Core OS.

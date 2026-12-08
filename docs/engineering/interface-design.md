# Agent Interface, Single-Repo Layout, Action Catalog & Admin API (`interface-design.md`)

Document Class: **Normative Interface & Bootstrap Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Agent Internal Architecture](agent-design.md) · [External Connectors & Data Sources](connector-design.md) · [Shift Execution Protocol](shift-protocol.md) · [Implementation Architecture](implementation-architecture.md) · [Glossary](../glossary.md)

This specification locks **Track B (`ADR-22`..`ADR-25`, updated by `ADR-41`..`ADR-44`, `REQ-API-01`..`09`)**: unifying company and employee Git state into **one single Git repository per company (`1 Instance = 1 Company = 1 Repo`)** with zero-friction **local bare Git default + swappable remote GitHub**, strict **3-SSOT separation**, unified `main` tree (`company/` + per-employee `agents/<id>/`) using **standard `git` CLI** with transparent intra-company reading and **Plane 1 native `pre-receive` path-scoped write isolation**; replacing Plane 2 inbound MCP schema bloat with an **Agent-Native CLI (`sd`) + Layer 1 `SKILL.md` + Native Python Code Mode** over three `:8000` JSON HTTP endpoints; standardizing a workflow-consolidated **25-action Core catalog + dynamic external connectors**; and defining the **`:8080` Admin API**, operator CLI parity, and **idempotent Day-0 `sourdough init` / `export`**.

---

## Design Review Status

All four Track B architectural decisions (`ADR-22`..`ADR-25`) are locked prior to implementation:

| ADR | Scope | Status |
|---|---|---|
| **`ADR-22`** | `1 Company = 1 Single Git Repository` (Local Bare Git Default + Swappable Remote GitHub via Shared Plane 1 Bare Cache & Native `pre-receive` Gate, Strict 3-SSOT Partition, Unified `/repo` + Per-Agent `agents/<id>/`, Standard `git` CLI & `work/<id>/<slug>` Review/PR Promotion) | **LOCKED (Normative)** |
| **`ADR-23`** | Agent-Native CLI (`sd`) + Layer 1 `SKILL.md` Progressive Disclosure + Stdlib Python Client (Native Code Mode) Over `:8000` JSON HTTP (`GET /v1/actions`, `GET /v1/actions/{name}`, `POST /v1/actions/call`) | **LOCKED (Normative)** |
| **`ADR-24`** | Workflow-Consolidated 25-Action Core Catalog + Dynamic `connector.<name>.*`, Concise/Cursor Pagination, Semantic IDs, `--dry-run`, and Self-Correcting Error Contract (updated by `ADR-41`..`ADR-44`) | **LOCKED (Normative)** |
| **`ADR-25`** | `:8080` Admin API (Board Action Reuse, RFC 9457, Cursor Pagination, Live SSE Stream), Strict Operator CLI Parity & Idempotent Day-0 `sourdough init` / Portable `export` | **LOCKED (Normative)** |

---

## 1. `1 Company = 1 Single Git Repository` & Strict 3-SSOT Model (`ADR-22`)

### 1.1 Architectural Decision (`ADR-22`)
- **Objective:** Eliminate multi-repository sprawl, mandatory remote GitHub Day-0 setup friction, and bespoke temporary sync-branch machinery—enforcing strict **3-SSOT non-overlapping ownership**, letting employees use **standard `git` CLI** directly inside one unified `main` tree, while guaranteeing server-enforced Plane 1 write isolation across both local bare Git and remote GitHub backends.
- **Forces & Rejected Alternatives:**
  - *Creating one separate remote Git repository per employee (`repo_per_agent`)* requires broad remote repo-creation credentials, fragments organizational history across dozens of repositories, and duplicates `config.json` and Git Proxy surfaces.
  - *Requiring remote GitHub on Day 0* blocks instant local/offline onboarding when `LocalGitRepoStore` behind Plane 1's Git Proxy provides identical sandbox isolation with zero external token setup.
  - *Inventing custom `sync/<id>/<shift>` temporary branches and server merge daemons* adds unnecessary machinery when standard `git commit` + `git pull --rebase` + `git push` paired with native Git `pre-receive` path validation is simpler and directly familiar to every frontier coding harness.
  - *Reverse-proxying raw `git-receive-pack` bytes directly to remote GitHub without local unpacking* cannot inspect changed file paths hidden inside compressed binary Git `PACK` streams.
  - *Keeping a live `team.yaml` synced inside the running repo alongside live DB `agents`/`policies`* creates dual-SSOT drift or bidirectional sync loops.
- **Decision:** Standardize on **one Git repository per company instance (`1 Instance = 1 Company = 1 Repo`)**, defaulting to **`LocalGitRepoStore`** (`<SOURDOUGH_DATA_DIR>/repo.git` bare repo inside Plane 1, zero host bind mounts in Plane 2) and swappable in one `config.json` line to **`GitHubRepoStore`** (or `GenericGitRepoStore` / Cloud Artifact Git), with strict **3-SSOT separation**, unified `main` tree (`company/` + `agents/<id>/`), standard `git` CLI, and **Plane 1 native `pre-receive` write enforcement**:

1. **Strict 3-SSOT Separation (Zero Overlap, Zero Bidirectional Sync):**
   - **Git Repo (`/repo`, sole SSOT for human/agent files):** Shared company files (`CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`, `company/**`) and per-employee workspaces (`agents/<agent_id>/**`). Never stores secrets, DB runtime tables, or duplicate live `team.yaml` copies.
   - **Control Plane DB (`StateStore`, sole SSOT for live org & operations):** `agents` (including `agent_dir`, official Layer 1 `mission`, and immutable `adapter`/`provider`), `policies`, `policy_statements`, `policy_bindings`, `timers`, `event_subscriptions`, `inbox`, `shifts`, `work_items`, `work_entries`, `work_relations`, `connectors`, `connector_outbox`, `audit_log`, `board_state`, `ledger_*`, `usage_records` (19 normalized Core tables).
   - **`config.json` + `SecretStore` (sole SSOT for instance bindings & credentials):** `ExecutionProfile` presets, `repo` backend binding, proxy ports, `Operational Pause`, and secrets.
   - **External Portable Team Bundles (`templates/` & `sourdough export`):** Declarative team manifests (`team.yaml` + starter files) live strictly in external templates/export bundles outside the live repo—seeding both SSOTs cleanly once on `sourdough init` and combining both SSOTs on demand on `sourdough export`.

2. **Unified Single-Repo Directory Structure (`/repo` on `main`, `cwd = /repo/agents/<agent_id>`):**

```text
<company-repo>/  (1 Repo per Company · LocalGitRepoStore default | GitHubRepoStore swappable)
├── CHARTER.md                        # Founding mandate & verifiable institutional objective (work/* -> PR/Review)
├── AGENTS.md                         # Shared company conventions (work/* -> PR/Review + independent reviewer)
├── .agents/
│   └── skills/<name>/SKILL.md        # Shared company skills (work/* -> PR/Review + independent reviewer)
│
├── company/                          # Shared company workspace (work/<id>/<slug> -> company.publish -> main)
│   ├── projects/                     # Shared code, products, research projects
│   ├── reports/                      # Financial close, audit, executive reports
│   └── docs/                         # Runbooks and shared documentation
│
└── agents/                           # Per-employee directories (own dir R/W via standard git; sibling writes ALWAYS 403)
    ├── ceo/
    │   ├── AGENTS.md                 # Employee-owned operating manual (<= 200 lines / 16 KiB)
    │   ├── MEMORY.md                 # Curated semantic memory index (<= 200 lines / 16 KiB)
    │   ├── memory/                   # Daily logs (YYYY-MM-DD.md) & topic notes (<topic>.md)
    │   └── .agents/skills/           # Employee-owned procedural skills (native Progressive Disclosure)
    └── finance/
        ├── AGENTS.md
        ├── MEMORY.md
        ├── memory/
        └── .agents/skills/
```

3. **Native Up-Tree Harness Discovery & Plain Standard `git clone`:**
   - Checking out `/repo` via a **plain standard `git clone`** (zero mandatory `sparse-checkout` complexity) and running the external ACP harness with **`cwd = /repo/agents/<agent_id>`** causes Codex, Claude, and Gemini to natively discover and layer `/repo/AGENTS.md` (company conventions) + `/repo/agents/<agent_id>/AGENTS.md` (employee manual) AND `/repo/.agents/skills/` + `/repo/agents/<agent_id>/.agents/skills/` automatically—while Layer 1 Control-Plane-enforced rules and assigned mission (read from `agents.mission`) remain read-only outside `/repo` in the harness's global/system layer (`ADR-17`).
   - Git remains 100% vendor-neutral (`AGENTS.md` + `.agents/skills/`); when running `anthropic_claude`, `AcpAdapter` creates ephemeral untracked skill symlinks excluded via `.git/info/exclude` so all three harnesses resolve skills identically without committing vendor dotfiles.
4. **Standard `git` CLI + Plane 1 Native `pre-receive` Path Gate (Identical Across Local Git & GitHub):**
   - Plane 2 NEVER connects directly to remote Git hosts and NEVER mounts `<SOURDOUGH_DATA_DIR>/repo.git` via host volumes; 100% of Git traffic routes through `:8000 /v1/git/repo.git/*` authenticated by `Bearer ShiftToken`.
   - **Shared Plane 1 Bare Repo / Mirror Validation (`repo_write_lock`):** On both `LocalGitRepoStore` (`<SOURDOUGH_DATA_DIR>/repo.git`) and remote `GitHubRepoStore` (local Plane 1 bare mirror synced with GitHub), read operations (`info/refs`, `git-upload-pack`) execute concurrently while `git-receive-pack` pushes serialize cleanly under one Plane 1 `repo_write_lock` and validate inside Git's native quarantine using a single **`pre-receive` policy gate** (zero custom binary packfile parsers in Python!) before accepting locally or pushing upstream to GitHub:
     1. **Own Personal Directory on `main` (`agents/<agent_id>/**` ONLY):** Standard `git push origin main` succeeds ONLY when **100% of changed files are strictly under `agents/<agent_id>/**`**, non-fast-forward `--force` is absent, `AGENTS.md`/`MEMORY.md` satisfy `<= 200 lines / 16 KiB`, and Consolidation shifts satisfy the `<= 50%` anti-wipeout check.
     2. **Shared Company Changes (`company/**`, `CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`) & Branch-Scope Invariant (`ADR-39`):** Any push to `main` touching ANY path outside `agents/<agent_id>/**` fails closed (`403`) with an actionable stderr hint instructing the employee to push a feature branch **`work/<agent_id>/<slug>`** and invoke `sd call company.publish`. On `work/<agent_id>/*` feature branches, `pre-receive` ALSO rejects (`403`) nested shared paths (`agents/<agent_id>/company/**`, `agents/<agent_id>/CHARTER.md`) with a self-correcting hint pointing to `/repo/company/...` or `/repo/CHARTER.md`.
     3. **Sibling Agent Directories (`agents/<other>/**`):** Writes on ANY branch (`main` or `work/*`) ALWAYS fail closed (`403`).
     4. **Atomic Deliverable Promotion & Server-Side SoD (`company.publish`, `ADR-39`):**
        - Both `company.publish` and Board `Approve & Merge` execute through one `PublishCoordinator` (`company/collab/publish.py`).
        - On `GitHubRepoStore`: `company.publish(mode="propose")` opens a GitHub PR (`work/<agent_id>/<slug>` -> `main`) for GitHub Actions CI + independent review (`paths-ignore: ['agents/**']` recommended on product CI workflows) and records `branch` in `work_items.links_json` when `work_id` is provided.
        - On `LocalGitRepoStore`: `company.publish(mode="propose", branch=..., work_id=...)` links `branch` onto the `WorkItem` (`links_json`). On `company.publish(mode="merge", branch=..., [work_id, complete_work, expected_work_version])`, Control Plane resolves **all** non-cancelled `WorkItem`s associated with `branch` server-side via `find_work_items_by_branch()` independently of caller-supplied `work_id`, rejects mismatched `work_id` (`409`), enforces independent `reviewer_id` Separation of Duties fail-closed (`403`) across every associated `WorkItem` (prohibiting self-merge by authors and merges by uninvolved non-reviewers even if `work_id` is omitted, as well as self-merge on Tier 3 files `CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`), merges under `repo_write_lock`, and strictly post-merge appends `commit:<sha>` and transitions `work_id` to `done` (unblocking dependents) when `complete_work=true`. Merge conflicts (`409`) leave `WorkItem` unchanged in `in_review` and dependents `blocked`.
     5. **Shift-End Safety Net (`git_sync.py`):** Employees MAY run standard `git commit` / `git pull --rebase` / `git push` directly during their Shift. At clean Shift completion (never on `Interrupt & Redirect` Steer), if `HEAD` is on `main` and `agents/<agent_id>/` still has uncommitted edits, `git_sync.py` runs standard `git` commands to commit, `git pull --rebase`, and push `agents/<agent_id>/` so unsaved memory is never lost on sandbox recycle (diverting to `conflict/<agent_id>/<shift_id>` on non-fast-forward conflict without `--force`, or `consolidation-review/<agent_id>/<shift_id>` on `> 50%` consolidation drop; leaving active `work/<agent_id>/*` feature branches untouched).
   - **Transparent Intra-Company Read Model:** Because zero secrets, tokens, or operational DBs ever enter Git (isolated strictly in Plane 1 `SecretStore` and `StateStore`), sibling `agents/<other>/` files remain transparently readable inside the company repository while all cross-employee writes are strictly blocked (`403`).

- **Consequences & Trade-Offs:**
  - *Gained:* Zero-friction 1-second offline Day-0 boot via `LocalGitRepoStore`; 1-line switch to `GitHubRepoStore` sharing 100% identical `pre-receive` validation; zero custom `sync/` branch machinery—100% standard `git` CLI; entire company + every employee browsable in one `main` tree; native up-tree `AGENTS.md` and `.agents/skills/` hierarchy; strict Plane 1 path-scoped write isolation; single `repo` block in `config.json` and single `/v1/git/repo.git/*` proxy route.
  - *Accepted Trade-Off:* Intra-company `agents/<other>/` files remain transparently readable in Git history (zero secret risk because zero credentials or DB records enter Git), and GitHub repositories enabling `main` branch protection MUST permit Plane 1's GitHub App to forward pre-validated `agents/<id>/**`-only commits (while shared files always require `work/<id>/*` PRs).

---

## 2. Agent-Native CLI (`sd`) + Layer 1 `SKILL.md` + Native Python Code Mode (`ADR-23`)

### 2.1 Architectural Decision (`ADR-23`)
- **Objective:** Eliminate permanent MCP tool-schema context bloat and cross-adapter `--mcp-config` fragility inside Plane 2 while unifying internal Company OS actions and external connectors under one interface that supports programmatic data filtering (Native Code Mode).
- **Forces & Rejected Alternatives:**
  - *Direct MCP tool registration* injects 15,000–80,000+ tokens of JSON schemas into every turn, inflating costs 4×–32× and degrading tool-selection accuracy.
  - *Even Compact 3-Tool MCP (`POST /mcp`)* still loads MCP schemas on every shift, still dumps large intermediate JSON payloads (e.g., hundreds of ledger/outbox/connector rows) raw into the LLM context window, and depends on consistent HTTP MCP `Bearer` header forwarding across multiple ACP adapter packages.
  - *Wrapping a nested V8/Python Code-Mode execution container inside an MCP server* is redundant when Sourdough employees already execute inside an isolated Python + Bash OCI sandbox (`OpenShell` / `Docker`).
- **Decision:** Replace inbound Plane 2 `POST /mcp` with **three minimal JSON HTTP endpoints on `:8000` (`sandbox_proxy`)** consumed inside Plane 2 by a thin pre-installed **Agent-Native CLI (`sd`)**, a ~50-line **stdlib Python client (`sourdough_client`)**, and **Layer 1 `SKILL.md` Progressive Disclosure**:

```mermaid
flowchart LR
  subgraph P2["Plane 2: Isolated Sandbox (/repo, cwd=/repo/agents/<id>)"]
    HARNESS["ACP Harness (acpx --ttl 2 -> codex | claude | gemini)\n• 0 Fixed MCP Schemas in Context\n• Native Layer 1 SKILL.md Progressive Disclosure (~320 tokens index)"]
    CLI["sd CLI (Agent-First Binary · Stdlib-Only)\n• sd actions [--q] [--namespace]\n• sd describe <action>\n• sd call <action> --json|--file|--stdin [--dry-run] [--fields]\n• sd verify [--branch] [--base] [--work-id] [--post-thread] (.sourdough/checks.json)"]
    PY["sourdough_client (Stdlib Python — Native Code Mode)\n• Loops, joins, exact integer reconciliation in sandbox Python\n• Prints only concise summary -> 0 raw 50KB context pollution"]
    HARNESS --> CLI
    HARNESS --> PY
  end

  subgraph P1["Plane 1: :8000 sandbox_proxy (Bearer ShiftToken)"]
    HTTP["3 JSON HTTP Endpoints (Zero Sticky Sessions)\n• GET  /v1/actions\n• GET  /v1/actions/{action}\n• POST /v1/actions/call"]
    GW["ActionGateway\nShiftToken -> Pause -> Policy Engine -> Tool-Repeat Guard"]
    INT["Internal Handlers\n(26 Core Workflow Actions)"]
    EXT["ConnectorService -> external/\n(McpConnectorAdapter · HttpWebhookAdapter · Custom)"]
    HTTP --> GW
    GW --> INT
    GW --> EXT
  end

  CLI & PY -->|"HTTP/HTTPS + Bearer ShiftToken (Single L7 Egress Rule)"| HTTP
```

  1. **Zero Plane 2 MCP Server Dependency:** Plane 2 attaches zero MCP servers (`acpx` needs zero `--mcp-config`). Plane 1 STILL acts as an outbound MCP **client** (`external/drivers/mcp/` loaded via `entry_points(group="sourdough.connectors")`) to connect to external third-party Remote MCP servers. If a shell-less API-only `AgentAdapter` is ever added later, a thin `POST /mcp` adapter can sit on top of the exact same 3-method `ActionDispatcher` Protocol with zero Core changes.
  2. **Stream, Argument & Plane 2 Verification Discipline (`sd` CLI, `ADR-39`):**
     - `stdout` emits strictly pure JSON (never ANSI colors, tables, or logs); `stderr` emits structured JSON errors + non-zero exit codes.
     - Complex JSON arguments are accepted via `--json '<str>'`, `--file <path>`, or `--stdin` (eliminating shell-escaping failures).
     - `sd` NEVER hardcodes external connector commands; it introspects authorized actions and schemas dynamically at runtime from `:8000` (`GET /v1/actions`, `GET /v1/actions/{action}`).
     - `sd verify [--branch <ref>] [--base <ref>] [--work-id <id>] [--post-thread]` (`sdk/verify.py`, stdlib-only) reads `/repo/.sourdough/checks.json` (`schema_version: 1`) and executes matching `paths_glob` checks strictly inside Plane 2 (`shell=False`, explicit `argv` list only, repo-root `cwd_rel` traversal guard, per-check timeout, `16 KiB` bounded output per check), emitting a deterministic JSON verification receipt on `stdout` and optionally posting a compact summary to the linked `WorkItem` thread (`ADR-03`: Plane 1 NEVER executes repo check scripts).
  3. **Native Python Code Mode (`sourdough_client`):** Pre-installed stdlib-only helper (`sourdough_client.call(action, args, *, idempotency_key=None, dry_run=False)`) reading `SOURDOUGH_GATEWAY_URL` and `SOURDOUGH_SHIFT_TOKEN`, letting employees run multi-call loops, pagination, and exact micro-dollar reconciliation in Python inside the sandbox without flooding LLM context.
  4. **Four Layer 1 Progressive-Disclosure `SKILL.md` Playbooks (~320 total index tokens):**
     - `sourdough-core`: `sd` CLI, `sourdough_client` Native Code Mode, standard `git` branch rules, `NO_OP`, `work.*` (incl. `elicitation`, `comment`, `record_outcome`), `timer.*`
     - `sourdough-org`: least-privilege `agent.hire`, `Permissions Boundary`, `policy.*`, `company.publish`
     - `sourdough-finance`: 4-source reconciliation, double-entry `ledger.post`, reversal-only corrections
     - `sourdough-connectors`: dynamic `connector.<name>.*` discovery, `idempotency_key`, `outcome_unknown` handling

---

## 3. Workflow-Consolidated 26-Action Catalog & Self-Correcting Error Contract (`ADR-24`, `ADR-41`..`ADR-44`)

### 3.1 Unified Action Catalog (26 Core Workflow Actions + Dynamic External Connectors)
Actions are consolidated around real agent workflows (never 1:1 DB CRUD sprawl). Every list action enforces **cursor pagination** (`default limit = 20`, `max limit = 100`, opaque `next_cursor`, `has_more`), defaults to **`concise` payloads**, and pairs opaque IDs with **semantic names** (`name`, `account.code`):

| Domain | Actions (Count) | Workflow Scope & Key Invariants |
|---|---|---|
| **`work`** | `work.list`, `work.get`, `work.create`, `work.update`, `work.comment`, `work.record_outcome` **(6)** | `work.get` returns item + `work_relations` (`blocks`, `follows_up`, `relates_to`, `duplicates`) + typed `work_entries` timeline + per-work `execution_stats` (`shifts.work_id -> usage_records`) + `children_summary` in one call; `work.create` supports `kind` (`initiative` \| `work`, depth `<= 3`), `expected_outcome`, `outcome_review_at_ns`, `idempotency_key`, initial `blocked_by`/`relations`, and `work.assigned` wakes; `work.update` consolidates CAS `claim`, 8-state transitions (`triage`, `open`, `in_progress`, `needs_input`, `in_review`, `blocked`, `done`, `cancelled`), `health`, reassignment, links, `review_feedback` (persisting `work_entries(kind="review_feedback")` with `max_review_rounds` & identical-feedback auto-escalation), fail-closed unmerged `work/*` branch guard and unresolved-elicitation guard, acyclic relation edits, and post-completion `outcome-review-<work_id>` timer scheduling; `work.comment` appends typed `work_entries` (`comment`, `elicitation`, `status_update`, `verification`, `escalation`), enforces Plane 1 DFS mutual-wait deadlock prevention (`409`) and `needs_input` auto-resume on reply; `work.record_outcome` records post-completion business outcomes (`exceeded`, `met`, `missed`, `mixed`), spawns optional `follows_up` works, cancels pending review timers, and feeds `Memory Consolidation`. *(Retired `collab.*` calls return `not_found` with a self-correcting hint pointing to `work.comment`.)* |
| **`timer` / `subscription`** | `timer.list`, `timer.set` *(`once` \| `recurring` \| `cancel`)*, `subscription.list`, `subscription.set` *(`upsert` \| `delete`)* **(4)** | Rejects bare `*`/`>` catch-all patterns fail-closed; timers publish `timer.due` via `EventTransport` only. |
| **`agent` / `policy`** | `agent.list`, `agent.hire`, `agent.update` *(same-provider profile \| mission \| `retire`)*, `policy.list`, `policy.upsert`, `policy.binding` *(`bind` \| `revoke`)* **(6)** | Enforces immutable `(adapter, provider)` stored directly on `agents` (`REQ-AGT-03`), stores Layer 1 `mission` in DB, enforces non-escalating `Permissions Boundary` subset checks (`REQ-AUTH-04`), scaffolds `agents/<id>/` in `/repo` on hire, enforces CAS `version` on policy updates, atomic `audit_log` writes, and `--dry-run`. |
| **`ledger`** | `ledger.accounts` *(`list` with derived balances \| `create`)*, `ledger.post` *(`posted` \| `pending` \| `finalize` \| `void` \| `reverse`)*, `ledger.transactions`, `ledger.report` *(`trial_balance` \| `income_statement`)* **(4)** | Enforces per-currency `SUM(debit) == SUM(credit)`, positive `BigInteger` `amount_minor`, mandatory `idempotency_key`, immutable entries, refusal to auto-void `outcome_unknown` pending holds, and `--dry-run`. |
| **`usage` / `outbox` / `audit`** | `usage.report` *(`raw` \| `summary`)*, `outbox.list`, `audit.list` **(3)** | 100% Read-Only authoritative sources for Finance reconciliation, Audit verification, and Executive oversight. |
| **`company`** | `company.status`, `company.publish` *(`propose` \| `merge`)*, `company.scorecard` **(3)** | `company.status` returns compact health/work/pause/profile snapshot; `company.publish` promotes `work/<id>/<slug>` into `main` via `PublishCoordinator` (enforcing independent-reviewer SoD, Plane 1 `BranchVerifier` gate when `default_branch:.sourdough/checks.json` sets `require_verification_for_merge=true`, `--dry-run`, and Tier-3 self-merge prohibition); `company.scorecard(agent_id?, window_days=7)` computes quantitative execution, token/cache, review, outcome, and governance metrics strictly from existing Core SQL tables with `is_self` ABAC enforcement (`REQ-CW3-01`). |
| **`connector`** | `connector.list` + dynamic **`connector.<name>.<action>`** | Runtime-discovered via `ConnectorService` -> `external/` adapters filtered by Policy Engine (`context={"env": environment}`), using the identical `sd call` / `POST /v1/actions/call` wire contract, `--dry-run`, and `connector_outbox`. |

### 3.2 Self-Correcting JSON Wire Envelope & Canonical Error Codes

- **Success (`HTTP 200`, `sd` `stdout`, exit `0`):**
  ```json
  {
    "ok": true,
    "action": "work.update",
    "data": { "work_id": "W-12", "status": "in_progress", "version": 2 },
    "meta": { "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736", "truncated": false }
  }
  ```
- **Error (`HTTP 4xx/5xx`, `sd` `stderr`, exit `!= 0`):**
  ```json
  {
    "ok": false,
    "error": {
      "code": "version_conflict",
      "message": "Work item W-12 was updated concurrently (expected version 1, current version 2).",
      "hint": "Run 'sd call work.get --json {\"work_id\":\"W-12\"}' to inspect the latest version before retrying.",
      "retryable": true
    },
    "meta": { "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736" }
  }
  ```
- **Fuzzy Command Steering:** Unknown action names return `not_found` with closest authorized action suggestions in `hint` (e.g., `"Unknown action 'work.cliam'. Did you mean 'work.update'? Run 'sd describe work.update'."`).
- **11 Canonical Error Codes:** `unauthorized` (`401`), `shift_fenced` (`409`), `paused` (`503`), `policy_denied` (`403`), `thrashing_detected` (`429`), `validation_error` (`422`), `not_found` (`404`), `version_conflict` (`409`, `retryable: true`), `precondition_failed` (`409`), `outcome_unknown` (`504`, `retryable: false` — MUST NOT blind-retry), `rate_limited` (`429`, `retryable: true`).

---

## 4. `:8080` Admin API, Operator CLI Parity & Idempotent Day-0 `sourdough init` / `export` (`ADR-25`)

### 4.1 `:8080` `admin_ingress` API & Strict Operator CLI Parity
- **Zero Handler Duplication:** Board/operator domain commands (creating/updating/commenting on work, recording outcomes, hiring/retiring agents, managing policies, posting ledger entries) execute through the **identical 25-action `ActionGateway`** via `POST /v1/admin/actions/call` authenticated as `board:<id>`.
- **Thin Operator CLI (`sourdough`):** All operator CLI commands communicate exclusively over `:8080` Admin API (or instance-local UDS `<SOURDOUGH_DATA_DIR>/run/control.sock`) with `--json` output and OpenAPI 3.1 parity—NEVER mutating `company.sqlite` directly outside the Single-Writer Control Plane.
- **Standards:** All `:8080` errors follow **RFC 9457 (`application/problem+json`)** carrying `trace_id`; all `:8080` list endpoints enforce **opaque cursor pagination**.

| Area | `:8080` Routes | Semantics |
|---|---|---|
| **Health, Status & Live Stream** | `GET /healthz` · `GET /v1/admin/status` · `GET /v1/admin/events/stream` | Readiness probe, instance snapshot, and live **SSE** stream (`Last-Event-ID` replay + 15s heartbeat) powering `sourdough watch` and Phase 3 UI. |
| **Config, Bootstrap & Export** | `GET /v1/admin/config` · `PATCH /v1/admin/config` · `POST /v1/admin/bootstrap` · `POST /v1/admin/export` | `base_hash` CAS + RFC 7396 config management (`REQ-CFG-01..05`), `Idempotency-Key`-guarded Day-0 bootstrap, and secret-free portable team bundle export. |
| **Pause & Steer** | `POST /v1/admin/pause` · `DELETE /v1/admin/pause/{scope}` · `POST /v1/admin/agents/{id}/steer` | External `Operational Pause` (`company:all` \| `connector:<name>` \| `agent:<id>`) and 3-Mode Steer (`follow_up` \| `interrupt_redirect`). |
| **Board Actions** | `POST /v1/admin/actions/call` | Reuses the exact 25-action `ActionGateway` under `board:<id>` identity. |
| **Connectors & Webhooks** | `GET/POST/PATCH/DELETE /v1/admin/connectors` · `POST .../test` · `GET /v1/connectors/{name}/views/{view_id}` · `POST /v1/webhooks/{name}` | Dynamic `config_schema()` connector setup (with optional explicit `--grant-finance-readonly` policy binding), liveness test, Read-Through views, and verified inbound webhooks. |
| **Repo Audit & Rollback** | `GET /v1/admin/repos/{files,log,diff}` · `POST /v1/admin/repos/agents/{id}/rollback` | Unified `/repo` inspection, diff audit, and instant Git rollback of `agents/<id>/` (including `consolidation-review/<id>/*` inspection). |
| **Read Projections** | `GET /v1/admin/ledger/report` · `GET /v1/admin/usage/summary` · `GET /v1/admin/audit` · `GET /v1/admin/outbox` | Independent read-only DB connections with opaque cursor pagination. |

### 4.2 Idempotent Day-0 Bootstrap (`sourdough init`) & Portable Bundle (`sourdough export`)
Running `sourdough init --charter ./CHARTER.md --template templates/founding/ [--start]` executes four strictly idempotent steps safe to retry after partial failures (working offline in ~1 second under default `LocalGitRepoStore`, or against remote GitHub when `repo.backend = "github"`):
1. **Fail-Closed Pre-Flight Check:** Validates `config.json`, required `SecretStore` keys (LLM credentials; `github_token` only when `repo.backend == "github"`), `SandboxRuntime.is_available()`, and `RepoStore.is_available()` prior to any write.
2. **Idempotent DB Bootstrap (`POST /v1/admin/bootstrap` + `Idempotency-Key`):** Verifies Alembic migrations; reads the external template's `team.yaml` and idempotently seeds **7 starter `ledger_accounts`** (USD `minor_exponent = 6`) and the **Founding Pair (`ceo` + `finance`)** (including `agent_dir`, Layer 1 `mission`, immutable `adapter`/`provider`) with disjoint Day-1 Separation of Duties `policies`/`policy_bindings`, initial `event_subscriptions`, and `timers` (`ADR-21`, zero free-form chat channels), recording all bootstrap mutations atomically in `audit_log`.
3. **Idempotent Single-Repo Initialization (`RepoStore.ensure_repo`):** Initializes the single repository (`<SOURDOUGH_DATA_DIR>/repo.git` or configured remote): committing `CHARTER.md`, starter root `AGENTS.md`, `.agents/skills/`, `company/`, `agents/ceo/`, and `agents/finance/` onto `main` if empty (preserving existing content on retries and never copying `team.yaml` into the live repo).
4. **Optional Kickoff (`--start`):** Idempotently creates the founding `Initiative` (`idempotency_key = "bootstrap:kickoff:v1"`, `assignee_id = "ceo"`, `reviewer_id = "board:owner"`, returning `kickoff_work_id`), waking the executive lead naturally through `work.assigned` -> `EventTransport` -> `EventRouter` -> `Inbox`.

On demand, `sourdough export --out ./my-team-bundle` combines the two SSOTs (Git files from `/repo` plus live DB org/policy/schedule/account definitions scrubbed of secrets, runtime IDs, work threads, and ledger entries) into a clean external bundle directly consumable by `sourdough init --template ./my-team-bundle`.

---

## 5. Normative Requirements (`REQ-API-01`..`09`)

- `REQ-API-01` (**Single Repo, Local Default, 3-SSOT & Plain Standard `git clone`**): Each company instance MUST bind one single Git repository (`LocalGitRepoStore` `<SOURDOUGH_DATA_DIR>/repo.git` default; `GitHubRepoStore` / `GenericGitRepoStore` swappable) holding shared root/`company/` assets and per-employee `agents/<agent_id>/` directories on `main`. Live repos MUST NOT duplicate live DB org/policy state (`team.yaml` resides strictly in external templates/export bundles). Plane 2 MUST check out `/repo` via plain standard `git clone` and launch harnesses with `cwd = /repo/agents/<agent_id>`.
- `REQ-API-02` (**Standard `git` CLI & Plane 1 Native `pre-receive` Write Isolation, `ADR-39`**): Plane 2 MUST access Git exclusively through `:8000 /v1/git/repo.git/*` with zero host repo mounts and zero upstream credentials. Plane 1 MUST enforce a native Git `pre-receive` gate (over the local bare repo or local bare mirror prior to upstream push) that: allows `git push origin main` ONLY when 100% of changed files are under `agents/<agent_id>/**` and pass `AGENTS.md`/`MEMORY.md` size and anti-wipeout checks; rejects (`403`) any `--force` push, any `main` push touching shared paths, any push touching `agents/<other>/**`, and any `work/<agent_id>/*` push nesting `agents/<agent_id>/company/**` or `agents/<agent_id>/CHARTER.md` with self-correcting hints. Shared changes MUST push via `work/<agent_id>/<slug>` and promote to `main` exclusively via `company.publish` (GitHub PR/CI or Local Git `propose` -> atomic server-side SoD-verified independent reviewer `merge` + optional `complete_work=true`).
- `REQ-API-03` (**Zero Plane 2 MCP Bloat, Unified `:8000` JSON HTTP & Plane 2 `sd verify`**): `:8000` `sandbox_proxy` MUST expose `GET /v1/actions`, `GET /v1/actions/{action}`, and `POST /v1/actions/call` behind `Bearer ShiftToken`, consumed by pre-installed stdlib-only `sd` CLI (`actions`, `describe`, `call`, `verify`) and stdlib `sourdough_client` (Native Code Mode) paired with Layer 1 `SKILL.md` Progressive Disclosure; Plane 2 sandboxes MUST NOT mount inbound MCP servers by default, and `.sourdough/checks.json` MUST execute strictly inside Plane 2 (`shell=False`, `16 KiB` bounded output).
- `REQ-API-04` (**Workflow-Consolidated Catalog & Runtime Introspection**): Core OS MUST expose the 26 workflow-consolidated actions alongside dynamically discovered `connector.<name>.*` actions filtered by Policy Engine partial evaluation; `sd` MUST NOT hardcode external connector subcommands.
- `REQ-API-05` (**Agent-First Stream Discipline, Pagination & Semantic IDs**): `sd` MUST emit pure JSON on `stdout` and structured errors on `stderr`; list actions MUST enforce cursor pagination (`default 20`, `max 100`), default `concise` mode, and semantic identifiers alongside opaque IDs; mutating actions MUST support `--json`/`--file`/`--stdin` and `--dry-run`.
- `REQ-API-06` (**Self-Correcting Errors & Fuzzy Steering**): Every `:8000` error MUST return one of the 11 canonical codes with actionable `hint`, `retryable`, and `trace_id`, including fuzzy-matched action suggestions on unknown action names.
- `REQ-API-07` (**`:8080` Admin API Standards & Action Reuse**): `:8080` `admin_ingress` MUST return RFC 9457 `application/problem+json` errors, enforce cursor pagination, provide SSE `GET /v1/admin/events/stream` (`Last-Event-ID` + 15s heartbeat), and route Board domain commands through `POST /v1/admin/actions/call`.
- `REQ-API-08` (**Strict Operator CLI Parity**): Operator CLI commands MUST execute exclusively via `:8080` Admin API (or instance-local `control.sock`) and MUST NOT open direct writable SQLite connections.
- `REQ-API-09` (**Idempotent Day-0 Bootstrap & Portable Export**): `sourdough init` (`POST /v1/admin/bootstrap`) MUST pass fail-closed pre-flight validation before mutation, MUST be strictly idempotent across repeated invocations with zero duplicate accounts/agents/kickoff initiatives/commits, and `sourdough export` MUST scrub all secrets, runtime IDs, work threads, and ledger entries.

# Glossary & Naming Canon

Sourdough separates its vocabulary into **two clean layers**:

1. **AI-Native Company OS** — organizational primitives founders and autonomous companies operate in (`Company`, `Charter`, `Agent`, `Task`, `Trigger`, `Merge Gate`, `Proposal`, `Finding`, `Policy` & `Budget`).
2. **Containment & Infrastructure** — standard engineering primitives (`Workspace`, `Session`, `Worker`, `Sandbox`, `Memory`, `Skill`, `Gateway`, `Connector`, `Secret`, `Audit`).

Every term below is the single canonical name across docs, code, schemas, APIs, CLI, and MCP tools.

---

## 1. AI-Native Company OS Vocabulary

| Term | Meaning | Authoritative Owner |
|---|---|---|
| **`Company`** | One physically isolated autonomous organization running as a self-contained **Sovereign Node** (`state.db`, `workspace.git/`, `vault.enc`, `logs/`, `node.lock`). | [`platform/storage.md`](../platform/storage.md) |
| **`Charter`** | The Company's living operating charter (`COMPANY.md`): purpose, thesis, strategy, risk posture, and non-goals—owned exclusively by the founder (agents propose edits only through a `Proposal`). | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Agent`** | A persistent living AI member of a `Company` with an immutable identifier, `slug`, ownership summary, harness/model binding, `writable_path_globs`, and daily budget ceiling. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Task`** | A single-owner hierarchical deliverable (`standard \| review \| blind_research`, priority `1 \| 2 \| 3`) cleared through the deterministic `Merge Gate` or clean-room finding receipt. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Trigger`** | A `$0`-idle wake rule (`cron \| timer`) owned by an `Agent` that spawns a `Task` on fire (with optional `$0` pre-check command to skip idle runs). | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Merge Gate`** | Deterministic `$0`-LLM server gate clearing submissions onto `main`: verifies freshness, protected paths, and pinned `main` `.sourdough/checks.json` inside an isolated air-gapped check environment, returning exact checked SHA and failures on rejection or recording `rollback_sha` (`[Undo]`) on merge. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Proposal`** | A server-persisted decision item surfaced strictly at the **4 Irreducible Human Stops** (`financial_threshold`, `authority_expansion`, `irreversible_external`, `unresolvable_deadlock`) for founder resolution (`approve \| steer \| reject \| reconcile`). | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |
| **`Finding`** | A persisted, evidence-backed insight, clean-room review attestation, or deduplicated deterministic OS anomaly surfaced upward to the founder's `Briefing`. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Policy` & `Budget`** | Deterministic server-side rules and hard ceilings—exact integer spend limits (`*_micros`), financial thresholds, protected paths, concurrency bounds, and `0ms` `Company Pause`. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |

*(Supporting Company OS term: **`Presence`** = three honest live states `waiting_on_you > working > quiet`; **`Briefing`** = `$0`-LLM compressed summary of pending proposals, recent merges, open findings, and spend.)*

---

## 2. Containment & Infrastructure Vocabulary

| Term | Standard Engineering Role | Authoritative Owner |
|---|---|---|
| **`Workspace`** | The Company's single authoritative bare Git repository (`workspace.git/`); workers execute inside standalone local clones with zero `.git` pointers back to `workspace.git`. | [`platform/storage.md`](../platform/storage.md) |
| **`Session`** | One bounded execution attempt of a `Task` by a `WorkerPort` harness, owning one ephemeral `/mcp` Bearer token, streaming JSONL log file on disk, and exact token/cost accounting. | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Worker`** | A concrete `WorkerPort` implementation (`SubprocessHarnessWorker` for `codex`, `claude`, `gemini`, or `$0` `ScriptedWorker`) invoking a native agent harness inside containment. | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Sandbox`** | Disposable isolated compute provided by `SandboxProvider` (`OciSandboxProvider` or fail-closed local `HostOsSandboxProvider`); standing checks always run air-gapped (`--network=none`). | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Memory`** | Durable Markdown knowledge stored directly under `memory/` in the Git `Workspace`—read and searched natively by workers with zero derived database tables. | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Skill`** | A reusable procedure following the `agentskills.io` open standard (`SKILL.md`) under `skills/` in the Git `Workspace` (built-in meta-skills `skills/learning/SKILL.md` and `skills/verification/SKILL.md` are protected paths). | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Gateway`** | Single server-side zero-secret chokepoint (`OutboundGateway` + `LlmBudgetProxy`) mediating every external connector call and BYOK model request with SSRF DNS-pinning, secret injection, and idempotent `External Actions`. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |
| **`Connector`** | A registered external HTTP or MCP capability attached to a `Company` with explicit host/method/path allowlists and optional server-side `Secret` injection. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |
| **`Secret`** | An encrypted credential stored server-side via `SecretStore` and injected strictly inside `OutboundGateway` or `LlmBudgetProxy`—never mounted in worker compute. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |
| **`Audit`** | Immutable, scrubbed append-only SQLite record (`audit_log`) of policy decisions, external calls, proposals, merges, pauses, and secret rotations. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |

- **Three Swappable Infrastructure Ports:** `WorkerPort` · `SandboxProvider` · `SecretStore` (see [`system.md`](system.md#4-open-core-boundary--three-swappable-infrastructure-ports)).

---

## 3. Identifier, Unit & Event Naming Canon

### 3.1 Canonical Identifiers & Foreign Keys (11 Prefixed Entities)

| Concept | Field / Foreign Key | Prefixed ID (`prefix_<uuidv7>`) |
|---|---|---|
| `Company` | `company_id` | `cmp_<uuidv7>` |
| `Agent` | `agent_id` | `agt_<uuidv7>` |
| `Task` | `task_id` (`parent_task_id`) | `tsk_<uuidv7>` |
| `Trigger` | `trigger_id` | `trg_<uuidv7>` |
| `Session` | `session_id` | `ses_<uuidv7>` |
| `Proposal` | `proposal_id` | `prp_<uuidv7>` |
| `External Action` | `external_action_id` | `act_<uuidv7>` |
| `Finding` | `finding_id` | `fnd_<uuidv7>` |
| `Connector` | `connector_id` | `con_<uuidv7>` |
| `Secret` | `secret_id` | `sec_<uuidv7>` |
| `Audit` Entry | `audit_id` | `aud_<uuidv7>` |

### 3.2 Units, Risk Classes & Events
- **Money & Ratios (`*_micros`, `*_bps`):** Exact 64-bit integer USD micro-units (`1 USD = 1_000_000 micros`) and basis points (`100% = 10_000 bps`). Never use floating-point numbers for money, budgets, or ratios.
- **Explicit Units:** Suffix durations (`*_seconds`, `*_ms`), sizes (`*_bytes`), UTC RFC 3339 timestamps (`*_at`, fixed 27-char `YYYY-MM-DDTHH:MM:SS.ffffffZ`), and hex hashes (`*_sha256`).
- **Actor Kind (`actor_type`):** Strictly `founder | agent | system`.
- **Action Risk (`action_risk`):** Strictly `read | external_write | financial`. Unclassified mutating calls fail closed to `external_write` on allowlisted connectors (requiring a `Proposal`) and deny on non-allowlisted hosts.
- **Event Names:** `<resource>.<past_tense_verb>` (e.g., `task.created`, `task.merged`, `session.started`, `proposal.requested`, `proposal.resolved`, `finding.recorded`, `company.paused`).

---

## 4. Synonym Lock (Use This, Not That)

| Use (Canonical) | Do Not Use (Drift Traps) |
|---|---|
| `company` / `company_id` | `org`, `org_id`, `organization`, `tenant`, `tenant_id` |
| `charter` (`COMPANY.md`) | `constitution`, `manifest`, `system_prompt` |
| `agent` / `agent_id` | `employee`, `employee_id`, `bot`, `persona` |
| `task` / `task_id` | `work_item`, `work_item_id`, `ticket`, `job` |
| `session` / `session_id` | `run_id`, `conversation`, `thread` |
| `proposal` / `proposal_id` | `approval`, `approval_id`, `decision_id`, `escalation_ticket` |
| `trigger` / `trigger_id` | `cron_job`, `routine`, `automation` |
| `workspace` | `desk`, `project_dir`, `custody_repo` |
| `gateway` | `egress_router`, `proxy_service` |
| `connector` | `plugin`, `integration` |
| `secret` | `credential`, `vault_item` |

**Domain Neutrality Rule:** Never introduce single-industry terms into Core abstractions, schemas, APIs, or docs.

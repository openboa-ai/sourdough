# Glossary & Naming Canon

Sourdough separates its vocabulary into **two clean layers** matching its architecture:

1. **AI-Native Company OS** — the living organizational concepts founders and autonomous companies operate in (`Company`, `Charter`, `Member`, `Agent`, `Task`, `Trigger`, `Merge Gate`, `Proposal`, `Policy` & `Budget`).
2. **Agent Engine & Sovereign Infrastructure** — standard, widely understood engineering terms (`Workspace`, `SessionRunner`, `Session`, `Sandbox`, `Memory`, `Skill`, `Gateway`, `Connector`, `Secret`, `Audit`).

Every term below is the single canonical name across docs, code, schemas, APIs, CLI, and UI. Exact state machines, numeric thresholds, DDL, and endpoint URLs live strictly in each term's authoritative owner spec—never duplicated here.

---

## 1. AI-Native Company OS Vocabulary (10 Core Concepts)

| Term | Meaning in an AI-Native Company | Authoritative Owner |
|---|---|---|
| **`Company`** | One physically isolated autonomous organization running as a self-contained **Sovereign Node** (`state.db`, `workspace.git/`, `blobs/`, `SecretStore`, `node.key`), owning its `Charter`, `Members`, `Agents`, `Policy` & `Budget`, `Connectors`, and `Secrets`. One human operator may pair and switch across multiple `Companies` hosted locally, on a VPS/VPC, or on dedicated cloud boxes. | [`platform/sovereignty.md`](../platform/sovereignty.md) |
| **`Charter`** | The Company's living operating charter (`COMPANY.md`): purpose, thesis, strategy, risk posture, and non-goals—owned exclusively by human `owners` (agents may propose changes only through a `Proposal`). | [`platform/workspace.md`](../platform/workspace.md) |
| **`Member`** | A sovereign human identity enrolled inside a `Company` under one of three orthogonal **`Role`** values (`owner \| operator \| viewer`), authenticated directly by one or more paired **Ed25519 `Devices`** (zero external SaaS login dependency), holding final purpose, values, irreversible risk boundaries, and accountability (at least one active `owner` must remain on every active `Company`). | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Device`** | One paired human client keypair (`Ed25519` / Passkey-backed in WebCrypto, Secure Enclave, or OS Keyring) belonging to a `Member` inside a `Company` (`member_devices`), authenticating every API request and signing high-privilege step-up challenges and `Proposal` resolutions directly inside the Company's Sovereign Node. | [`security/identity-and-secrets.md`](../security/identity-and-secrets.md) |
| **`Agent`** | A persistent living AI member of a `Company` with an immutable identifier and `slug`, clear area of ownership, model preference, optional pinned `sandbox_image`, and least-privilege `Policy` scope. Read-only research and open-web browsing run as isolated child `Sessions`; parallel write work, peer review, and autonomous learning run as single-owner `Tasks`. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Task`** | A hierarchical goal or deliverable owned exclusively by one `Agent` (covering founder work, delegated child work, peer reviews, and trigger-spawned recurring/learning runs), producing durable **`Artifacts`** and cleared through the deterministic server **`Merge Gate`**. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Trigger`** | A `$0`-idle wake rule (`cron \| timer \| event`) owned by an `Agent` (`owner_agent_id NOT NULL`) that spawns a new `Task` on fire without human prompting (with `$0` pre-checks to skip idle runs). Same-session timed waits use `session_wait(until_at=...)`. | [`company-os/orchestration.md`](../company-os/orchestration.md) |
| **`Merge Gate`** | Deterministic server-side branch-protection & reality check clearing merges onto `main` at `$0` LLM cost: executes pinned `main` `.sourdough/checks.json` commands in a fresh check-only `Sandbox`, enforces Protected-Path boundaries, verifies any non-author peer review attestation rule, and records `tasks.rollback_ref` (`[Undo]`). Qualitative review and falsification live organically in `Agents`, peer cross-review, and shared `skills/verification/SKILL.md`. | [`company-os/orchestration.md`](../company-os/orchestration.md) |
| **`Proposal`** | An agent-staged execution plan, Git diff, or deadlock resolution item surfaced strictly at the **4 Irreducible Human Stops** (financial threshold, authority/`Charter` change, gated irreversible external effect, unresolvable deadlock) for device-signed human resolution (`Approve · Steer · Reject`, or `/reconcile` for `deadlock_reconcile`). Stored permanently in the Company's SQLite `proposals` table (single source of truth) so founder taste compounds without repetition. | [`security/policy-and-audit.md`](../security/policy-and-audit.md) |
| **`Policy` & `Budget`** | Deterministic server-side rules and hard ceilings—exact integer daily/monthly operating spend (`cost_micros`), financial action caps, allowed `Connectors`/hosts, protected paths, concurrency/turn bounds, and `0ms` **`Company Pause`**—enforced in code inside the Company's Sovereign Node outside model reasoning. | [`security/policy-and-audit.md`](../security/policy-and-audit.md) |

*(Supporting Company OS terms: **`Presence`** = three honest priority-ordered live states `Waiting on you > Working > Quiet`; **`Artifact`** = a structured deliverable pointer `{ path | blob_id, title, kind }` declared on `task_complete` and persisted inside `tasks.merge_receipt_json`—zero separate table; **`Finding`** = a persisted, evidence-backed insight or deduplicated deterministic OS anomaly alert surfaced from reality to challenge assumptions and widen founder vision.)*

---

## 2. Agent Engine & Sovereign Infrastructure Vocabulary (10 Standard Terms)

| Term | Standard Engineering Role | Authoritative Owner |
|---|---|---|
| **`Workspace`** | The Company's single authoritative standard Git repository (`GitProvider`); concurrent `Tasks` work on isolated `task/<task_id>` branches merged via single-commit squash/`--no-ff` atomic compare-and-swap with `Sourdough-Merge-Id`. | [`platform/workspace.md`](../platform/workspace.md) |
| **`SessionRunner`** | Single authoritative in-process server-side execution loop in `runtime/` driving an `Agent` over one `Session`, invoking provider-native SDKs (or explicitly bound loopback non-production tool-less CLI adapters `codex-cli`, `claude-cli`, `gemini-cli`) strictly through the swappable **`LlmGateway`** port (`anthropic-native`, `openai-native`, `google-native`, `openai-compat`) and routing 100% of tools through Sourdough's Policy/Gateway bridge with zero host file/shell built-ins. | [`agent-runtime/harness.md`](../agent-runtime/harness.md) |
| **`Session`** | One durable append-only execution thread (`session_events`) always belonging to a `Task` (`task_id NOT NULL`) and persistent `Agent` (`agent_id NOT NULL`, zero job-role enums), decoupled from compute so work pauses at `$0`, spawns isolated child `Sessions` (`isolation_scope`: `standard \| read_only \| workspace_blind`, monotonic inheritance, `depth <= 5`, plus `fresh_context`), compacts long histories cleanly, and resumes on any fresh `Sandbox`. | [`agent-runtime/sessions.md`](../agent-runtime/sessions.md) |
| **`Sandbox`** | Lazy, disposable, air-gapped (`network = off`), zero-secret compute (hardened OCI locally; MicroVM or user-space-kernel isolation required in `ENV=production`), running shell commands and code/tests via archive-only `.git`-free sync with explicit read-only `/blobs/<id>` inputs and bounded `BlobStore` exports. | [`agent-runtime/sandbox.md`](../agent-runtime/sandbox.md) |
| **`Memory`** | Durable Markdown knowledge in the Git `Workspace`, surfaced via a compact `memory/` Topic Index with mechanical `[EXPIRED]` freshness stamps and searched live (`ranked` & `exact`) via `GitProvider` with zero derived database tables and 100% branch freshness. | [`agent-runtime/memory.md`](../agent-runtime/memory.md) |
| **`Skill`** | A reusable, versioned procedure following the `agentskills.io` open standard (`SKILL.md`) verbatim in the Git `Workspace`—including the default shared `skills/learning/SKILL.md` (executed by each `Agent` via normal P3 learning `Tasks`) and `skills/verification/SKILL.md` (peer & clean-room review craft)—where routine domain skills evolve autonomously behind lightweight schema checks and 1-click `[Undo]`, while the two built-in meta-skills require `owner` `Proposal` authorization (strictly non-authoritative for `Policy`). | [`agent-runtime/learning.md`](../agent-runtime/learning.md) |
| **`Gateway`** | Single server-side zero-secret chokepoint mediating **all** network-touching and protected outbound calls (LLM, `Connectors` including zero-secret Isolated Browser MCP servers, Web Search & Fetch, protected Git gates), enforcing SSRF protection, structural `workspace_blind` open-web isolation, response bounds, provenance tagging, and idempotent **`External Actions`**. | [`security/gateway.md`](../security/gateway.md) |
| **`Connector`** | Any external system or capability attached to a `Company` (MCP server—including zero-secret Isolated Browser servers—HTTP/OpenAPI API, external HTTPS Git remote, financial custodian, accounting suite, or messaging channel) exposing callable **`Tools`**. | [`security/gateway.md`](../security/gateway.md) |
| **`Secret`** | An encrypted credential stored server-side via `SecretStore` and injected strictly inside `Gateway` / `LlmGateway`—never mounted in a `Sandbox` or shown to prompts. | [`security/identity-and-secrets.md`](../security/identity-and-secrets.md) |
| **`Audit`** | Immutable, scrubbed append-only record of policy checks, external calls, `Proposals`, spend entries, device pairings, and security transitions. | [`security/policy-and-audit.md`](../security/policy-and-audit.md) |

- **Six Swappable Infrastructure Ports:** `GitProvider` · `BlobStore` · `RemoteTransport` · `SandboxProvider` · `SecretStore` · `LlmGateway` (see [`system.md`](system.md#4-open-core-boundary--six-swappable-infrastructure-ports)).

---

## 3. Identifier, Unit & Event Naming Canon (Anti-Divergence Lock)

All schemas, DTOs, APIs, events, and logs MUST obey these exact naming rules across every session:

### 3.1 Canonical Identifiers & Foreign Keys
| Concept | Field / Foreign Key | Prefixed ID (`prefix_<uuidv7>`) |
|---|---|---|
| `Company` | `company_id` | `cmp_<uuidv7>` |
| `Member` | `member_id` | `mem_<uuidv7>` |
| `Device` | `device_id` | `dev_<uuidv7>` |
| `Pairing Invite` | `invite_id` | `inv_<uuidv7>` |
| `Agent` | `agent_id` | `agt_<uuidv7>` |
| `Task` | `task_id` (`parent_task_id`) | `tsk_<uuidv7>` |
| `Trigger` | `trigger_id` | `trg_<uuidv7>` |
| `Session` | `session_id` (`parent_session_id`) | `ses_<uuidv7>` |
| `Proposal` | `proposal_id` | `prp_<uuidv7>` |
| `External Action` | `external_action_id` | `act_<uuidv7>` |
| `Finding` | `finding_id` | `fnd_<uuidv7>` |
| `Connector` | `connector_id` | `con_<uuidv7>` |
| `Secret` | `secret_id` | `sec_<uuidv7>` |
| `Audit` Entry | `audit_id` | `aud_<uuidv7>` |

### 3.2 Units, Concurrency, Risk Classes & Events
- **Money & Ratios (`*_micros`, `*_bps`):** Exact 64-bit integer USD micro-units (`1 USD = 1_000_000 micros`, e.g., `cost_micros`, `daily_budget_micros`) and exact integer basis points (`100% = 10_000 bps`, e.g., `learning_budget_cutoff_bps = 8500`). Never use floating-point numbers for money, budgets, or policy ratios.
- **Explicit Units:** Always suffix durations (`*_seconds`, `*_ms`), sizes (`*_bytes`), UTC RFC 3339 timestamps (`*_at`), and lowercase hex hashes (`*_sha256`). Never declare unitless `timeout`, `limit`, or `size`.
- **Concurrency & Idempotency:** Use `lease_epoch` (monotonic positive integer fencing token) for exclusive `Session` progression ownership and `idempotency_key` (deterministic key derived from `(company_id, session_id, llm_output_event_seq, tool_call_id)`) on every mutating `External Action`.
- **Data Provenance:** Strictly `trusted_charter | human_judgment | internal_workspace | untrusted_external`.
- **Actor Kind (`actor_type`):** Strictly `member | agent | system`.
- **Action Risk (`action_risk`):** Strictly `read | internal_write | external_write | financial` (unclassified mutating tools fail closed to `external_write` on allowlisted connectors—requiring a `Proposal` by default—and `Deny` on non-allowlisted connectors).
- **Event Names:** Always `<resource>.<past_tense_verb>` (e.g., `task.created`, `session.paused`, `proposal.requested`, `proposal.resolved`, `finding.recorded`, `company.paused`, `device.paired`).

---

## 4. Synonym Lock (Use This, Not That)

| Use (Canonical) | Do Not Use (Drift Traps) |
|---|---|
| `company` / `company_id` | `org`, `organization`, `tenant`, `workspace_id` |
| `charter` (`COMPANY.md`) | `constitution`, `manifest`, `system_prompt` |
| `member` (`owner \| operator \| viewer`) | `collaborator`, `seat`, `admin` |
| `device` / `device_id` | `client_token`, `session_cookie`, `api_token` |
| `agent` / `agent_id` | `employee`, `worker`, `bot`, `assistant`, `persona` |
| `task` / `task_id` | `work_item`, `job`, `ticket`, `issue`, `mission` |
| `trigger` / `trigger_id` | `routine`, `cron_job`, `automation`, `schedule_rule` |
| `session` / `session_id` | `run`, `thread`, `execution`, `conversation` |
| `proposal` / `proposal_id` | `approval`, `approval_ticket`, `escalation_ticket`, `decision_id` |
| `sandbox` | `container_runner`, `vm`, `workstation`, `compute_node` |
| `workspace` | `desk`, `project_dir`, `custody_repo` |
| `gateway` | `broker`, `proxy_service`, `egress_router` |
| `connector` | `plugin`, `integration`, `adapter_app` |
| `secret` | `credential`, `vault_item`, `api_token` (for stored company secrets) |
| `policy` / `budget` | `guardrail`, `rule_set`, `hard_controls` |

**Domain Neutrality Rule:** Never introduce single-industry terms into Core abstractions, schemas, APIs, or navigation.

---

## 5. Term Growth & Zero-Bottleneck Enforcement

Vocabulary governance MUST prevent real schema/API drift without becoming a prose-policing bottleneck (*Tight Rails, High Creative Freedom*):

1. **Reuse First, Register Only First-Class Concepts:** Before naming a new persisted entity, public API resource, or cross-cutting concept (spanning `>= 2` subsystems), check this glossary and reuse existing terms verbatim. Keep module-private helpers and external connector fields local—never bloat this file with internal trivia.
2. **Same-PR Parity for First-Class Entities:** Adding or renaming a first-class prefixed entity (`prefix_<uuidv7>`) updates this glossary, the central ID prefix registry, schemas, and OpenAPI in the same PR.
3. **Zero-False-Positive Mechanical Checks Only:** Automated checks enforce **only** unambiguous structural invariants at persisted schema and public DTO boundaries—(a) 1:1 parity between the central first-class ID prefix registry and §3.1, (b) exact forbidden FK collisions (`org_id`, `tenant_id`, `employee_id`, `work_item_id`, `approval_id`, `decision_id`, `run_id`), and (c) exact integer money (`*_micros`) / basis points (`*_bps`) / explicit unit suffixes—while **never** banning ordinary English words (`run`, `job`, `thread`, `issue`, `key`) in prose or local helper code.
4. **Automatic Client Propagation:** Canonical backend DTO names propagate automatically to the Web Client via OpenAPI schema generation (`schema.d.ts`).

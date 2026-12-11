# Calm 99%-Absence Human Experience

Sourdough embodies `WHITEPAPER.md` §4 (**Calm, Honest Presence**, **Momentum Beyond Your Hands**, **Taste That Scales—and Thinking That Expands**) and `TASTE.md` §III–§IV. Sourdough is designed for **99% human absence**: living `Agents` carry not only continuous execution but also **operational taste**, verifying and refining work against cold reality for days at a time while humans stay away. Humans step in strictly for the **irreducible 1%**—setting `Charter` purpose and hard boundaries, resolving rare sovereign stops, calibrating taste anchors asynchronously when structural drift appears, absorbing reality's counter-evidence, and exercising instant emergency control.

This document separates **slow durable experience laws and host-truth contracts** (which govern Web, Desktop, `sourdough` CLI, outbound channels, and future agent-composed surfaces equally) from **fast sacrificial Day-0 UI composition** (built on `@openboa/yogurt` + `@ui-sdk/react`).

---

## 1. Slow Durable Experience Laws (99% Absence & Agent-Capable Taste)

1. **Zero UI While Healthy (Silence as the Default Surface):**
   - During 99% of the week, the best interface is complete silence. Outbound channel `Connectors` stay quiet across healthy `Working` and `Quiet` states, interrupting humans strictly for genuine `Waiting on you` stops—or on founder-opted, low-frequency periodic briefings (never per-task notification spam).
2. **Time-Compressed Reality Over Raw Activity Feeds:**
   - After days of 24/7 operation, reverse-chronological task or session feeds impose an unbearable reading tax. Every return surface leads with **`GET /api/v1/companies/{company_id}/briefing?since=...`** (anchored on per-member `members.last_visited_at`, advanced explicitly via `POST /briefing/ack` for full Web/Desktop/CLI parity)—a **`$0`-LLM deterministic structural delta** surfacing all active `Waiting on you` items, check-verified merges and declared `Artifacts` (`artifact_refs`), early-killed weak work, P3 self-evolution merges, open reality `Findings` (including upward `assumption_challenge`), and honest autonomy/economic vital signs.
   - **Citation-Linked Narrative Briefs (Zero Hidden OS LLM Calls):** Companies wanting an optional narrative weekly/periodic synthesis run a normal company-authored `cron` `Trigger` that commits a Markdown `Artifact` (e.g., `briefings/<date>.md`) with mandatory citation links directly to authoritative `Task`, Git diff, `Artifact`, `Finding`, or `Audit` records—displayed cleanly atop `/briefing` when present.
3. **Anti-Interruption Law & Asynchronous Taste Calibration:**
   - Because `Agents` carry operational taste—grounded in `COMPANY.md`, permanent `proposals.resolution_note` precedents, clean-room pairwise critique, and empirical verification ([`agent-runtime/learning.md`](../agent-runtime/learning.md))—agents **MUST NOT** escalate routine quality, style, or reversible execution trade-offs to humans.
   - Agents decide, verify, and ship reversible work autonomously within hard `Policy` bounds (always reversible via 1-click `[Undo]` with optional 1-line `reason` -> `tasks.revert_reason`). Humans calibrate taste **asynchronously at the anchor layer**—one `Charter` edit, `Steer` note, or reasoned `[Undo]` realigns the next thousand autonomous decisions without turning founders into per-task approvers.
   - Rising **human-interrupt rate** (`Proposals` per check-verified outcome) is tracked and surfaced as an operational defect to eliminate, not accepted as normal workload.
4. **Headless Multi-Surface Parity & Absolute UX Refusals (`TASTE.md` §V, `WHITEPAPER.md` §6):**
   - **One API, Equal Surfaces:** Web, Desktop, `sourdough` CLI, and channel `Connectors` speak strictly to one authoritative `/api/v1` HTTP/SSE API ([`reference/api-and-cli.md`](../reference/api-and-cli.md)). Outbound channel alerts carry authenticated deep links to Web/CLI (inbound webhooks remain strictly untrusted `event` triggers); zero UI-only endpoints, zero client-side security theater, and full 24/7 autonomous operation with zero clients connected.
   - **Explicit Refusals:**
     - **No chat wrapper / "CEO chatbot":** Never trap company state, cost, or authority behind an open-ended conversation box.
     - **No human-office roleplay:** No virtual floorplans, animated office avatars, or simulated agent chatrooms.
     - **No surveillance dashboards or approval mills:** No 12-widget monitoring walls forcing continuous babysitting and no routine ticket-clerk approval queues.
     - **No clutter disguised as options:** Zero "Simple vs. Advanced" mode toggles, zero multi-step onboarding tooltip tours, and zero single-industry vertical tabs in Core (each company surfaces its domain reality through neutral `Artifacts` and `Findings`).

---

## 2. Host-Owned Radical Honesty Contracts (Across Every Surface)

Presentation, typography, surface physics, motion, and accessibility belong exclusively to `@openboa/yogurt` + `@ui-sdk/react`. Sourdough exclusively owns **state truth, freshness, permissions, scope isolation, and consequential effects**, enforcing five non-negotiable invariants on every surface:

### 2.1 Priority-Ordered 3-State `Presence` (Zero Silent Stranding)
At the top of every active company surface, one quiet status indicator computes truth deterministically from authoritative server state in strict priority order:

| Priority | State | Exact Condition | Human Meaning |
|---|---|---|---|
| **1 (Highest)** | **`Waiting on you`** | `pending_proposals_count > 0` (including any `deadlock_reconcile` / `deadlock_retry`) OR `company.paused == 1` (manual emergency pause) OR monthly operating budget exhausted or deferred below minimum viable call budget for the current UTC month (`monthly_budget_micros IS NOT NULL AND monthly_spent_micros >= monthly_budget_micros`, OR open `critical:operating_budget.monthly_exhausted:<current-YYYY-MM>` finding; prior-month exhaustion findings auto-dismiss on UTC month rollover and never hold `Presence` across months) OR any `external_actions.status == 'unknown'` awaiting reconciliation OR any circuit-broken `triggers.status == 'paused'` (`paused_reason IS NOT NULL`) OR any `tasks.status == 'blocked'` OR any `tasks.status == 'waiting_human'` lacking an active-agent `proposals.fulfillment_status == 'pending'` (claimable or actively leased) OR any non-terminal `Task` (`open \| running`) with zero active `Sessions` OR any non-terminal `Task` (`open \| running`) or pending merge fulfillment stranded on a `paused` `Agent` (including a `waiting_async` session waiting on a child `Task` whose owner `Agent` is `paused`) OR any other open critical OS anomaly `Finding` (`findings.status == 'open' AND kind == 'anomaly' AND source_session_id IS NULL AND dedupe_key LIKE 'critical:%'`, excluding expired prior-month `critical:operating_budget.monthly_exhausted:*` findings; e.g., `>= 2` consecutive UTC days hitting daily operating deferral, current-month sub-call-floor deferral, or MCP `tool_manifest_sha256` drift). | Your sovereign judgment, steering, unpausing, budget decision, or containment action is genuinely required right now. |
| **2** | **`Working`** | Zero `Waiting on you` blockers AND (`sessions.status == 'running'` > 0 OR claimable `sessions.status == 'queued'` (`not_before_at IS NULL OR not_before_at <= now()`, active `Agent`) > 0 OR any active-agent `proposals.fulfillment_status == 'pending'` (whether claimable or actively executing under a live `fulfillment_lease_expires_at`) > 0 OR `external_actions.status == 'executing'` > 0). | The company is executing, verifying, merging, or dispatching autonomously; you can stay away safely. |
| **3** | **`Quiet`** | Zero `Waiting on you` blockers AND zero running/claimable work (genuinely settled companies, pure future `until_at` sleeps, future `not_before_at`-deferred company or per-`Agent` daily operating budget or P3 learning queues auto-resuming at `00:00 UTC`, or armed `Triggers` idling cleanly at `$0`). | Everything is settled and healthy (if a company or individual `Agent` daily cap is reached, the spend bar / agent badge explicitly states `Daily cap reached — auto-resumes 00:00 UTC`). |

### 2.2 Four-State Request Lifecycle & Stale-Revision Invalidation
- **Honest Command Lifecycle:** Never celebrate `202 Accepted` or queued fulfillment as completed. Surfaces strictly distinguish **`Sent / Queued`** (accepted, awaiting worker fulfillment), **`Unknown`** (ambiguous external outcome—offers strictly `[Reconcile]`, never blind auto-retry), **`Confirmed`** (authoritative server receipt), and **`Rejected / Failed`** (with plain recovery action).
- **Stale-Revision Invalidates Confirmation:** If an open `Proposal` payload, `Task` revision, or `Policy` `If-Match` ETag changes while a human is reviewing it, the client immediately **clears any armed confirmation**, preserves the human's draft note, presents the updated evidence/diff, and requires a fresh explicit action. Opening a review never fires a command.

### 2.3 Honest Telemetry, Connectivity Loss & Zero-Grace Scope Isolation
- **No Dishonest Polish:** Render every metric and record alongside its unit, observation window, and `coverage_complete` status. Never coerce `null`/unavailable data into `0`, never show a green "All checks passed" mark when `checks_executed == 0`, and never stamp cached values with a fresh reconnect timestamp.
- **Connectivity Honesty:** On SSE, Direct HTTPS, or `E2EE` Relay disconnect (including when a laptop-hosted Sovereign Node sleeps), immediately overlay **`Disconnected — showing cached state as of <timestamp>`** and lock execution-advancing mutations rather than showing stale `Quiet` or `Working` as live truth.
- **Single-Company Switch & Zero-Grace Purge:** The local client holds one personal **Ed25519 Device Key** (WebCrypto / Secure Enclave / OS Keyring) paired to one or more Sovereign Company Nodes (keyed authoritatively by `node_id`, disambiguating colliding slugs via `/<slug>~<node_short>/*` and labelling paused post-move local copies as `moved_backup`), while `/<slug>/*` displays strictly **one active `Company` at a time** ([`platform/sovereignty.md`](../platform/sovereignty.md#1-sovereign-node-layout--switch-only-multi-company-experience)). Switching companies, receiving `401`/`403`, or having a device revoked **synchronously closes SSE/relay subscriptions, performs zero-grace immediate purge of client caches, visible views, and accessibility tree text, and discards late-arriving responses** from the prior scope.

### 2.4 Instant (`0ms`) `Company Pause` & Containment Survival
- Always one deliberate click away in the active company header (`owner` or `operator`; resume strictly `owner`-only with signed step-up and logged confirmation reason).
- While paused, execution-advancing controls (`Approve`, `Steer`, `New Task`, `Promote`) disable cleanly while every containment control (`Reject` [non-destructive refusal—queues refusal without executing while paused], `Cancel`, `[Undo]`, `[Reconcile]`, `Pause/Retire Agent`, `Revoke/Rotate Secret`, `Remove Member / Revoke Device`, `Edit COMPANY.md`) remains immediately usable.

### 2.5 Non-Hijacking Streams & Agent-UI Safety Boundary
- **Reading Position Stability:** While a human inspects an older turn or diff on a live streaming `Session`, never yank scroll position as new chunks arrive—keep the reading anchor stable and surface a quiet `"Jump to latest"` cue. Never let streaming indicators or agent artwork imply task success.
- **Agent-UI / Automation Boundary:** Even where client surfaces expose structured accessibility or `@ui-sdk/react` agent hooks, **no agent or browser automation may auto-confirm a 4-stop `Proposal` or bypass signed `owner` step-up authentication**—all signature verification, step-up challenges, and confirmation semantics remain strictly enforced inside the Company's Sovereign Node.

---

## 3. 5-Second Sovereign Decision Craft (`Approve · Steer · Reject` & `[Reconcile]`)

Because `Proposals` fire strictly at the 4 Irreducible Human Stops (rare by design under 99% absence), every `Proposal` card is **context-complete on one screen** with strict human-first progressive disclosure—never forcing tab-hopping to reconstruct why a decision exists:

- **Tier 1 (Primary Surface — Stakes Before Technical Metadata):**
  1. **Stop Reason & Role Badge:** Plain-English stop category (`financial_threshold | authority_expansion | irreversible_external | unresolvable_deadlock`) and persisted `required_role` (`owner | operator`).
  2. **Asymmetric Impact Summary:** Explicit **"What changes"** vs. **"What stays untouched"**, exact `External Action` target and integer `amount_micros` OR clean diff preview with honest `Merge Gate` verification proof (`checks_executed`, `checks_passed`, optional non-author `review_attestation`).
  3. **Consequence & Countdown:** Clear statement of what executes on `Approve`, what cancels on `Reject`, and remaining `expires_at` countdown.
- **Tier 2 (Collapsed `"Technical details"` Disclosure — 1-Click Forensic Proof):**
  - Cryptographically bound `payload_sha256`, `action_kind`, `(base_main_sha, head_commit_sha, diff_digest_sha256)`, `trace_id`, and raw receipt JSON—always verified server-side on submit, never cluttering the primary reading edge.
- **Honest Verb+Object Action Controls:**
  - **`deadlock_reconcile` (`unknown` External Actions):** Strictly **`[Reconcile]`** (upstream status lookup or manual settlement)—never `Approve`, `Steer`, or `Reject`.
  - **`deadlock_retry`:** Strictly **`Steer`** (spawns fresh P1 revision `Session`) and **`Reject`** (closes cleanly).
  - **`external_action` / `gated_merge` / `strategic_choice`:**
    - **`Approve`** — Submits bound `payload_sha256` (disabled cleanly with plain explanation whenever a `financial` action lacks `amount_micros`—requiring `Steer` or `Reject`; signed step-up required for `owner`-scoped `financial_threshold` / `authority_expansion` / `strategic_choice`); executes via P1 worker and retains resolution + signed envelope & Ed25519 signature permanently in `proposals`.
    - **`Steer`** — Cancels held payload, saves concise guidance in `resolution_note` permanently as institutional taste precedent, and resumes the parked `Session` (or spawns a bounded P1 revision `Session` for gated merges).
    - **`Reject`** — Cancels held payload and records rationale permanently (non-destructive during `Company Pause`—queues refusal cleanly without killing the `Task`).

---

## 4. Day-0 Reference Web Architecture (Fast Sacrificial Layer)

The Day-0 Web UI is a **replaceable reference realization** of Sections 1–3, deliberately structured around the **1% founder visit** (designed so company-produced `Artifacts`, `Findings`, and future runtime-composed Yogurt views attach directly to the Briefing and Workspace seams without changing Core contracts). Every view keeps **one clear primary task, one leading reading edge, and clean causal breadcrumbs** (`Briefing <-> Artifact/Proposal <-> Task <-> Session <-> Audit`) rather than stacking nested drawers and modals.

### Primary Surfaces (Your 1% High-Leverage Visit)
| Route | Surface | Core Purpose & Actions |
|---|---|---|
| `/<slug>` | **Briefing** | `Presence` + `Company Pause` + 1-line **Direct** goal launcher (`POST /tasks` with optional `owner_agent_id` resolving via `default_agent_id` or sole active `Agent`—zero multi-field ticket-form friction); **Sovereign Queue** displaying a strict 1:1 union of **all 10 `Waiting on you` conditions** with direct remediation controls (`Approve/Steer/Reject` `Proposals`, `[Reconcile]` `unknown` actions, `[Steer/Cancel]` `blocked` or stranded tasks, `[Resume]` paused company/agent/circuit-broken trigger, `[Raise Cap / Dismiss]` for budget exhaustion or consecutive daily-burn anomalies, `[Re-Pin Connector]` for MCP manifest drift—absent cleanly when zero); **Since Last Visit** (`GET /briefing` deterministic delta + optional citation-linked company-authored brief `Artifact`, headline check-verified `Artifacts` with 1-click `[Undo]` + optional `reason` strictly when `tasks.rollback_ref IS NOT NULL AND reverted_at IS NULL` [offering 1-click P1 Rollback `Task` or `owner` `Restore` on `409 undo_merge_conflict`], plus reality `Findings` & upward `assumption_challenge` with `Acknowledge · Promote to Task · Refine Charter` [deep-linking to `/company` citing `finding_id`] `· Dismiss`, and explicit `Mark Caught Up` -> `POST /briefing/ack`); compact **Autonomy & Economics Pulse** (`GET /budget` live UTC spend + 4 honest vital signs separating check-verified merges from unchecked/zero-diff work and tracking **human-interrupt rate**). |
| `/<slug>/company` | **Company** | The high-leverage anchor controlling 99% of autonomous behavior: `Charter` (`COMPANY.md`) and `.sourdough/**` viewer/editor (`owner` direct commit with `expected_head_sha` CAS + signed step-up; non-owners read-only), `Agents` roster (immutable slug, path ownership `writable_path_globs`, per-agent quota & `Daily cap reached — auto-resumes 00:00 UTC` badge, `model_preference`, `sandbox_image`, pause/resume/retire), and Git `Workspace` (`Artifacts`, topic `Memory` with `[EXPIRED]` markers, `agentskills.io` `Skills` catalog & self-evolution history). |

### Watching the Living Company Work, Ledger & Hard Locks (On-Demand Surfaces)
| Route | Surface | Core Purpose & Actions |
|---|---|---|
| `/<slug>/work` | **Work** | Watching the living autonomous company operate (entered from Briefing citations or whenever you want to observe or steer active work): hierarchical `Tasks` tree (`acceptance_criteria`, `Merge Gate` receipts with honest `checks_executed` and any non-author `review_attestation`, `Steer`/`Cancel`/`[Undo]`), progressive-disclosure `Sessions` (concise summary + diff/artifact preview first; opt-in live non-hijacking streaming `session_events` when inspecting an active session, plus safely downloaded `BlobStore` logs on demand), and `$0`-idle `Triggers` (pace limits, manual `[Fire]`, circuit-breaker & `blocked_task_id` coalescing status). |
| `/<slug>/audit` | **Audit** | Immutable accountability ledger: complete `Proposal` taste-precedent history (`proposals`), `External Actions` log (highlighting `unknown` with automated & manual `[Reconcile]` usable while paused), filterable append-only `Audit` log with `trace_id`, and exact integer spend breakdown (`cost_micros`) with honest coverage indicators. |
| `/<slug>/settings` | **Settings** | Hard `Policy` & `Budget` locks (5 founder axes including `monthly_financial_limit_micros` & `default_agent_id`, `If-Match` CAS), `Connectors` & pinned `allowed_hosts` (including `channel` `outbound_events` default `['waiting_on_you']`), `Members`, `Devices` & `Pairing Invites` (QR/code device linking, device revocation, team onboarding), **`owner`-only** write-only `Secrets` (create/rotate/revoke—never revealing plaintext), portable `Workspace` + declarative company bundle (with scrubbed taste precedents) export/import (`owner`), emergency `POST /workspace/restore` (`owner` signed step-up), and `Company` deletion (`owner` signed step-up + `X-Confirm-Company-Slug`). |

---

## 5. Presentation Boundary (`@openboa/yogurt`) & Web Client Technical Contract (`apps/client/`)

- **Clean Design-System Delegation:** Visual tokens, neutral surface physics, typography, motion, keyboard focus, accessibility, and shared human+agent primitives belong exclusively to `@openboa/yogurt` + `@openboa/yogurt/agent-kit` + `@ui-sdk/react`. Sourdough never duplicates visual token values or overrides shared controls with arbitrary inline JSX styles.
- **Schema-Driven Type Parity & Security:** Wire types generate strictly from `/api/v1/openapi.json` (`schema.d.ts`)—zero hand-written shadow DTOs, zero `any` or unsound casts, and zero `dangerouslySetInnerHTML` ([`apps/client/AGENTS.md`](../../apps/client/AGENTS.md)).
- **Centralized Device-Signed Transport, E2EE Relay Framing & Ephemeral SSE Invalidation:** One typed transport module signs every request with the browser's non-extractable WebCrypto Ed25519 Device Key (zero ambient cookies, zero URL bearer tokens, zero CSRF headers needed), speaks identically over Direct HTTPS/loopback OR multiplexed `Noise_NK` `E2EE` Relay WebSockets (`RemoteTransport`), and owns live SSE event consumption (`GET /api/v1/companies/{company_id}/events` strictly via signed `fetch()` stream or authenticated Noise tunnel). SSE carries strictly ephemeral streaming deltas and invalidation hints; on connect or reconnect, TanStack Query re-hydrates directly from authoritative REST endpoints.

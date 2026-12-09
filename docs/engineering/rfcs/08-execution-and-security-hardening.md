# RFC 08: Execution Reliability, Full-Repo Secret Blocking & Capability Hygiene

- **Status:** Proposed
- **Target Schema Impact:** **0 new Core tables** (22 Core tables preserved). Alembic `0014_timer_reliability_columns` adds `consecutive_failures`, `last_failure_reason`, and `paused_reason` (and expands `timers.status` CHECK to include `'paused'`).
- **Owning Wiki Pages (on merge):** [Trust & Isolation](../../security/trust-and-isolation.md), [Tools & Gateway](../../platform/tools-and-gateway.md), [Agent Harness](../../platform/agent-harness.md), [Workstreams & Routines](../../capabilities/workstreams-and-routines.md), [Economics & Budgets](../../capabilities/economics-and-budgets.md), [Control Plane API](../../reference/control-plane-api.md), [CLI & Actions](../../reference/cli-and-actions.md), [Schema & Config](../../reference/schema-and-config.md).

---

## 1. Purpose & Problem Statement

Auditing Sourdough's Plane 1 enforcement and autonomous execution paths surfaces six concrete reliability and security gaps:

1. **Incomplete Git Push Secret Scanning & URL Redaction:** `runtime/repos/pre_receive.py` currently loads file contents only for `AGENTS.md`, `MEMORY.md`, `.agents/skills/`, and governance JSON files, leaving general source code and company files unscanned for leaked credentials on push. Additionally, `foundation/scrubbing.py` has a greedy assignment regex and does not redact URL `user:pass@` userinfo or sensitive URL query parameters (`?api_key=`, `?accessToken=`, `?X-Amz-Signature=`, `?token=`).
2. **Unbounded Upstream LLM Stream Stalls:** `runtime/proxy/llm.py` streams upstream responses via `resp.aiter_bytes()` without a per-chunk idle timeout, allowing a stalled upstream SSE connection to hang a shift until its entire wall-clock timeout expires.
3. **Coarse Repeat Loop Guard & Missing Turn-Budget Checkpoint:** `company/gateway.py`'s `_ToolRepeatGuard` hard-fails at 3 identical calls with zero warning stage, breaks legitimate read-only polling whose upstream output is changing, and does not warn employees as they approach `90%` of their shift LLM request ceiling.
4. **Unbounded Recurring Timer Failures & Mid-Day Budget Exhaustion:** `company/scheduler/timers.py` retries broken recurring timers indefinitely without structured failure/pause reason codes or automatic pause on consecutive failures. `company/dispatch/routing.py` lacks a shift-start budget cushion to downgrade to a same-provider lightweight profile once daily budget consumption crosses `80%`, risking abrupt mid-day company pause (or cache-destroying mid-shift switches).
5. **High-Latency Multi-Call Triage & Linear Connector Search:** Agents performing multi-item triage or reconciliation must issue sequential `:8000 /v1/actions/call` HTTP round-trips and scan connector action lists without keyword search.
6. **Unbounded Skill Accumulation:** `agent/consolidation.py` extracts new skills during Dreaming but lacks usage-backed lifecycle hygiene to mark stale skills and propose reversible `.archive/` curation through standard `pre-receive` and SoD review gates.

---

## 2. Target Architectural Contracts

### 2.1 Full-Repo Secret Blocking & Hardened Scrubbing

- **`foundation/scrubbing.py`:**
  - Tighten assignment secret regex to avoid over-greedy cross-field matching while preserving all existing credential detectors.
  - Add deterministic redaction and detection for:
    - URL userinfo credentials (`https://user:pass@host/...` -> `https://user:__SOURDOUGH_REDACTED__@host/...`),
    - Sensitive URL query parameters (`api_key`, `apikey`, `access_token`, `accessToken`, `token`, `auth`, `sig`, `signature`, `X-Amz-Signature`, `X-Amz-Security-Token`, `X-Goog-Signature`, `key`, `secret`, `client_secret`).
- **`runtime/repos/pre_receive.py`:**
  - Extend `_inspect_git_update()` and `evaluate_push_policy()` to inspect **all** added/modified text blobs in every pushed commit (bounded by explicit constants: `MAX_SECRET_SCAN_FILES = 256`, `MAX_SECRET_SCAN_BLOB_BYTES = 512 * 1024`, binary-file null-byte skip) using `contains_raw_secret()`.
  - Any pushed code, config, markdown, or data file containing a raw secret fails closed (`403`) with file path and scrubbed rule hint—never echoing raw secret bytes.

### 2.2 Plane 1 Stream-Silence Guard, Two-Stage Loop Guard & 90% Turn Checkpoint

- **Per-Chunk SSE Stream-Silence Timeout (`runtime/proxy/llm.py`):**
  - Wrap each `aiter_bytes()` chunk read in `asyncio.timeout(stream_idle_timeout_seconds)` (default `180.0s`, configurable via `SandboxProxyConfig.llm_stream_idle_timeout_seconds` bounded `15.0..600.0`).
  - On stream silence timeout, abort the upstream stream cleanly, record partial scrubbed telemetry/usage in `finally`, and surface a bounded error rather than hanging indefinitely.
- **Upgraded `_ToolRepeatGuard` & Turn-Budget Checkpoint (`company/gateway.py`):**
  - Two-stage detection: **`3x` consecutive identical `(action, canonical_args)` emits a non-fatal warning in `meta.loop_warning`**; **`6x` raises `ThrashingDetectedError`** (`429 thrashing_detected`).
  - **Read-Only Changing-Output Polling Exemption:** For non-mutating (`mutating=False`) actions, track the SHA-256 hash of the previous response body; if the response hash changes between consecutive identical calls, reset the consecutive identical-output streak so legitimate status polling is not falsely killed.
  - **90% Shift Request Checkpoint:** When a shift's recorded LLM/gateway request progress reaches `>= 90%` of `sandbox.policy.max_llm_requests_per_shift`, attach `meta.turn_budget_warning` advising the employee to checkpoint work and hand off cleanly.

### 2.3 Automation Failure Taxonomy, 5-Failure Auto-Pause & Shift-Start Quota Cushion

- **Timer Reliability (`company/scheduler/timers.py`, Alembic `0014_timer_reliability_columns`):**
  - Add `consecutive_failures` (`INT64 DEFAULT 0`), `last_failure_reason` (`TEXT NULL`), and `paused_reason` (`TEXT NULL`) to `timers` (still **22 Core tables**), and expand `ck_timers_status` to `IN ('active', 'paused', 'done', 'cancelled')`.
  - Introduce canonical machine-readable `FailureReason` and `PausedReason` enums (`foundation/contracts/state_models.py` / `company/scheduler/timers.py`).
  - Record shift outcomes against originating `timer_id`: a succeeded shift resets `consecutive_failures = 0`; **`5` consecutive failures (`MAX_CONSECUTIVE_TIMER_FAILURES = 5`)** automatically transitions the timer to `status='paused'` with `paused_reason='consecutive_failures_exceeded'`, upserts an `operational_signals(category='alert', severity='warning')` signal, and emits `company.health_alert` to the executive lead. Board or authorized operator can explicitly resume the timer (`status='active'`, resetting `consecutive_failures = 0`).
- **Shift-Start Quota Downgrade Cushion (`company/dispatch/routing.py`):**
  - Extend `ShiftRoutingInput` with `daily_budget_utilization: float = 0.0` (peak of daily USD and token utilization computed once before launching the shift).
  - When `daily_budget_utilization >= 0.80` (configurable `BudgetConfig.downgrade_cushion_ratio = 0.80`, `0.0` disables) and a same-adapter, same-provider lightweight cushion profile (`cushion` or `lightweight`) exists in `execution_profiles`, select it **once at shift start** (`router_reason="budget_cushion:ratio=...:profile=..."`), preserving Shift-Sticky prompt cache affinity for the entire shift.

### 2.4 Programmatic Action Batching & Stemmed Tool Discovery

- **Bounded Action Batching (`runtime/proxy/actions.py`, `sdk/client.py`, `sdk/cli.py`):**
  - Add `:8000 POST /v1/actions/batch` accepting `{"calls": [{"action": ..., "args": ..., "idempotency_key"?, "dry_run"?}], "stop_on_error": false}` capped at `MAX_ACTION_BATCH_SIZE = 16`.
  - Every item executes sequentially through the full `ActionGateway` pipeline (Fence -> Pause -> IAM -> Repeat Guard -> Delivery Budget -> Audit) with zero privilege bypass; responses return per-item envelopes plus summary counts.
  - Add `SourdoughClient.call_batch()` in stdlib-only `sdk/client.py` and `sd call-batch` in `sdk/cli.py`.
- **Stemmed Keyword Search on `connector.list` (`company/connectors/discovery.py`):**
  - Add optional `q: str` argument to `connector.list` (`_ALLOWED_CONNECTOR_LIST_KEYS` + `connector_list_descriptor()`) performing deterministic, zero-dependency token + suffix-stemmed matching across connector names, summaries, action names, action summaries, and views (strictly filtered through actor IAM visibility first).

### 2.5 Two-Stage Skill Curator (`agent/consolidation.py`)

- Track skill invocations from shift action/desk telemetry (`skill_usage_stats` persisted in consolidation summary metadata) without polluting Layer 1 prompts.
- **Stage 1 (Deterministic Stale Detection):** Mark skills unused for `>= 14` days as stale in Dreaming consolidation reports.
- **Stage 2 (Reversible `.archive/` Curation Proposal):** For skills unused for `>= 30` days that are neither pinned (`pinned: true` in frontmatter) nor referenced by active timers or `AGENTS.md`, generate a reversible move proposal into `.agents/skills/.archive/<skill-name>/` on a standard agent work branch subject to `pre-receive`, `skill_gate.py`, and independent SoD review.

### 2.6 Follow-On Opt-In Ecosystem Extensions (Out of Scope for Initial Merge)

Future opt-in adapters—external Port 4 `SecretStore` plugins (vault/password-manager CLI resolvers keeping zero-`os.environ` on-demand reads), a fourth outbound-WebSocket `relay` `InboundDriver`, fast static type-checker/LSP bundles for Plane 2 coding images, external inter-company A2A adapters, and an opt-in egress firewall profile—remain separate follow-on RFCs so this hardening change stays focused and independently verifiable.

---

## 3. Acceptance Oracles

1. **Full-Repo Secret Push Blocking & URL Scrubbing:** Pushing a general Python/TypeScript/JSON file under `/repo/company/` containing an API key, private key, or URL with `user:pass@` or `?api_key=...` is rejected (`403`) by `pre_receive.py` without echoing the secret; `scrub_text` and `scrub_value` redact URL userinfo and query-param credentials without corrupting benign text.
2. **Stream-Silence & Two-Stage Loop Guard:** An upstream SSE stream that stalls past `llm_stream_idle_timeout_seconds` aborts cleanly and closes upstream handles. Repeating an identical mutating call triggers `meta.loop_warning` on call `3` and `ThrashingDetectedError` on call `6`; repeating a read-only call whose output changes across calls does NOT trigger `ThrashingDetectedError`.
3. **Timer Auto-Pause & Shift-Start Budget Cushion:** Five consecutive failed timer shifts pause the timer (`status='paused'`, `paused_reason='consecutive_failures_exceeded'`), emit an `operational_signals` alert, and stop further ticks until resumed; a succeeding shift resets the counter. At `>= 80%` daily budget utilization, `select_shift_execution_profile()` selects the same-provider `cushion` profile at shift start and holds it sticky for the shift.
4. **Bounded Action Batching & Stemmed Discovery:** `POST /v1/actions/batch` enforces `MAX_ACTION_BATCH_SIZE = 16`, applies full per-item IAM/audit/delivery-budget checks (including mixed allow/deny results), and works via `SourdoughClient.call_batch()`. `connector.list(q="issues")` matches `list_issue` / `create_issues` via stemmed search while hiding unauthorized actions.
5. **Two-Stage Skill Curator:** Unused skills are flagged at 14 days and proposed for reversible `.archive/` relocation at 30 days while exempting pinned and timer-referenced skills and enforcing `pre-receive` + `skill_gate.py`.

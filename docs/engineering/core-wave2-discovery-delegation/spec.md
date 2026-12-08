# Core Wave 2: Autonomous Capability Discovery, Scoped Delegation, Charter Evolution & Configurable Executive

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Connector Design](../connector-design.md) · [Code Standards](../code-standards.md)

---

## 1. Intent & Architectural Decision Lenses

Wave 2 upgrades Sourdough Core from a hardened 24/7 kernel (Wave 1) into an **autonomously self-organizing, domain-agnostic company OS** where an Executive agent can discover attached capabilities, delegate least-privilege sandbox/test access safely, respond immediately when the Board edits `CHARTER.md` or connects a new app, and operate without hardcoded `"ceo"` identifiers—keeping SQLite at **19 tables unchanged**:

- **`REQ-CW2-01` (Self-Describing Connector SPI, `connector.view`, `connector.list(detail=true)`, `company.status` Profiles):** Enable Plane 2 agents to inspect non-secret `execution_profiles`, detailed connector capabilities (`actions`, `views`, `event_topics`, `permission_presets`, scrubbed `agent_guide <= 4 KiB`), and read-only connector views (`connector.view`, untrusted-framed `<= 24 KiB`, pause & env-policy enforced).
- **`REQ-CW2-02` (Scoped `is_self` ABAC & Safe Sandbox Delegation):** Add `SchedulerStore.get_timer(timer_id)` for O(1) lookup, wire `context_fn({"target_agent_id", "is_self"})` onto `timer.set` (including `mode="cancel"`), `subscription.set`, and `usage.report`, scope non-Executive founding policies to `is_self`, and allow `founding-ceo-policy` to delegate `connector.*` strictly within `env in ["sandbox", "test"]` (never `live`).
- **`REQ-CW2-03` (Board Direct File Write `PUT /v1/admin/repos/file` & Lifecycle Events):** Support optimistic-CAS direct file writes (`expected_blob_sha`) on `LocalGitRepoStore` (failing closed cleanly on non-local remote stores until PR workflow follow-up), return `blob_sha` on `GET /v1/admin/repos/file`, and emit `company.charter_updated` (from both direct Board writes and `PublishCoordinator` merges touching `CHARTER.md`) plus `connector.ready` / `connector.updated` events waking the active Executive.
- **`REQ-CW2-04` (Configurable `CompanyConfig.executive_agent_id`):** Remove all runtime hardcoded `"ceo"` routing dependencies across `company/` by reading `CompanyConfig.executive_agent_id` (default `"ceo"`) through a single cohesive resolver (`company/executive.py`).
- **`REQ-CW2-05` (Stigmergic Pull Claim & Founding Lifecycle Subscriptions):** Add atomic CAS `claim: bool = False` on `work.update` so specialists subscribing to `work.ready_unassigned` can race-free claim unassigned `open` work, and wire `company.charter_updated` + `connector.ready` subscriptions into `templates/founding/team.yaml`.

### Five-Lens Audit Summary
1. **Truth & Ownership:** `StateStore` remains sole authority for policies, timers, connectors, and work; `RepoStore` remains sole authority for `CHARTER.md` and `blob_sha`; `ConnectorService` owns all connector view/list/policy context resolution.
2. **Depth & Entanglement:** Cohesive helper extraction (`runtime/repos/direct_write.py`, `company/admin/repo_ops.py`, `company/executive.py`) preserves `<= 300 LOC` adapter caps and `<= 500 LOC` standard caps without shallow wrappers.
3. **Trust & Control Loop:** External `agent_guide` and `connector.view` payloads are scrubbed and framed `trust: "untrusted_external"`; `connector.view` enforces Operational Pause, `allow_live_connectors`, and `resource="connector:<name>"`; `is_self` ABAC is enforced at `ActionGateway`/`PolicyService` independently of callers; `expected_blob_sha` prevents lost Board edits.
4. **Failure, Bounds & Recovery:** `agent_guide` capped at `4 KiB`, `connector.view` framed at `<= 24 KiB`, direct repo writes capped at `256 KiB` with strict path traversal rejection (`..`, `.git/`, absolute paths).
5. **Independent Verification:** Every requirement maps to offline `$0` contract and boundary tests in `tests/unit/test_core_wave2_discovery_delegation.py` and `tests/contracts/`.

---

## 2. Authoritative Requirements

### 2.1 Self-Describing Connector SPI & Autonomous Discovery (`REQ-CW2-01`)
- `ConnectorCapabilities`, `ConnectorPresetManifest`, and `DeclarativePresetFile` MUST support additive `event_topics: tuple[str, ...]` (list in JSON) and `agent_guide: str` (capped at `<= 4096` bytes).
- `foundation/contracts/connector.py` MUST define `ConnectorCapabilityGuide` (`event_topics`, `agent_guide`) and optional `@runtime_checkable` `SelfDescribingConnectorAdapter(Protocol)` (`describe_capabilities(config) -> ConnectorCapabilityGuide`).
- `HttpWebhookConfig` and `McpConnectorConfig` MUST support optional `event_topics` and `agent_guide` (`max_length=4096`), exposed via `describe_capabilities()`.
- `connector.list` MUST accept optional `detail: bool = False`. When `detail=True`, each connector entry MUST include `actions`, `views`, `event_topics`, `permission_presets`, and scrubbed `agent_guide` (with `guide_trust: "untrusted_external"` when non-empty).
- `connector.view` MUST be exposed through `ConnectorService` / `ActionGateway` as a read-only (`mutating=False`) action taking `{connector_name, view_id, params?, refresh?}`:
  - `ActionGateway` MUST check `OperationalPause(connector_name=...)` for `connector.view`.
  - Policy authorization MUST evaluate `resource=f"connector:{rec.name}"` and `context={"env": rec.environment}`.
  - Response MUST be scrubbed and wrapped in `frame_untrusted_result(rec.name, ...)` (`<= 24 KiB`).
- `company.status` MUST return non-secret `execution_profiles` summaries (`adapter`, `provider`, `model`, `reasoning_effort`, `auth_mode`, `billing_mode`, `context_window_tokens` — NEVER `secret_ref`), `executive_agent_id`, and `allow_live_connectors`.
- `company/agents.py` error hints MUST reference `company.status` instead of nonexistent `config.get`.

### 2.2 Scoped `is_self` ABAC & Safe Sandbox Delegation (`REQ-CW2-02`)
- `SchedulerStore` MUST expose `get_timer(timer_id: str) -> TimerRecord | None`, implemented by `SqlSchedulerStore` and verified in `tests/contracts/test_state_store_contract.py`. `TimerScheduler.cancel_timer()` MUST use `get_timer()`.
- `timer.set`, `subscription.set`, and `usage.report` MUST define `context_fn` returning `{"target_agent_id": <id>, "is_self": <bool>}`:
  - `timer.set(mode="cancel", timer_id=...)` MUST resolve `target_agent_id` from `get_timer(timer_id)` (failing closed with `is_self=False` for unknown or other-agent timers).
  - `timer.set(mode="upsert")` and `subscription.set` MUST default empty `agent_id` to caller's `agent_id`.
  - `usage.report` MUST accept `agent_id="self"` (resolved to caller's `agent_id` in both `context_fn` and handler); omitting `agent_id` yields `is_self=False` (preserving org-wide reports for Board/Executive/Finance while denying non-self specialists).
- `templates/founding/team.yaml`:
  - `founding-ceo-policy` MUST allow `connector.*` with `condition: {"env": {"in": ["sandbox", "test"]}}` (keeping `env == "live"` strictly Board-gated) and `connector.list` unconditionally.
  - `specialist-contributor-policy` / `specialist-contributor-boundary` MUST allow `timer.list`, `subscription.list`, `timer.set` (`is_self`), `subscription.set` (`is_self`), and `usage.report` (`is_self`).
  - `independent-reviewer-policy` / `independent-reviewer-boundary` MUST allow `timer.list`, `subscription.list`, `timer.set` (`is_self`), `subscription.set` (`is_self`), and `connector.view` (`env in ["sandbox", "test"]`).

### 2.3 Board Direct Repo File Write & Lifecycle Events (`REQ-CW2-03`)
- `RepoStore` MUST add `get_blob_sha(path: str, *, ref: str = "main") -> str | None` and `write_file(path: str, content: bytes, *, expected_blob_sha: str | None, message: str, author_name: str, author_email: str, branch: str | None = None) -> RepoWriteResult`.
- `LocalGitRepoStore` MUST implement direct file writes cleanly via `runtime/repos/direct_write.py` (`<= 300 LOC`): reject unsafe paths (`..`, `.git/`, leading `/`, NUL) and payloads `> 256 KiB`, enforce CAS `expected_blob_sha` (raising `VersionConflictError` on mismatch), commit inside `repo_write_lock` with `SOURDOUGH_BYPASS_HOOK="1"`, and return `(commit_sha, blob_sha, size_bytes)`.
- `GitHubRepoStore.write_file()` MUST fail closed with `PreconditionFailedError` when configured with a remote GitHub repository (remote PR workflow deferred to follow-up), and delegate locally only if mirror-only.
- `GET /v1/admin/repos/file` MUST return additive `blob_sha`.
- `PUT /v1/admin/repos/file` MUST accept `{path, content, expected_blob_sha?, message?}` (Board-authenticated), persist the edit, append `audit_log` (`repo.file_write`), and if `path == "CHARTER.md"`, publish `company.charter_updated` targeting the active executive.
- `PublishCoordinator` MUST also emit `company.charter_updated` when merging a branch whose `changed_files` contains `CHARTER.md`.
- `CompanyAdminHandler` (`register_connector`, `sync_connector`) and `BoardRecoveryOps` (`patch_connector`) MUST emit `connector.ready` (when registered/auto-synced, pin-approved, or activated) and `connector.updated` (on config/env/status patch) targeting the active executive.

### 2.4 Configurable `executive_agent_id` (`REQ-CW2-04`)
- `CompanyConfig` MUST add `executive_agent_id: str = Field(default="ceo", json_schema_extra={"reload": "live"})` validated against `AGENT_ID_RE`.
- `src/sourdough/company/executive.py` MUST provide `resolve_executive_id(cfg)` and `resolve_active_executive(uow, cfg)`.
- All runtime hardcoded `"ceo"` routing sites (`dispatch_inputs.py`, `events/router.py`, `agents.py`, `handlers/governance.py`, `watchdog.py`, `collab/work_board.py`, `collab/work_events.py`, `collab/work_outcomes_ops.py`, `collab/work_transitions.py`, `collab/work_entries_ops.py`, `admin/bootstrap.py`) MUST route via `CompanyConfig.executive_agent_id` rather than literal `"ceo"`.

### 2.5 Stigmergic Pull Claim & Founding Subscriptions (`REQ-CW2-05`)
- `work.update` (`WorkUpdateArgs`) MUST accept additive `claim: bool = False`:
  - When `claim=True`, caller MUST be an agent (`agent:<id>`), item MUST be unassigned (`assignee_id is None`) and `status == "open"`; `work.update` atomically assigns `assignee_id = caller_agent_id` and transitions `status = "in_progress"` under `expected_version` CAS, raising `VersionConflictError` if already claimed or modified concurrently.
- `templates/founding/team.yaml` executive subscriptions MUST include `company.charter_updated` and `connector.ready`.

---

## 3. Verification & Acceptance Oracles

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-CW2-01` | `connector.list(detail=true)` returns actions, views, event_topics, presets & scrubbed untrusted `agent_guide`; `connector.view` returns framed view data, respects `OperationalPause`, `resource="connector:<name>"`, and denies `live` when `allow_live_connectors=False`; `company.status` returns non-secret `execution_profiles` without `secret_ref`. | `tests/unit/test_core_wave2_discovery_delegation.py` |
| `REQ-CW2-02` | `get_timer` passes `StateStore` contract; specialist with `is_self` policy CAN upsert/cancel own timer, upsert own subscription, and query own `usage.report(agent_id="self"|<id>)`, and is DENIED (`PolicyDeniedError`) cancelling peer's timer, mutating peer's subscription, or reading org-wide/peer usage; CEO can delegate `sandbox`/`test` connector grants and is DENIED delegating `live`. | `tests/contracts/test_state_store_contract.py`, `tests/unit/test_core_wave2_discovery_delegation.py` |
| `REQ-CW2-03` | `GET /v1/admin/repos/file` returns `blob_sha`; `PUT /v1/admin/repos/file` commits `CHARTER.md` with matching `expected_blob_sha`, rejects stale SHA with `409 Conflict`, rejects path traversal, emits `company.charter_updated` (both direct PUT and `company.publish` merge), and connector register/approve/patch emits `connector.ready`/`connector.updated`. | `tests/contracts/test_repo_store_contract.py`, `tests/unit/test_core_wave2_discovery_delegation.py` |
| `REQ-CW2-04` | Setting `company.executive_agent_id = "chief"` routes triage, escalation, loop-break, sync-conflict, watchdog health alerts, charter/connector events, and bootstrap kickoff to `"chief"` with zero dependence on an agent named `"ceo"`. | `tests/unit/test_core_wave2_discovery_delegation.py` |
| `REQ-CW2-05` | Two specialists racing `work.update(claim=True, expected_version=1)` on an unassigned `open` work result in exactly one `in_progress` claim and one `VersionConflictError`. | `tests/unit/test_core_wave2_discovery_delegation.py` |

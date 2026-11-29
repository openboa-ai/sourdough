# Flow Convergence: Legacy Gen-1 Tables, Modules, and Seam #6 Retirement

## Intent

Retire the first-generation (`Gen-1`) duty/assessment persistence tables, compatibility runtime modules, legacy CLI entry points, and `WorkDomainPolicy` (Seam #6) now that Wave 3A (`#203`) has closed all canonical Work Kernel peer-request parity gaps (`P1-1` through `P1-6`) and migrated `run-paper-window` onto canonical `_paper-window-worker`.

After this change, Sourdough operates exclusively on the canonical three-entity Work Kernel (`work_items`, `work_runs`, `work_responsibilities`, `work_conditions`, `work_peer_requests`, `work_decision`) with zero dual-sync paths and zero Gen-1 schema residue.

## Authority and Data Boundaries

1. **Single authoritative Core schema (`56` STRICT tables):**
   - Drop 8 Gen-1 Core tables from `storage/schema/v1/core/`:
     - `02_company_core.sql`: `duty`, `work_follow_up`, `duty_run`, `work_result_read`, `work_review_decision`.
     - `04_staffing_and_assessment.sql`: `assessment_source`, `assessment_read`, `assessment_publication`.
   - Move `founding_receipt` to `03_work_kernel.sql` directly after `work_items`, repointing `founding_receipt.due_work_id REFERENCES work_items(work_item_id)`.
   - Repoint all surviving staffing and onboarding foreign keys to canonical Work Kernel tables:
     - `staffing_assignment.duty_id REFERENCES work_items(work_item_id)`
     - `staffing_read.run_id REFERENCES work_runs(run_id)`
     - `hire_admission_run.run_id REFERENCES work_runs(run_id)`
     - `hire_onboarding.first_duty_id REFERENCES work_items(work_item_id)`
     - `onboarding_read.run_id REFERENCES work_runs(run_id)`
2. **Founding anchor isolation (`duty_kind = 'company.founding'`):**
   - `company.found()` seeds `founding_receipt.due_work_id` into `work_items` with `duty_kind = 'company.founding'`, `source_kind = 'company_founding'`, and `state = 'due'` via `runtime.kernel.items.seed_founding_work_item()`, preserving `work_items` table ownership inside `runtime/kernel/*`, `reopen()` due-work reporting, `work-timeline-v1` initial projections, and single `company.founded` audit event emission.
   - Operational dispatch (`runtime/engine.py:_claim_next`), dreaming precondition (`runtime/duties/dreaming.py`), company status (`runtime/duties/deps.py:read_company_status`), and Board agent projections (`ipc/projections/agents.py`) explicitly exclude unregistered `company.founding` anchor rows so fresh founders remain idle and dreaming/status projections are unaffected.
3. **Strict fencing preservation on `WorkRunClaim`:**
   - `duty_run.resolve_run()` defaults to `allow_inactive=False`, enforcing active `work_runs` lease fencing (`assert_run_fencing`) and `work_items.state == 'running'`.
   - `allow_inactive=True` is restricted to idempotent replay / historical outcome inspection in `staffing.py`, `onboarding.py`, and post-retirement authority checks; it verifies exact `(company_id, work_item_id, run_id, agent_id, fencing_token, grant_id)` identity and sets `is_current=False` whenever the run is not actively running, fenced, expired, or retired so every new mutation still fails closed on `authority.require_current(...)` and `authority.duty_state != 'running'`.
4. **Module and CLI surface retirement:**
   - Delete 11 Gen-1 modules: `work_peer_response.py`, `assessment_run.py`, `company_assessment.py`, `collaboration.py`, `legacy_duty.py`, `first_duty.py`, `abandoned_work.py`, `work.py`, `hiring_run.py`, `employee_process.py`, and `harness.py` (all canonical sandbox primitives live in `sandbox.py`).
   - Delete Gen-1 CLI subcommands from `cli.py`: `supervise-assessment`, `_assessment-worker`, `stage-assessment-source`, `operate-hiring`, and `employee-profile`.
   - Delete Seam #6 (`WorkDomainPolicy`, `MergedWorkPolicy`, `merge_work_policies`, `DomainPlugin.work_policy`, `TRADING_WORK_POLICY`, `allow_trading_review_transition`) and legacy dual-sync `reconcile_legacy_fenced_runs`.
   - Remove the 8 dropped tables and 11 deleted modules from `storage/ownership.py`.

## Allowed and Prohibited Behavior

- **Allowed:**
  - All staffing (`stage_staffing`, `claim_staffing`, `read_need`, `record_choice`, `admit_hire`, `submit_staffing_decision`, `read_staffing_outcome`) and onboarding (`pending_onboarding`, `provision_hire`, `claim_hired_first`, `read_first_duty`, `accept_first_duty`, `first_duty_accepted`) workflows execute natively on `work_items`, `work_runs`, and `WorkRunClaim`.
  - Enrolling a newly hired employee into a solo-founded project (`enroll_project_participant`) automatically activates the project's configured `peer_responders` (`responder_enabled=True` in `work_responsibilities`) while preserving explicit `peer_responders=()` opt-out policies.
  - All peer-request, handoff, shared-asset, project-review, retirement, and `work-timeline-v1` flows execute natively on `work_items`, `work_runs`, `work_conditions`, `work_peer_requests`, and `work_decision`.
- **Prohibited:**
  - Any SQL query referencing `duty`, `duty_run`, `work_follow_up`, `work_result_read`, `work_review_decision`, `assessment_source`, `assessment_read`, or `assessment_publication` in `src/sourdough/`.
  - Any import of the 11 retired modules or any reintroduction of `WorkDomainPolicy` / `DutyClaim`.
  - Any import cycle (0 top-level SCCs, 0 all-imports SCCs) or unauthorized cross-domain SQL table mutation.

## Lifecycle Failures and Compatibility

- **Crash recovery after staffing choice / onboarding acceptance / shared publication:** Fenced or expired `work_runs` release the agent slot via `claim_staffing(..., resume_interrupted=True)` / `claim_hired_first(..., resume=True)` / `reclaim_expired_runs()` without losing committed `staffing_choice`, `onboarding_acceptance`, or `shared_publication` records.
- **Retirement fencing:** `retire_agent()` revokes the agent's standing grant and calls `retire_agent_work()`, fencing active `work_runs`, cancelling queued/waiting runs and non-terminal `work_items`, and preserving committed shared publications for authorized project peers.
- **Timeline contract (`work-timeline-v1`):** Preserves its JSON keys (`duty_id`, `owner_id`, `state`, `due_at`, `run_id`, `decision`, `domains`, `contract_revision`, `revision`, `as_of_ns`) backed by `work_items`, `work_runs`, `work_conditions`, and `work_decision`.
- **Pre-release canonical `v1` schema:** Updated directly in place per `implementation-architecture.md`; `PRAGMA user_version` stays `1` and all Core tables remain `STRICT` with zero foreign-key violations.

## Requirement-Linked Acceptance Evidence

1. **Schema & Ownership Gate:** `tests/unit/test_founding.py`, `tests/unit/test_storage_schema.py`, `tests/unit/test_storage_ownership.py`, and `tests/unit/test_convergence_legacy_tables.py` prove exactly `56` STRICT Core tables, zero Gen-1 tables, clean `PRAGMA foreign_key_check`, and zero unauthorized SQL writes.
2. **AST & DAG Gate:** `tests/unit/test_convergence_legacy_tables.py` and `tests/unit/test_convergence_gates.py` prove all 11 Gen-1 modules, 5 legacy CLI subcommands, `DutyClaim`, `WorkDomainPolicy`, and `reconcile_legacy_fenced_runs` are absent, zero SQL references to dropped tables exist, and both top-level and all-imports graphs have `0` SCCs.
3. **Behavioral Parity Gate:** Full `tests/unit` suite plus `tests/flows/flow-agent-system`, `flow-06`, `flow-08`, `flow-10`, and `tests/flows/flow-convergence-legacy-tables/test_flow.py` (`ConnectedFlow.test_end_to_end`) pass deterministically (`$0` LLM spend).

# Flow Spec: Board Client Observability & Skill/Memory Governance UI (`flow-governance-observability-ui`)

## Intent

Expose existing backend Dreaming diagnostics, shared procedural skill governance (including
project-scoped skills and `skill.rollback`), and Board-authorized Desk memory snapshot rollback
(`desk.rollback_memory`) cleanly through Control Plane projections and `@openboa/yogurt` Board
Client UI views without leaking any private employee Desk filenames or content.

## Authority & Data Boundaries

- **Tier 0 (`foundation/desk_fs.py`):**
  - `list_memory_version_ids(desk_root, limit=10)` returns opaque version directory IDs from
    `.harness/versions/` newest-first (zero private memory filenames or file content).
  - `collect_memory_summary(desk_root)` extends non-sensitive aggregate telemetry with
    `completed_shifts_since_dream`, `last_version_id`, and `available_version_ids` (up to 5).
  - `rollback_memory_snapshot(desk_root, version_id, now_ns=...)` provides the shared journaled
    snapshot restore primitive (preserving `.harness/scope_manifest.json` members-only notes and
    append-only daily episodic logs, writing a `pre_rollback` backup snapshot, pruning snapshots to
    the retention limit, and updating `dream_state.json`). `agent/dreamer.py:desk_rollback_memory`
    delegates directly to this Tier 0 primitive.
- **Zone 2 (`company/`):**
  - `interactions.list_shared_skills_summary(conn, company_id)` returns company-wide and
    project-scoped shared skill governance summaries (`artifact_id`, `slug`, `title`, `scope_kind`,
    `channel_id`, `channel_name`, `revision`, `status`, `author_id`, `updated_at_ns`) for
    `build_org_projection`.
  - New Board-only core Gateway action `desk.rollback_memory` (`agent_id`, `version_id`, `reason`):
    - Rejects non-Board callers (`AuthorizationRefused` / `policy_denied`).
    - Rejects rollback while the target employee has an actively running shift (`ConflictRefused`).
    - Restores company-scoped curated memory outside SQLite `write_tx`, preserves members-only
      scoped notes, rebuilds the agent's sidecar FTS5 index, audits in `gateway_call`, and returns
      only non-sensitive counts (`restored_file_count`, `version_id`, `pre_rollback_version_id`).
  - Control Plane (`server.py`, `projections.py`) exposes `desk.rollback_memory` alongside
    `skill.rollback` in `_COMMAND_TO_GATEWAY_ACTION` and `supported_commands`, and attaches
    `shared_skills` to `org-v1`.
- **Board Client (`apps/client`):**
  - `DaemonDiagnosticsPanel.tsx` displays `last_dream_skip_reason` and
    `memory_finalizer_error_count` (with danger `Notice` when errors > 0).
  - `OrgReportsView.tsx` adds a `Shared Skills` tab with company/project scope badges, revision
    metadata, and inline `ControlledInlineConfirm` rollback calling `skill.rollback`.
  - `AgentDeskAuthoritySection.tsx` displays Dream shift progress, last Dream timestamp, available
    snapshot count, and Board-only inline `ControlledInlineConfirm` memory rollback calling
    `desk.rollback_memory`.
  - All UI uses `@openboa/yogurt` primitives only (zero custom modals, zero literal hex/rgb
    fallbacks, zero private Desk filenames/content).

## Allowed & Prohibited Behavior

- **Allowed:**
  - Board (`board_control`) inspects aggregate Dream diagnostics, views shared company/project skill
    status and revision, rolls back active skills with CAS `expected_revision` and reason, and
    rolls back an idle agent's curated memory snapshot with reason.
- **Prohibited:**
  - Any agent calling `desk.rollback_memory` (Board-only authority).
  - Rolling back an agent's Desk memory while that agent has a `running` shift.
  - Exposing private Desk filenames, private file content, or members-only notes in projections or
    command receipts.

## Acceptance Evidence

- Python unit suite (`tests/unit/test_governance_observability_ui.py`): verifies `shared_skills`
  projection with company + project scopes, `skill.rollback` over Control Plane, `desk.rollback_memory`
  Board-only authorization, running-shift conflict rejection, members-only note preservation, FTS5
  rebuild, zero private filename disclosure, and `ResidentHealth` Dream/finalizer diagnostics.
- Connected flow (`tests/flows/flow-governance-observability-ui/test_flow.py`): end-to-end
  `ResidentCompanyService` + `CompanyDaemon` UDS Control Plane verifying meta diagnostics,
  `org` `shared_skills` + `skill.rollback`, and `agent-detail` `available_version_ids` +
  `desk.rollback_memory`.
- Frontend suite (`apps/client`): `npm run typecheck`, `npm run build`, `npm test` (including new
  Vitest assertions for `DaemonDiagnosticsPanel`, `OrgReportsView` Shared Skills rollback, and
  `AgentDeskAuthoritySection` Memory Snapshot rollback).

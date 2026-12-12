-- Sourdough v2 Canonical Operational Schema: 17 STRICT SQLite 3.45+ Tables
-- Strictly acyclic foreign keys, fixed-width 27-char UTC timestamps,
-- append-only RAISE(ABORT) triggers, and monotonic isolation_scope triggers.

-- ============================================================================
-- 1. Sovereign Node Identity & Governance Tables (4)
-- ============================================================================

CREATE TABLE company (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    company_id TEXT NOT NULL UNIQUE CHECK (company_id GLOB 'cmp_*'),
    slug TEXT NOT NULL CHECK (
        length(slug) BETWEEN 1 AND 63
        AND slug NOT GLOB '*[^a-z0-9-]*'
        AND substr(slug, 1, 1) <> '-'
    ),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deleted')),
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    policy_json TEXT NOT NULL CHECK (json_valid(policy_json)),
    node_public_key_ed25519 TEXT NOT NULL CHECK (length(node_public_key_ed25519) > 0),
    owner_recovery_key_sha256 TEXT NOT NULL CHECK (length(owner_recovery_key_sha256) = 64),
    relay_url TEXT,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE members (
    member_id TEXT PRIMARY KEY CHECK (member_id GLOB 'mem_*'),
    display_name TEXT NOT NULL CHECK (length(trim(display_name)) > 0),
    role TEXT NOT NULL CHECK (role IN ('owner', 'operator', 'viewer')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    last_visited_at TEXT CHECK (last_visited_at IS NULL OR (length(last_visited_at) = 27 AND last_visited_at GLOB '????-??-??T??:??:??.??????Z')),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE member_devices (
    device_id TEXT PRIMARY KEY CHECK (device_id GLOB 'dev_*'),
    member_id TEXT NOT NULL REFERENCES members(member_id),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    kind TEXT NOT NULL CHECK (kind IN ('browser', 'mobile', 'desktop', 'cli', 'loopback')),
    public_key_ed25519 TEXT NOT NULL CHECK (length(public_key_ed25519) > 0),
    key_fingerprint_sha256 TEXT NOT NULL CHECK (length(key_fingerprint_sha256) = 64),
    step_up_capable INTEGER NOT NULL DEFAULT 0 CHECK (step_up_capable IN (0, 1)),
    step_up_credential_kind TEXT NOT NULL DEFAULT 'none' CHECK (
        step_up_credential_kind IN ('none', 'webauthn_uv', 'local_dev_key')
    ),
    step_up_credential_id TEXT,
    step_up_public_key_cose TEXT,
    step_up_sign_count INTEGER NOT NULL DEFAULT 0 CHECK (step_up_sign_count >= 0),
    last_used_at TEXT CHECK (last_used_at IS NULL OR (length(last_used_at) = 27 AND last_used_at GLOB '????-??-??T??:??:??.??????Z')),
    revoked_at TEXT CHECK (revoked_at IS NULL OR (length(revoked_at) = 27 AND revoked_at GLOB '????-??-??T??:??:??.??????Z')),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    CHECK (
        (
            step_up_capable = 0
            AND step_up_credential_kind = 'none'
            AND step_up_credential_id IS NULL
            AND step_up_public_key_cose IS NULL
        )
        OR (
            step_up_capable = 1
            AND step_up_credential_kind IN ('webauthn_uv', 'local_dev_key')
            AND step_up_public_key_cose IS NOT NULL
            AND (step_up_credential_kind <> 'webauthn_uv' OR step_up_credential_id IS NOT NULL)
        )
    )
) STRICT;

CREATE UNIQUE INDEX uq_member_devices_active_pubkey
    ON member_devices(public_key_ed25519) WHERE revoked_at IS NULL;
CREATE UNIQUE INDEX uq_member_devices_active_fp
    ON member_devices(key_fingerprint_sha256) WHERE revoked_at IS NULL;
CREATE UNIQUE INDEX uq_member_devices_active_stepup_cred
    ON member_devices(step_up_credential_id)
    WHERE step_up_credential_id IS NOT NULL AND revoked_at IS NULL;
CREATE INDEX idx_member_devices_member ON member_devices(member_id);

CREATE TABLE pairing_invites (
    invite_id TEXT PRIMARY KEY CHECK (invite_id GLOB 'inv_*'),
    target_member_id TEXT REFERENCES members(member_id),
    invited_role TEXT CHECK (invited_role IS NULL OR invited_role IN ('owner', 'operator', 'viewer')),
    invited_display_name TEXT,
    token_sha256 TEXT NOT NULL UNIQUE CHECK (length(token_sha256) = 64),
    created_by_member_id TEXT NOT NULL REFERENCES members(member_id),
    expires_at TEXT NOT NULL CHECK (length(expires_at) = 27 AND expires_at GLOB '????-??-??T??:??:??.??????Z'),
    consumed_at TEXT CHECK (consumed_at IS NULL OR (length(consumed_at) = 27 AND consumed_at GLOB '????-??-??T??:??:??.??????Z')),
    revoked_at TEXT CHECK (revoked_at IS NULL OR (length(revoked_at) = 27 AND revoked_at GLOB '????-??-??T??:??:??.??????Z')),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    CHECK (
        (target_member_id IS NOT NULL AND invited_role IS NULL AND invited_display_name IS NULL)
        OR (
            target_member_id IS NULL
            AND invited_role IS NOT NULL
            AND invited_display_name IS NOT NULL
            AND length(trim(invited_display_name)) > 0
        )
    )
) STRICT;

-- ============================================================================
-- 2. Company OS & Runtime Ledger Tables (13)
-- ============================================================================

CREATE TABLE agents (
    agent_id TEXT PRIMARY KEY CHECK (agent_id GLOB 'agt_*'),
    slug TEXT NOT NULL UNIQUE CHECK (
        length(slug) BETWEEN 1 AND 63
        AND slug NOT GLOB '*[^a-z0-9-]*'
        AND substr(slug, 1, 1) <> '-'
    ),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    role_summary TEXT NOT NULL DEFAULT '',
    model_preference TEXT NOT NULL CHECK (length(trim(model_preference)) > 0),
    sandbox_image TEXT,
    policy_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(policy_json)),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'retired')),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE connectors (
    connector_id TEXT PRIMARY KEY CHECK (connector_id GLOB 'con_*'),
    slug TEXT NOT NULL UNIQUE CHECK (
        length(slug) BETWEEN 1 AND 63
        AND slug NOT GLOB '*[^a-z0-9-]*'
        AND substr(slug, 1, 1) <> '-'
    ),
    kind TEXT NOT NULL CHECK (kind IN ('mcp', 'http', 'git', 'channel')),
    config_json TEXT NOT NULL CHECK (json_valid(config_json)),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE triggers (
    trigger_id TEXT PRIMARY KEY CHECK (trigger_id GLOB 'trg_*'),
    owner_agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    connector_id TEXT REFERENCES connectors(connector_id) ON DELETE SET NULL,
    priority_lane INTEGER NOT NULL DEFAULT 2 CHECK (priority_lane IN (1, 2, 3)),
    kind TEXT NOT NULL CHECK (kind IN ('cron', 'timer', 'event')),
    spec_json TEXT NOT NULL CHECK (json_valid(spec_json)),
    pace_limits_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(pace_limits_json)),
    fires_today INTEGER NOT NULL DEFAULT 0 CHECK (fires_today >= 0),
    fires_window_date TEXT CHECK (
        fires_window_date IS NULL
        OR (length(fires_window_date) = 10 AND fires_window_date GLOB '????-??-??')
    ),
    consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'fired', 'cancelled')),
    paused_reason TEXT,
    coalesced_since TEXT CHECK (coalesced_since IS NULL OR (length(coalesced_since) = 27 AND coalesced_since GLOB '????-??-??T??:??:??.??????Z')),
    next_fire_at TEXT CHECK (next_fire_at IS NULL OR (length(next_fire_at) = 27 AND next_fire_at GLOB '????-??-??T??:??:??.??????Z')),
    last_fired_at TEXT CHECK (last_fired_at IS NULL OR (length(last_fired_at) = 27 AND last_fired_at GLOB '????-??-??T??:??:??.??????Z')),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z'),
    CHECK (kind <> 'event' OR status = 'cancelled' OR connector_id IS NOT NULL)
) STRICT;

CREATE INDEX idx_triggers_next_fire
    ON triggers(next_fire_at) WHERE status = 'active' AND next_fire_at IS NOT NULL;
CREATE INDEX idx_triggers_owner ON triggers(owner_agent_id);

CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY CHECK (task_id GLOB 'tsk_*'),
    parent_task_id TEXT REFERENCES tasks(task_id),
    origin_task_id TEXT REFERENCES tasks(task_id),
    spinoff_depth INTEGER NOT NULL DEFAULT 0 CHECK (spinoff_depth >= 0 AND spinoff_depth <= 5),
    trigger_id TEXT REFERENCES triggers(trigger_id) ON DELETE SET NULL,
    depth INTEGER NOT NULL DEFAULT 0 CHECK (depth >= 0 AND depth <= 5),
    owner_agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    priority_lane INTEGER NOT NULL DEFAULT 2 CHECK (priority_lane IN (1, 2, 3)),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    description TEXT NOT NULL DEFAULT '',
    acceptance_criteria TEXT,
    review_branch TEXT,
    learning_context_json TEXT CHECK (
        learning_context_json IS NULL OR json_valid(learning_context_json)
    ),
    status TEXT NOT NULL DEFAULT 'open' CHECK (
        status IN ('open', 'running', 'blocked', 'waiting_human', 'done', 'cancelled')
    ),
    merge_rebase_attempts INTEGER NOT NULL DEFAULT 0 CHECK (merge_rebase_attempts >= 0),
    human_interventions_count INTEGER NOT NULL DEFAULT 0 CHECK (human_interventions_count >= 0),
    base_commit_sha TEXT,
    git_branch TEXT NOT NULL CHECK (git_branch GLOB 'task/*'),
    merge_receipt_json TEXT CHECK (
        merge_receipt_json IS NULL OR json_valid(merge_receipt_json)
    ),
    rollback_ref TEXT,
    reverted_at TEXT CHECK (reverted_at IS NULL OR (length(reverted_at) = 27 AND reverted_at GLOB '????-??-??T??:??:??.??????Z')),
    revert_commit_sha TEXT,
    revert_reason TEXT,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z'),
    completed_at TEXT CHECK (completed_at IS NULL OR (length(completed_at) = 27 AND completed_at GLOB '????-??-??T??:??:??.??????Z')),
    CHECK (parent_task_id IS NULL OR parent_task_id <> task_id),
    CHECK (origin_task_id IS NULL OR origin_task_id <> task_id),
    CHECK (status <> 'done' OR completed_at IS NOT NULL),
    CHECK (reverted_at IS NULL OR (rollback_ref IS NOT NULL AND revert_commit_sha IS NOT NULL))
) STRICT;

CREATE UNIQUE INDEX uq_active_trigger_task
    ON tasks(trigger_id) WHERE trigger_id IS NOT NULL AND status NOT IN ('done', 'cancelled');
CREATE INDEX idx_tasks_active_status
    ON tasks(status) WHERE status NOT IN ('done', 'cancelled');
CREATE INDEX idx_tasks_updated_at ON tasks(updated_at);
CREATE INDEX idx_tasks_reverted_at
    ON tasks(reverted_at) WHERE reverted_at IS NOT NULL;
CREATE INDEX idx_tasks_parent ON tasks(parent_task_id) WHERE parent_task_id IS NOT NULL;

CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY CHECK (session_id GLOB 'ses_*'),
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    parent_session_id TEXT REFERENCES sessions(session_id),
    priority_lane INTEGER NOT NULL DEFAULT 2 CHECK (priority_lane IN (1, 2, 3)),
    depth INTEGER NOT NULL DEFAULT 0 CHECK (depth >= 0 AND depth <= 5),
    isolation_scope TEXT NOT NULL DEFAULT 'standard' CHECK (
        isolation_scope IN ('standard', 'read_only', 'workspace_blind')
    ),
    fresh_context INTEGER NOT NULL DEFAULT 0 CHECK (fresh_context IN (0, 1)),
    model_override TEXT,
    limits_json TEXT CHECK (limits_json IS NULL OR json_valid(limits_json)),
    status TEXT NOT NULL DEFAULT 'queued' CHECK (
        status IN (
            'queued',
            'running',
            'waiting_proposal',
            'waiting_async',
            'completed',
            'failed',
            'cancelled'
        )
    ),
    wait_spec_json TEXT CHECK (wait_spec_json IS NULL OR json_valid(wait_spec_json)),
    wait_expires_at TEXT CHECK (wait_expires_at IS NULL OR (length(wait_expires_at) = 27 AND wait_expires_at GLOB '????-??-??T??:??:??.??????Z')),
    not_before_at TEXT CHECK (not_before_at IS NULL OR (length(not_before_at) = 27 AND not_before_at GLOB '????-??-??T??:??:??.??????Z')),
    sandbox_id TEXT,
    sandbox_created_at TEXT CHECK (sandbox_created_at IS NULL OR (length(sandbox_created_at) = 27 AND sandbox_created_at GLOB '????-??-??T??:??:??.??????Z')),
    lease_holder TEXT,
    lease_epoch INTEGER NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
    lease_expires_at TEXT CHECK (lease_expires_at IS NULL OR (length(lease_expires_at) = 27 AND lease_expires_at GLOB '????-??-??T??:??:??.??????Z')),
    last_event_seq INTEGER NOT NULL DEFAULT 0 CHECK (last_event_seq >= 0),
    turn_count INTEGER NOT NULL DEFAULT 0 CHECK (turn_count >= 0),
    active_duration_ms INTEGER NOT NULL DEFAULT 0 CHECK (active_duration_ms >= 0),
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost_micros INTEGER NOT NULL DEFAULT 0 CHECK (cost_micros >= 0),
    active_reservation_micros INTEGER NOT NULL DEFAULT 0 CHECK (active_reservation_micros >= 0),
    active_reservation_window_date TEXT CHECK (
        active_reservation_window_date IS NULL
        OR (
            length(active_reservation_window_date) = 10
            AND active_reservation_window_date GLOB '????-??-??'
        )
    ),
    active_reservation_call_id TEXT,
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z'),
    ended_at TEXT CHECK (ended_at IS NULL OR (length(ended_at) = 27 AND ended_at GLOB '????-??-??T??:??:??.??????Z')),
    CHECK (parent_session_id IS NULL OR parent_session_id <> session_id),
    CHECK (parent_session_id IS NULL OR isolation_scope IN ('read_only', 'workspace_blind'))
) STRICT;

CREATE UNIQUE INDEX uq_active_task_session
    ON sessions(task_id)
    WHERE parent_session_id IS NULL
      AND status IN ('queued', 'running', 'waiting_proposal', 'waiting_async');
CREATE INDEX idx_sessions_task ON sessions(task_id);
CREATE INDEX idx_sessions_queued_priority
    ON sessions(priority_lane, depth DESC, created_at) WHERE status = 'queued';
CREATE INDEX idx_sessions_running_lease
    ON sessions(lease_expires_at) WHERE status = 'running';
CREATE INDEX idx_sessions_wait_expires
    ON sessions(wait_expires_at) WHERE status = 'waiting_async' AND wait_expires_at IS NOT NULL;
CREATE INDEX idx_sessions_sandbox_created
    ON sessions(sandbox_created_at) WHERE sandbox_id IS NOT NULL;

CREATE TRIGGER trg_sessions_monotonic_isolation_insert
BEFORE INSERT ON sessions
FOR EACH ROW
WHEN NEW.parent_session_id IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'missing_parent_session')
    WHERE NOT EXISTS (
        SELECT 1 FROM sessions p WHERE p.session_id = NEW.parent_session_id
    );
    SELECT RAISE(ABORT, 'monotonic_isolation_scope_violation')
    WHERE EXISTS (
        SELECT 1 FROM sessions p
        WHERE p.session_id = NEW.parent_session_id
          AND (
              (p.isolation_scope = 'workspace_blind' AND NEW.isolation_scope <> 'workspace_blind')
              OR NEW.depth <> p.depth + 1
          )
    );
END;

CREATE TRIGGER trg_sessions_monotonic_isolation_update
BEFORE UPDATE OF isolation_scope, parent_session_id, depth ON sessions
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'immutable_session_isolation_fields');
END;

CREATE TABLE session_events (
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    event_seq INTEGER NOT NULL CHECK (event_seq >= 1),
    event_type TEXT NOT NULL CHECK (
        event_type IN (
            'turn_input',
            'llm_output',
            'tool_result',
            'compaction',
            'proposal_resolution',
            'merge_gate_receipt',
            'review_attestation',
            'skill_loaded',
            'finding',
            'system_notice'
        )
    ),
    provenance TEXT NOT NULL CHECK (
        provenance IN (
            'trusted_charter',
            'human_judgment',
            'internal_workspace',
            'untrusted_external'
        )
    ),
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    provider_opaque_json TEXT CHECK (
        provider_opaque_json IS NULL OR json_valid(provider_opaque_json)
    ),
    blob_ref TEXT,
    cost_micros INTEGER NOT NULL DEFAULT 0 CHECK (cost_micros >= 0),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    PRIMARY KEY (session_id, event_seq)
) STRICT;

CREATE INDEX idx_session_events_review_attestation
    ON session_events(
        json_extract(payload_json, '$.target_task_id'),
        json_extract(payload_json, '$.diff_digest_sha256')
    )
    WHERE event_type = 'review_attestation';
CREATE INDEX idx_session_events_human_steer
    ON session_events(created_at)
    WHERE event_type = 'turn_input' AND provenance = 'human_judgment';

CREATE TRIGGER trg_session_events_no_update
BEFORE UPDATE ON session_events
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'append_only_table');
END;

CREATE TRIGGER trg_session_events_no_delete
BEFORE DELETE ON session_events
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'append_only_table');
END;

CREATE TABLE proposals (
    proposal_id TEXT PRIMARY KEY CHECK (proposal_id GLOB 'prp_*'),
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    stop_kind TEXT NOT NULL CHECK (
        stop_kind IN (
            'financial_threshold',
            'authority_expansion',
            'irreversible_external',
            'unresolvable_deadlock'
        )
    ),
    action_kind TEXT NOT NULL CHECK (
        action_kind IN (
            'external_action',
            'gated_merge',
            'strategic_choice',
            'deadlock_reconcile',
            'deadlock_retry'
        )
    ),
    required_role TEXT NOT NULL CHECK (required_role IN ('owner', 'operator')),
    summary TEXT NOT NULL CHECK (length(trim(summary)) > 0),
    proposed_action_json TEXT NOT NULL CHECK (json_valid(proposed_action_json)),
    payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'approved', 'steered', 'rejected', 'reconciled', 'expired', 'cancelled')
    ),
    fulfillment_status TEXT NOT NULL DEFAULT 'not_applicable' CHECK (
        fulfillment_status IN ('not_applicable', 'pending', 'completed', 'failed', 'cancelled')
    ),
    fulfillment_lease_holder TEXT,
    fulfillment_lease_epoch INTEGER NOT NULL DEFAULT 0 CHECK (fulfillment_lease_epoch >= 0),
    fulfillment_lease_expires_at TEXT CHECK (
        fulfillment_lease_expires_at IS NULL
        OR (
            length(fulfillment_lease_expires_at) = 27
            AND fulfillment_lease_expires_at GLOB '????-??-??T??:??:??.??????Z'
        )
    ),
    fulfillment_error TEXT,
    resolution_note TEXT,
    resolved_by_member_id TEXT REFERENCES members(member_id),
    resolved_by_device_id TEXT REFERENCES member_devices(device_id),
    resolution_signed_envelope_json TEXT CHECK (
        resolution_signed_envelope_json IS NULL OR json_valid(resolution_signed_envelope_json)
    ),
    resolution_signature_ed25519 TEXT,
    expires_at TEXT NOT NULL CHECK (length(expires_at) = 27 AND expires_at GLOB '????-??-??T??:??:??.??????Z'),
    consumed_at TEXT CHECK (consumed_at IS NULL OR (length(consumed_at) = 27 AND consumed_at GLOB '????-??-??T??:??:??.??????Z')),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    resolved_at TEXT CHECK (resolved_at IS NULL OR (length(resolved_at) = 27 AND resolved_at GLOB '????-??-??T??:??:??.??????Z')),
    CHECK (
        (
            status = 'pending'
            AND consumed_at IS NULL
            AND resolved_at IS NULL
            AND resolved_by_member_id IS NULL
            AND resolved_by_device_id IS NULL
            AND resolution_signed_envelope_json IS NULL
            AND resolution_signature_ed25519 IS NULL
        )
        OR (
            status IN ('expired', 'cancelled')
            AND consumed_at IS NULL
            AND resolved_at IS NOT NULL
            AND resolved_by_member_id IS NULL
            AND resolved_by_device_id IS NULL
            AND resolution_signed_envelope_json IS NULL
            AND resolution_signature_ed25519 IS NULL
        )
        OR (
            status IN ('approved', 'steered', 'rejected', 'reconciled')
            AND consumed_at IS NOT NULL
            AND resolved_at IS NOT NULL
            AND resolved_by_member_id IS NOT NULL
            AND resolved_by_device_id IS NOT NULL
            AND resolution_signed_envelope_json IS NOT NULL
            AND resolution_signature_ed25519 IS NOT NULL
        )
    ),
    CHECK (
        fulfillment_status = 'not_applicable'
        OR (action_kind = 'gated_merge' AND status = 'approved')
    )
) STRICT;

CREATE INDEX idx_proposals_pending_expires
    ON proposals(expires_at) WHERE status = 'pending';
CREATE INDEX idx_proposals_pending_fulfillment
    ON proposals(created_at) WHERE status = 'approved' AND fulfillment_status = 'pending';
CREATE INDEX idx_proposals_resolved_at
    ON proposals(resolved_at) WHERE resolved_at IS NOT NULL;
CREATE INDEX idx_proposals_taste_precedents
    ON proposals(resolved_at DESC)
    WHERE status IN ('approved', 'steered', 'rejected')
      AND resolution_note IS NOT NULL
      AND resolution_note <> '';

CREATE TABLE external_actions (
    external_action_id TEXT PRIMARY KEY CHECK (external_action_id GLOB 'act_*'),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    proposal_id TEXT REFERENCES proposals(proposal_id),
    reconcile_proposal_id TEXT REFERENCES proposals(proposal_id),
    connector_id TEXT REFERENCES connectors(connector_id) ON DELETE SET NULL,
    lease_epoch INTEGER NOT NULL CHECK (lease_epoch >= 0),
    action_risk TEXT NOT NULL CHECK (
        action_risk IN ('read', 'internal_write', 'external_write', 'financial')
    ),
    idempotency_key TEXT NOT NULL UNIQUE,
    request_payload_json TEXT CHECK (
        request_payload_json IS NULL OR json_valid(request_payload_json)
    ),
    request_sha256 TEXT NOT NULL CHECK (length(request_sha256) = 64),
    window_date TEXT NOT NULL CHECK (
        length(window_date) = 10 AND window_date GLOB '????-??-??'
    ),
    amount_micros INTEGER,
    status TEXT NOT NULL CHECK (
        status IN ('held', 'executing', 'confirmed', 'failed', 'unknown', 'cancelled')
    ),
    upstream_ref TEXT,
    reconciled_at TEXT CHECK (reconciled_at IS NULL OR (length(reconciled_at) = 27 AND reconciled_at GLOB '????-??-??T??:??:??.??????Z')),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z'),
    CHECK (
        (
            action_risk = 'financial'
            AND (
                (status IN ('held', 'cancelled', 'failed') AND amount_micros IS NULL)
                OR (amount_micros IS NOT NULL AND amount_micros >= 0)
            )
        )
        OR (action_risk <> 'financial' AND amount_micros IS NULL)
    )
) STRICT;

CREATE INDEX idx_external_actions_active
    ON external_actions(status) WHERE status IN ('held', 'executing', 'unknown');
CREATE INDEX idx_external_actions_session ON external_actions(session_id);
CREATE INDEX idx_external_actions_window_date ON external_actions(window_date);
CREATE INDEX idx_external_actions_reconciled
    ON external_actions(reconciled_at) WHERE reconciled_at IS NOT NULL;

CREATE TABLE budget_windows (
    period_kind TEXT NOT NULL CHECK (period_kind IN ('daily', 'monthly')),
    window_date TEXT NOT NULL CHECK (
        length(window_date) = 10 AND window_date GLOB '????-??-??'
    ),
    scope_kind TEXT NOT NULL CHECK (
        scope_kind IN ('operating', 'autonomous_financial', 'approved_financial')
    ),
    scope_ref TEXT NOT NULL DEFAULT '',
    spent_micros INTEGER NOT NULL DEFAULT 0 CHECK (spent_micros >= 0),
    reserved_micros INTEGER NOT NULL DEFAULT 0 CHECK (reserved_micros >= 0),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z'),
    PRIMARY KEY (period_kind, window_date, scope_kind, scope_ref),
    CHECK (period_kind = 'daily' OR (scope_ref = '' AND scope_kind IN ('operating', 'autonomous_financial')))
) STRICT;

CREATE TABLE findings (
    finding_id TEXT PRIMARY KEY CHECK (finding_id GLOB 'fnd_*'),
    source_session_id TEXT REFERENCES sessions(session_id),
    source_task_id TEXT REFERENCES tasks(task_id),
    kind TEXT NOT NULL CHECK (kind IN ('opportunity', 'risk', 'assumption_challenge', 'anomaly')),
    dedupe_key TEXT,
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    summary TEXT NOT NULL CHECK (length(trim(summary)) > 0),
    evidence_refs_json TEXT NOT NULL CHECK (
        json_valid(evidence_refs_json)
        AND json_type(evidence_refs_json) = 'array'
        AND json_array_length(evidence_refs_json) > 0
    ),
    status TEXT NOT NULL DEFAULT 'open' CHECK (
        status IN ('open', 'acknowledged', 'promoted', 'dismissed')
    ),
    resolution_note TEXT,
    resolved_by_member_id TEXT REFERENCES members(member_id),
    promoted_task_id TEXT REFERENCES tasks(task_id),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z'),
    resolved_at TEXT CHECK (resolved_at IS NULL OR (length(resolved_at) = 27 AND resolved_at GLOB '????-??-??T??:??:??.??????Z')),
    CHECK ((status = 'open' AND resolved_at IS NULL) OR (status <> 'open' AND resolved_at IS NOT NULL)),
    CHECK (status <> 'promoted' OR promoted_task_id IS NOT NULL)
) STRICT;

CREATE UNIQUE INDEX uq_findings_open_dedupe
    ON findings(dedupe_key) WHERE status = 'open' AND dedupe_key IS NOT NULL;
CREATE INDEX idx_findings_updated_at ON findings(updated_at);

CREATE TABLE secrets (
    secret_id TEXT PRIMARY KEY CHECK (secret_id GLOB 'sec_*'),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    connector_id TEXT REFERENCES connectors(connector_id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'active', 'awaiting_rebind', 'revoked')
    ),
    store_ref TEXT,
    superseded_refs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(superseded_refs_json)),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    revoked_at TEXT CHECK (revoked_at IS NULL OR (length(revoked_at) = 27 AND revoked_at GLOB '????-??-??T??:??:??.??????Z')),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (length(updated_at) = 27 AND updated_at GLOB '????-??-??T??:??:??.??????Z'),
    CHECK (
        (status = 'active' AND store_ref IS NOT NULL AND revoked_at IS NULL)
        OR (status IN ('pending', 'awaiting_rebind') AND store_ref IS NULL AND revoked_at IS NULL)
        OR (status = 'revoked' AND revoked_at IS NOT NULL)
    )
) STRICT;

CREATE UNIQUE INDEX uq_secrets_active_name
    ON secrets(name) WHERE revoked_at IS NULL;

CREATE TABLE idempotency_keys (
    scope_kind TEXT NOT NULL CHECK (
        scope_kind IN (
            'api',
            'auth_nonce',
            'step_up_challenge',
            'webhook',
            'trigger',
            'spend',
            'alert'
        )
    ),
    dedupe_key TEXT NOT NULL,
    request_sha256 TEXT,
    response_status INTEGER,
    response_json TEXT CHECK (response_json IS NULL OR json_valid(response_json)),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z'),
    expires_at TEXT NOT NULL CHECK (length(expires_at) = 27 AND expires_at GLOB '????-??-??T??:??:??.??????Z'),
    PRIMARY KEY (scope_kind, dedupe_key)
) STRICT;

CREATE INDEX idx_idempotency_keys_expires ON idempotency_keys(expires_at);

CREATE TABLE audit_log (
    audit_id TEXT PRIMARY KEY CHECK (audit_id GLOB 'aud_*'),
    actor_type TEXT NOT NULL CHECK (actor_type IN ('member', 'agent', 'system')),
    actor_id TEXT NOT NULL,
    device_id TEXT,
    event_name TEXT NOT NULL CHECK (length(trim(event_name)) > 0),
    action_risk TEXT CHECK (
        action_risk IS NULL
        OR action_risk IN ('read', 'internal_write', 'external_write', 'financial')
    ),
    target_ref TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('allowed', 'denied', 'paused', 'succeeded', 'failed')),
    cost_micros INTEGER NOT NULL DEFAULT 0 CHECK (cost_micros >= 0),
    trace_id TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details_json)),
    created_at TEXT NOT NULL CHECK (length(created_at) = 27 AND created_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE INDEX idx_audit_log_created ON audit_log(created_at);
CREATE INDEX idx_audit_log_event_created ON audit_log(event_name, created_at);

CREATE TRIGGER trg_audit_log_no_update
BEFORE UPDATE ON audit_log
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'append_only_table');
END;

CREATE TRIGGER trg_audit_log_no_delete
BEFORE DELETE ON audit_log
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'append_only_table');
END;

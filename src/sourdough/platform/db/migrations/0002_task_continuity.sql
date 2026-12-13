CREATE TABLE trigger_inputs (
    input_id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_id TEXT REFERENCES triggers(trigger_id) ON DELETE SET NULL,
    source TEXT NOT NULL CHECK (
        length(source) BETWEEN 1 AND 63
        AND source NOT GLOB '*[^a-z0-9-]*'
        AND substr(source, 1, 1) <> '-'
    ),
    received_at TEXT NOT NULL CHECK (
        length(received_at) = 27
        AND substr(received_at, 1, 4) <> '0000'
        AND strftime('%Y-%m-%dT%H:%M:%S', substr(received_at, 1, 19), '+0 seconds')
            IS substr(received_at, 1, 19)
        AND substr(received_at, 20) GLOB '.[0-9][0-9][0-9][0-9][0-9][0-9]Z'
    ),
    body TEXT NOT NULL,
    delivered_task_id TEXT REFERENCES tasks(task_id),
    CHECK (trigger_id IS NOT NULL OR delivered_task_id IS NOT NULL)
) STRICT;

CREATE INDEX idx_trigger_inputs_pending
    ON trigger_inputs(trigger_id, input_id) WHERE delivered_task_id IS NULL;
CREATE INDEX idx_trigger_inputs_delivered
    ON trigger_inputs(delivered_task_id, input_id) WHERE delivered_task_id IS NOT NULL;

ALTER TABLE session_events ADD COLUMN input_kind TEXT CHECK (
    input_kind IS NULL
    OR input_kind IN ('direct', 'trigger_batch', 'carried_forward', 'assignment_edit')
);
ALTER TABLE session_events ADD COLUMN turn_start_event_seq INTEGER CHECK (
    turn_start_event_seq IS NULL OR turn_start_event_seq >= 0
);
ALTER TABLE session_events ADD COLUMN workspace_sha TEXT CHECK (
    workspace_sha IS NULL OR length(workspace_sha) = 40
);

CREATE TABLE session_exports (
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    tool_call_id TEXT NOT NULL CHECK (length(tool_call_id) > 0),
    event_seq INTEGER NOT NULL CHECK (event_seq >= 1),
    turn_start_event_seq INTEGER NOT NULL CHECK (turn_start_event_seq >= 0),
    workspace_path TEXT NOT NULL CHECK (length(workspace_path) > 0),
    blob_id TEXT NOT NULL CHECK (length(blob_id) > 0),
    input_commit_sha TEXT NOT NULL CHECK (length(input_commit_sha) = 40),
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) > 0),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    PRIMARY KEY (session_id, workspace_path)
) STRICT;

CREATE TABLE task_publications (
    task_id TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    tool_call_id TEXT NOT NULL CHECK (length(tool_call_id) > 0),
    receipt_event_seq INTEGER NOT NULL CHECK (receipt_event_seq >= 1),
    submitted_title TEXT NOT NULL CHECK (length(trim(submitted_title)) > 0),
    submitted_description TEXT NOT NULL DEFAULT '',
    submitted_priority_lane INTEGER NOT NULL CHECK (submitted_priority_lane IN (1, 2, 3)),
    state TEXT NOT NULL DEFAULT 'settling' CHECK (state IN ('settling', 'settled')),
    created_at TEXT NOT NULL CHECK (
        length(created_at) = 27
        AND substr(created_at, 1, 4) <> '0000'
        AND strftime('%Y-%m-%dT%H:%M:%S', substr(created_at, 1, 19), '+0 seconds')
            IS substr(created_at, 1, 19)
        AND substr(created_at, 20) GLOB '.[0-9][0-9][0-9][0-9][0-9][0-9]Z'
    )
) STRICT;

CREATE INDEX idx_task_publications_settling
    ON task_publications(session_id, tool_call_id)
    WHERE state = 'settling';

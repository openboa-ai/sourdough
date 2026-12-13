"""Canonical built-in Company OS `ToolRegistry` builder with scope allowlists and schemas."""

from __future__ import annotations

from typing import TYPE_CHECKING, get_args

from sourdough.company.tools.external import ExternalGatewayTool
from sourdough.company.tools.sandbox import SandboxExecTool
from sourdough.company.tools.sessions import (
    SessionCancelTool,
    SessionMessageTool,
    SessionSpawnChildTool,
    SessionWaitTool,
)
from sourdough.company.tools.tasks import (
    AgentListTool,
    FindingQueryTool,
    TaskCancelTool,
    TaskCompleteTool,
    TaskCreateTool,
    TaskInputReadTool,
    TaskQueryTool,
    WorkspaceAttestTool,
)
from sourdough.company.tools.triggers_and_memory import (
    FindingRecordTool,
    ProposalRequestTool,
    TraceQueryTool,
    TriggerCancelTool,
    TriggerListTool,
    TriggerScheduleTimerTool,
    TriggerUpdateTool,
)
from sourdough.company.tools.workspace import (
    BlobReadTool,
    WorkspaceAdoptExportTool,
    WorkspaceDiffTool,
    WorkspaceListTool,
    WorkspaceReadTool,
    WorkspaceSearchTool,
    WorkspaceSyncMainTool,
    WorkspaceWriteTool,
)
from sourdough.foundation.ports import Tool, ToolRegistry
from sourdough.foundation.types import TaskStatus

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.company.tools.base import CompanyToolDependencies
    from sourdough.foundation.types import IsolationScope, JsonObject, JsonValue

_STD: frozenset[IsolationScope] = frozenset({"standard"})
_STD_RO: frozenset[IsolationScope] = frozenset({"standard", "read_only"})
_ALL_SCOPES: frozenset[IsolationScope] = frozenset({"standard", "read_only", "workspace_blind"})
_BLIND: frozenset[IsolationScope] = frozenset({"workspace_blind"})
_STD_BLIND: frozenset[IsolationScope] = frozenset({"standard", "workspace_blind"})


def _tool_schema(
    properties: Mapping[str, JsonValue],
    required: Sequence[str] = (),
) -> JsonObject:
    schema: dict[str, JsonValue] = {
        "type": "object",
        "properties": dict(properties),
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    return schema


def _workspace_and_sandbox_tools(deps: CompanyToolDependencies) -> list[Tool]:
    return [
        WorkspaceListTool(
            name="workspace_list",
            description="List files in one Git snapshot. Defaults to the current task workspace.",
            input_schema=_tool_schema(
                {
                    "path": {"type": "string", "description": "Optional directory path prefix."},
                    "ref": {"type": "string", "description": "Optional Git ref or branch name."},
                }
            ),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=False,
            deps=deps,
        ),
        WorkspaceReadTool(
            name="workspace_read",
            description="Read UTF-8 content of a workspace file.",
            input_schema=_tool_schema(
                {
                    "path": {"type": "string", "description": "Repository-relative file path."},
                    "ref": {"type": "string", "description": "Optional Git ref or branch name."},
                },
                required=("path",),
            ),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=False,
            deps=deps,
        ),
        WorkspaceWriteTool(
            name="workspace_write",
            description="Write, edit, or delete a file on the current task branch.",
            input_schema=_tool_schema(
                {
                    "path": {"type": "string", "description": "Repository-relative file path."},
                    "content": {"type": "string", "description": "Full replacement file content."},
                    "edits": {
                        "type": "array",
                        "description": "Ordered exact search/replace edits.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "old_text": {"type": "string"},
                                "new_text": {"type": "string"},
                            },
                            "required": ["old_text", "new_text"],
                        },
                    },
                    "delete": {"type": "boolean", "description": "Set true to delete the file."},
                    "message": {"type": "string", "description": "Commit message summary."},
                },
                required=("path",),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
        WorkspaceAdoptExportTool(
            name="workspace_adopt_export",
            description=(
                "Adopt one verified /workspace/ file exported by a direct read_only child "
                "from session_wait into the current task branch if unchanged since its snapshot."
            ),
            input_schema=_tool_schema(
                {
                    "path": {"type": "string", "description": "Original exported workspace path."},
                    "session_id": {"type": "string", "description": "Direct child session ID."},
                    "blob_id": {"type": "string", "description": "Exported blob ID."},
                    "message": {"type": "string", "description": "Optional commit message."},
                },
                required=("path", "session_id", "blob_id"),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
        WorkspaceSyncMainTool(
            name="workspace_sync_main",
            description=(
                "Merge published main into the owning task's private draft without publishing, "
                "and discard any stale warm sandbox."
            ),
            input_schema=_tool_schema({}),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
        WorkspaceDiffTool(
            name="workspace_diff",
            description=(
                "Compare Git revisions. Defaults to the task draft or assigned review target "
                "against main. Use diff_digest_sha256 for peer review."
            ),
            input_schema=_tool_schema(
                {
                    "base_ref": {"type": "string", "description": "Base ref (default 'main')."},
                    "head_ref": {
                        "type": "string",
                        "description": "Head ref (default task branch).",
                    },
                }
            ),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=False,
            deps=deps,
        ),
        WorkspaceSearchTool(
            name="workspace_search",
            description=(
                "Search files in one Git snapshot by ranked or exact match. "
                "Published versions from other tasks are indexed by task_query."
            ),
            input_schema=_tool_schema(
                {
                    "query": {"type": "string", "description": "Search query string."},
                    "ref": {"type": "string", "description": "Optional Git ref."},
                    "path_prefix": {"type": "string", "description": "Optional path prefix."},
                    "mode": {"type": "string", "enum": ["ranked", "exact"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                required=("query",),
            ),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=False,
            deps=deps,
        ),
        SandboxExecTool(
            name="sandbox_exec",
            description=(
                "Run an air-gapped command. By default edits on a writable task update the "
                "draft even on nonzero exit. To test published main or an explicit commit "
                "without keeping edits, pass ref. workspace and input_commit_sha identify the "
                "Git source."
            ),
            input_schema=_tool_schema(
                {
                    "argv": {
                        "type": "array",
                        "description": "Executable and argument vector.",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Working directory (default /workspace).",
                    },
                    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 900},
                    "ref": {
                        "type": "string",
                        "pattern": "^(main|[0-9a-f]{40})$",
                        "description": (
                            "Run a disposable copy from published 'main' or a full commit SHA, "
                            "replacing the warm sandbox. Edits are discarded on exit. Omit ref "
                            "for cumulative draft edits. Owner only."
                        ),
                    },
                    "input_blob_ids": {
                        "type": "array",
                        "description": "Optional blob IDs mounted read-only under /blobs.",
                        "items": {"type": "string"},
                    },
                    "export_paths": {
                        "type": "array",
                        "description": (
                            "Export /workspace or /tmp files as blobs. A child returns files "
                            "to its parent by listing their full /workspace/ paths here."
                        ),
                        "items": {"type": "string"},
                    },
                },
                required=("argv",),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=True,
            deps=deps,
        ),
        BlobReadTool(
            name="blob_read",
            description="Read bounded offset slice of a company-scoped blob artifact.",
            input_schema=_tool_schema(
                {
                    "blob_id": {"type": "string", "description": "Target blob identifier."},
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Byte offset to start reading from (default 0).",
                    },
                    "max_bytes": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 32768,
                        "description": "Maximum bytes to return in this slice (default 16384).",
                    },
                },
                required=("blob_id",),
            ),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_ALL_SCOPES,
            stateful=False,
            deps=deps,
        ),
    ]


def _external_gateway_tools(deps: CompanyToolDependencies) -> list[Tool]:
    return [
        ExternalGatewayTool(
            name="web_search",
            description="Open-web search (strictly restricted to workspace_blind sessions).",
            input_schema=_tool_schema(
                {"query": {"type": "string", "description": "Web search query."}},
                required=("query",),
            ),
            action_risk="read",
            provenance_output="untrusted_external",
            allowed_scopes=_BLIND,
            stateful=False,
            deps=deps,
        ),
        ExternalGatewayTool(
            name="web_fetch",
            description="Fetch a public HTTPS URL via the SSRF-pinned Gateway.",
            input_schema=_tool_schema(
                {"url": {"type": "string", "description": "Target HTTPS URL."}},
                required=("url",),
            ),
            action_risk="read",
            provenance_output="untrusted_external",
            allowed_scopes=_STD_BLIND,
            stateful=False,
            deps=deps,
        ),
        ExternalGatewayTool(
            name="connector_call",
            description="Invoke a registered external Connector through the Zero-Trust Gateway.",
            input_schema=_tool_schema(
                {
                    "connector_slug": {
                        "type": "string",
                        "description": "Registered connector slug.",
                    },
                    "action_name": {
                        "type": "string",
                        "description": "Connector action or MCP tool.",
                    },
                    "method": {"type": "string", "description": "HTTP verb for HTTP connectors."},
                    "path": {"type": "string", "description": "Relative endpoint path suffix."},
                    "url": {"type": "string", "description": "Optional connector-scoped URL."},
                    "body": {"type": "object", "description": "Optional JSON HTTP request body."},
                    "arguments": {
                        "type": "object",
                        "description": "JSON tool arguments forwarded directly to MCP tools.",
                    },
                    "amount_micros": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Financial amount in USD micro-units for financial actions.",
                    },
                    "event_kind": {
                        "type": "string",
                        "description": "Notification kind for channel.",
                    },
                },
                required=("connector_slug",),
            ),
            action_risk="external_write",
            provenance_output="untrusted_external",
            allowed_scopes=_STD_BLIND,
            stateful=True,
            deps=deps,
        ),
        ExternalGatewayTool(
            name="tool_search",
            description="Discover registered external Connectors available to this scope.",
            input_schema=_tool_schema(
                {"query": {"type": "string", "description": "Optional filter keyword."}}
            ),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_BLIND,
            stateful=False,
            deps=deps,
        ),
    ]


def _task_and_session_tools(deps: CompanyToolDependencies) -> list[Tool]:
    no_args: JsonObject = _tool_schema({})
    return [
        AgentListTool(
            name="agent_list",
            description="List persistent agents in this company.",
            input_schema=no_args,
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=False,
            deps=deps,
        ),
        TaskCreateTool(
            name="task_create",
            description=(
                "Assign work to yourself or a peer from agent_list via owner_agent_id. "
                "Create a dependent child task or an independent follow-up (spinoff=true)."
            ),
            input_schema=_tool_schema(
                {
                    "title": {"type": "string", "description": "Concise task title."},
                    "description": {"type": "string", "description": "Task goal and context."},
                    "acceptance_criteria": {"type": "string"},
                    "owner_agent_id": {"type": "string", "description": "Assigned agent ID."},
                    "review_branch": {"type": "string"},
                    "spinoff": {"type": "boolean"},
                },
                required=("title", "acceptance_criteria"),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
        TaskQueryTool(
            name="task_query",
            description=(
                "List current work and owners or inspect one task_id with its recorded receipt. "
                "Find completed work with status='done', then pass task_id for its receipt. "
                "Read artifact_refs with workspace_read(ref=artifact_commit_sha) or blob_read. "
                "For undeclared files at merge_receipt.commit_sha C, inspect that task alone "
                "with workspace_diff(base_ref=C^1, head_ref=C) and workspace_read(ref=C). "
                "Reverted or incomplete receipts are historical."
            ),
            input_schema=_tool_schema(
                {
                    "task_id": {"type": "string", "description": "Optional task ID to fetch."},
                    "status": {
                        "type": "string",
                        "enum": list(get_args(TaskStatus.__value__)),
                        "description": "Filter by task status.",
                    },
                    "owner_agent_id": {"type": "string"},
                    "parent_task_id": {"type": "string"},
                    "cursor": {
                        "type": "string",
                        "description": "Previous next_cursor, with the same filters.",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                }
            ),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=False,
            deps=deps,
        ),
        TaskInputReadTool(
            name="task_input_read",
            description=(
                "Read previously delivered incoming trigger records for the current top-level "
                "task. Start at after=0 or pass next_cursor fields (after, offset) to continue."
            ),
            input_schema=_tool_schema(
                {
                    "after": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Read incoming record after this delivered input ID.",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Optional character offset inside the current record.",
                    },
                },
                required=("after",),
            ),
            action_risk="read",
            provenance_output="untrusted_external",
            allowed_scopes=_STD,
            stateful=False,
            deps=deps,
        ),
        TaskCompleteTool(
            name="task_complete",
            description=(
                "Submit the current task branch, including the last experiment's edits. "
                "A summary cannot select an earlier version. All dependent tasks must be "
                "done or cancelled. A blocked child still prevents completion."
            ),
            input_schema=_tool_schema(
                {
                    "summary": {
                        "type": "string",
                        "description": "Summary. Share deliverables in artifact_refs.",
                    },
                    "expected_head_commit_sha": {
                        "type": "string",
                        "pattern": "^[0-9a-f]{40}$",
                        "description": (
                            "On writable tasks, submit only the draft at head_commit_sha from "
                            "workspace_diff or a write. Omit for peer review tasks."
                        ),
                    },
                    "artifact_refs": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "title": {"type": "string", "minLength": 1, "maxLength": 256},
                                "kind": {"type": "string", "minLength": 1, "maxLength": 64},
                                "path": {"type": "string", "minLength": 1},
                                "blob_id": {"type": "string", "minLength": 1},
                            },
                            "required": ["title", "kind"],
                        },
                        "description": (
                            "Optional deliverables for other agents. Give a title, kind and either "
                            "a file path in this task or a durable company artifact blob_id."
                        ),
                    },
                },
                required=("summary",),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
        TaskCancelTool(
            name="task_cancel",
            description="Cancel a delegated child task.",
            input_schema=_tool_schema(
                {"task_id": {"type": "string", "description": "Child task ID to cancel."}},
                required=("task_id",),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
        WorkspaceAttestTool(
            name="workspace_attest",
            description="Record a non-author peer review attestation for an exact diff digest.",
            input_schema=_tool_schema(
                {
                    "target_task_id": {"type": "string"},
                    "reviewed_diff_digest_sha256": {"type": "string"},
                    "outcome": {"type": "string", "enum": ["approved", "rejected"]},
                    "summary": {"type": "string"},
                },
                required=("target_task_id", "reviewed_diff_digest_sha256", "outcome"),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=True,
            deps=deps,
        ),
        SessionSpawnChildTool(
            name="session_spawn_child",
            description=(
                "Run a subtask in isolation. A read_only child can draft files privately "
                "and return workspace exports via session_wait. workspace_blind cannot see files."
            ),
            input_schema=_tool_schema(
                {
                    "isolation_scope": {
                        "type": "string",
                        "enum": ["read_only", "workspace_blind"],
                    },
                    "prompt": {"type": "string", "description": "Initial child task prompt."},
                    "fresh_context": {"type": "boolean"},
                    "model_override": {"type": "string"},
                    "max_turns": {"type": "integer", "minimum": 1},
                    "max_cost_micros": {"type": "integer", "minimum": 1},
                    "output_schema": {"type": "object"},
                },
                required=("prompt",),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_ALL_SCOPES,
            stateful=True,
            deps=deps,
        ),
        SessionMessageTool(
            name="session_message",
            description="Send a follow-up message to a direct child session.",
            input_schema=_tool_schema(
                {
                    "child_session_id": {"type": "string"},
                    "message": {"type": "string"},
                },
                required=("child_session_id", "message"),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_ALL_SCOPES,
            stateful=True,
            deps=deps,
        ),
        SessionWaitTool(
            name="session_wait",
            description=(
                "Park at $0 until ready. Inspect child exports via blob_read and adopt "
                "with workspace_adopt_export. A failed child may leave partial drafts. "
                "A blocked child task "
                "satisfies its wait condition even though its work is unfinished."
            ),
            input_schema=_tool_schema(
                {
                    "child_session_ids": {"type": "array", "items": {"type": "string"}},
                    "child_task_ids": {"type": "array", "items": {"type": "string"}},
                    "until_at": {"type": "string", "description": "ISO-8601 UTC wake timestamp."},
                    "mode": {"type": "string", "enum": ["all", "any"]},
                }
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_ALL_SCOPES,
            stateful=True,
            deps=deps,
        ),
        SessionCancelTool(
            name="session_cancel",
            description="Cancel a direct child session.",
            input_schema=_tool_schema(
                {"child_session_id": {"type": "string"}},
                required=("child_session_id",),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
    ]


def _trigger_and_memory_tools(deps: CompanyToolDependencies) -> list[Tool]:
    return [
        TriggerScheduleTimerTool(
            name="trigger_schedule_timer",
            description="Schedule a one-shot future timer trigger.",
            input_schema=_tool_schema(
                {
                    "fire_at": {"type": "string", "description": "ISO-8601 UTC fire timestamp."},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                },
                required=("fire_at",),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
        TriggerListTool(
            name="trigger_list",
            description="List triggers owned by the acting agent.",
            input_schema=_tool_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 200}}),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=False,
            deps=deps,
        ),
        TriggerUpdateTool(
            name="trigger_update",
            description="Tune pace limits on the acting agent's P3 continual learning trigger.",
            input_schema=_tool_schema(
                {
                    "trigger_id": {"type": "string"},
                    "pace_limits": {"type": "object"},
                },
                required=("trigger_id",),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
        TriggerCancelTool(
            name="trigger_cancel",
            description="Cancel an owned one-shot timer trigger.",
            input_schema=_tool_schema(
                {"trigger_id": {"type": "string"}},
                required=("trigger_id",),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
        TraceQueryTool(
            name="trace_query",
            description="Query paginated verified outcomes and precedents in a UTC window.",
            input_schema=_tool_schema(
                {
                    "since": {"type": "string", "description": "ISO-8601 UTC start bound."},
                    "until": {"type": "string", "description": "ISO-8601 UTC end bound."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    "kind": {
                        "type": "string",
                        "description": "Optional source, finding kind, or proposal stop_kind.",
                    },
                    "has_resolution_note": {
                        "type": "boolean",
                        "description": "Filter proposals/findings by presence of resolution_note.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Case-insensitive substring precedent filter.",
                    },
                    "tasks_after": {
                        "type": "string",
                        "description": "Opaque cursor returned by next_tasks_after.",
                    },
                    "proposals_after": {
                        "type": "string",
                        "description": "Opaque cursor returned by next_proposals_after.",
                    },
                    "external_actions_after": {
                        "type": "string",
                        "description": "Opaque cursor returned by next_external_actions_after.",
                    },
                    "findings_after": {
                        "type": "string",
                        "description": "Opaque cursor returned by next_findings_after.",
                    },
                    "steering_after": {
                        "type": "string",
                        "description": "Opaque cursor returned by next_steering_after.",
                    },
                }
            ),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=True,
            deps=deps,
        ),
        FindingQueryTool(
            name="finding_query",
            description=(
                "List bounded open company findings for shared work awareness. "
                "Pass next_cursor back as cursor to paginate. Owner only."
            ),
            input_schema=_tool_schema(
                {
                    "cursor": {
                        "type": "string",
                        "description": "Previous next_cursor for finding pagination.",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                }
            ),
            action_risk="read",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=False,
            deps=deps,
        ),
        FindingRecordTool(
            name="finding_record",
            description=(
                "Record an evidence-backed Finding for company awareness. "
                "It stays open without assigning work. task_create can assign work separately."
            ),
            input_schema=_tool_schema(
                {
                    "kind": {
                        "type": "string",
                        "enum": ["opportunity", "risk", "assumption_challenge", "anomaly"],
                    },
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "evidence_refs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                },
                required=("title", "summary", "evidence_refs"),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD_RO,
            stateful=True,
            deps=deps,
        ),
        ProposalRequestTool(
            name="proposal_request",
            description="Request a strategic human decision Proposal.",
            input_schema=_tool_schema(
                {
                    "fork_kind": {
                        "type": "string",
                        "enum": ["charter_conflict", "irreversible_commitment"],
                    },
                    "summary": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}, "minItems": 2},
                    "recommended_option": {"type": "string"},
                    "evidence_refs": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                },
                required=(
                    "fork_kind",
                    "summary",
                    "options",
                    "recommended_option",
                    "evidence_refs",
                ),
            ),
            action_risk="internal_write",
            provenance_output="internal_workspace",
            allowed_scopes=_STD,
            stateful=True,
            deps=deps,
        ),
    ]


def build_company_tool_registry(deps: CompanyToolDependencies) -> ToolRegistry:
    """Assemble the canonical built-in ToolRegistry enforcing exact `isolation_scope` allowlists."""
    tools_list: list[Tool] = [
        *_workspace_and_sandbox_tools(deps),
        *_external_gateway_tools(deps),
        *_task_and_session_tools(deps),
        *_trigger_and_memory_tools(deps),
    ]
    return ToolRegistry({t.name: t for t in tools_list})

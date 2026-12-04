"""Canonical machine-readable JSON Schemas for all 25 Core OS ActionDescriptors (ADR-23/41)."""

from __future__ import annotations

from typing import Any

_STR: dict[str, Any] = {"type": "string"}
_INT: dict[str, Any] = {"type": "integer"}
_BOOL: dict[str, Any] = {"type": "boolean"}
_STR_ARR: dict[str, Any] = {"type": "array", "items": {"type": "string"}}
_WORK_STATUS_ENUM = [
    "triage",
    "open",
    "blocked",
    "in_progress",
    "needs_input",
    "in_review",
    "done",
    "cancelled",
]

ACTION_SCHEMAS: dict[str, dict[str, Any]] = {
    "work.list": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["initiative", "work"]},
            "status": {"type": "string", "enum": _WORK_STATUS_ENUM},
            "outcome_status": {
                "type": "string",
                "enum": ["none", "pending", "exceeded", "met", "missed", "mixed"],
            },
            "parent_id": _STR,
            "assignee_id": _STR,
            "reviewer_id": _STR,
            "priority_max": _INT,
            "concise": _BOOL,
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "work.get": {
        "type": "object",
        "required": ["work_id"],
        "properties": {
            "work_id": {**_STR, "description": "Work item ID (e.g. wrk_...)."},
            "entries_limit": _INT,
            "after_entry_id": _INT,
        },
    },
    "work.create": {
        "type": "object",
        "required": ["title"],
        "properties": {
            "title": {**_STR, "description": "Concise deliverable or initiative title."},
            "kind": {"type": "string", "enum": ["initiative", "work"]},
            "status": {"type": "string", "enum": ["open", "triage"]},
            "description": {**_STR, "description": "Detailed scope and acceptance criteria."},
            "parent_id": {**_STR, "description": "Parent initiative/work ID (max depth 3)."},
            "assignee_id": {**_STR, "description": "Assigned employee agent_id (triggers wake)."},
            "reviewer_id": {
                **_STR,
                "description": "Independent reviewer agent_id or board:owner for SoD.",
            },
            "priority": {**_INT, "description": "0 (urgent) .. 4 (low); default 2."},
            "expected_outcome": {
                **_STR,
                "description": "Falsifiable target outcome & kill criteria declared upfront.",
            },
            "outcome_review_at_ns": {
                **_INT,
                "description": "Optional timestamp (ns) to auto-schedule post-done outcome review.",
            },
            "blocked_by": {**_STR_ARR, "description": "Prerequisite work_ids (blocks DAG)."},
            "follows_up": {**_STR_ARR, "description": "Prior work_ids this work follows up on."},
            "relates_to": {**_STR_ARR, "description": "Non-blocking cross-referenced work_ids."},
            "links": {**_STR_ARR, "description": "Related branch names, file paths, or refs."},
            "due_at_ns": _INT,
            "idempotency_key": _STR,
        },
    },
    "work.update": {
        "type": "object",
        "required": ["work_id", "expected_version"],
        "properties": {
            "work_id": {**_STR, "description": "Target work item ID."},
            "expected_version": {**_INT, "description": "Current version for CAS safety."},
            "claim": {**_BOOL, "description": "Claim and set status='in_progress'."},
            "status": {"type": "string", "enum": _WORK_STATUS_ENUM},
            "title": _STR,
            "description": _STR,
            "priority": _INT,
            "assignee_id": _STR,
            "reviewer_id": _STR,
            "parent_id": _STR,
            "expected_outcome": _STR,
            "outcome_review_at_ns": _INT,
            "due_at_ns": _INT,
            "links": {
                **_STR_ARR,
                "description": "Full links array (include 'work/<agent>/<slug>' for in_review).",
            },
            "add_blocked_by": _STR_ARR,
            "remove_blocked_by": _STR_ARR,
            "add_follows_up": _STR_ARR,
            "add_relates_to": _STR_ARR,
            "override_blockers": _BOOL,
            "review_feedback": {
                **_STR,
                "description": "Plain-language critique when returning in_review -> in_progress.",
            },
        },
    },
    "work.comment": {
        "type": "object",
        "required": ["work_id", "body"],
        "properties": {
            "work_id": {**_STR, "description": "Target work_id owning this thread."},
            "body": {**_STR, "description": "Markdown remark, question, or status update."},
            "kind": {
                "type": "string",
                "enum": ["comment", "elicitation", "status_update", "verification"],
            },
            "reply_to_entry_id": {
                **_INT,
                "description": "Root entry_id for 1-level reply (resolves open elicitation).",
            },
            "target_id": {
                **_STR,
                "description": "Required for kind='elicitation' (agent_id or 'board:owner').",
            },
            "await_input": {
                **_BOOL,
                "description": "For elicitation: pause in_progress -> needs_input (default true).",
            },
            "question_schema": {"type": "object"},
            "health": {"type": "string", "enum": ["on_track", "at_risk", "off_track"]},
            "audience": {"type": "string", "enum": ["board", "internal"]},
            "verification": {"type": "object"},
            "mentions": _STR_ARR,
            "links": _STR_ARR,
            "idempotency_key": _STR,
        },
    },
    "work.record_outcome": {
        "type": "object",
        "required": ["work_id", "verdict", "summary"],
        "properties": {
            "work_id": {**_STR, "description": "Completed or cancelled work_id to evaluate."},
            "verdict": {"type": "string", "enum": ["exceeded", "met", "missed", "mixed"]},
            "summary": {**_STR, "description": "Concise 1-2 sentence observed business outcome."},
            "details": {**_STR, "description": "Optional retrospective or root-cause analysis."},
            "attribution": {
                "type": "string",
                "enum": ["skill", "variance", "process_gap", "external_shock"],
            },
            "metrics": {"type": "object"},
            "links": _STR_ARR,
            "mentions": _STR_ARR,
            "follow_ups": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["title"],
                    "properties": {
                        "title": _STR,
                        "description": _STR,
                        "priority": _INT,
                        "assignee_id": _STR,
                        "reviewer_id": _STR,
                        "expected_outcome": _STR,
                    },
                },
            },
            "idempotency_key": _STR,
        },
    },
    "timer.list": {
        "type": "object",
        "properties": {
            "agent_id": _STR,
            "status": {"type": "string", "enum": ["active", "done", "cancelled"]},
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "timer.set": {
        "type": "object",
        "required": ["mode"],
        "properties": {
            "mode": {"type": "string", "enum": ["create", "cancel"]},
            "agent_id": _STR,
            "label": _STR,
            "kind": {"type": "string", "enum": ["once", "recurring"]},
            "cron_expr": _STR,
            "interval_seconds": _INT,
            "due_at_ns": _INT,
            "timezone": _STR,
            "payload": {"type": "object"},
            "timer_id": {**_STR, "description": "Required when mode='cancel'."},
        },
    },
    "subscription.list": {
        "type": "object",
        "properties": {
            "agent_id": _STR,
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "subscription.set": {
        "type": "object",
        "required": ["mode", "label"],
        "properties": {
            "mode": {"type": "string", "enum": ["upsert", "delete"]},
            "label": _STR,
            "agent_id": _STR,
            "topic_pattern": {**_STR, "description": "Dot-delimited topic pattern (no bare */>)."},
            "resource_filter": _STR,
            "enabled": _BOOL,
        },
    },
    "agent.list": {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["active", "retired"]},
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "agent.hire": {
        "type": "object",
        "required": ["agent_id"],
        "properties": {
            "agent_id": {
                **_STR,
                "description": "Immutable slug matching ^[a-z][a-z0-9_-]{1,47}$.",
            },
            "role": {**_STR, "description": "Descriptive mutable role title (not an auth key)."},
            "name": {
                **_STR,
                "description": "Optional immutable unique display name (omit to auto-assign).",
            },
            "mission": {**_STR, "description": "Layer 1 standing mission statement."},
            "execution_profile_ref": {
                **_STR,
                "description": "Compute profile preset in config.json (default: 'default').",
            },
            "grant_policy_ids": {
                **_STR_ARR,
                "description": "Policy IDs or exact names (from policy.list) to grant.",
            },
            "boundary_policy_ids": {
                **_STR_ARR,
                "description": (
                    "Permissions Boundary policy IDs or exact names (required for non-Board)."
                ),
            },
            "resource_scope": {
                **_STR,
                "description": (
                    "Core OS resource scope (default '*' — leave unset/'*' for standard employees; "
                    "Git file paths are NOT resource scopes and will block Core actions)."
                ),
            },
            "avatar": {
                "type": "object",
                "properties": {"type": _STR, "color": _STR},
                "description": "Optional explicit neutral avatar (omit to auto-allocate distinct).",
            },
        },
    },
    "agent.update": {
        "type": "object",
        "required": ["agent_id"],
        "properties": {
            "agent_id": _STR,
            "role": {**_STR, "description": "Updated descriptive role title."},
            "mission": {**_STR, "description": "Updated standing mission."},
            "execution_profile_ref": {
                **_STR,
                "description": "Same-provider execution profile ref.",
            },
            "retire": {**_BOOL, "description": "Set true to retire the employee permanently."},
            "reason": _STR,
        },
    },
    "policy.list": {
        "type": "object",
        "properties": {
            "subject_id": _STR,
            "include_statements": _BOOL,
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "policy.upsert": {
        "type": "object",
        "required": ["name", "statements"],
        "properties": {
            "name": _STR,
            "description": _STR,
            "expected_version": _INT,
            "statements": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["effect", "action_pattern"],
                    "properties": {
                        "effect": {"type": "string", "enum": ["allow", "deny"]},
                        "action_pattern": _STR,
                        "resource_pattern": _STR,
                        "condition": {"type": "object"},
                    },
                },
            },
        },
    },
    "policy.binding": {
        "type": "object",
        "required": ["mode"],
        "properties": {
            "mode": {"type": "string", "enum": ["bind", "revoke"]},
            "subject_id": _STR,
            "policy_id": _STR,
            "binding_kind": {"type": "string", "enum": ["grant", "boundary"]},
            "resource_scope": _STR,
            "expires_at_ns": _INT,
            "reason": _STR,
            "binding_id": {**_STR, "description": "Required when mode='revoke'."},
        },
    },
    "ledger.accounts": {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["list", "create"]},
            "code": _STR,
            "name": _STR,
            "account_type": {
                "type": "string",
                "enum": ["asset", "liability", "equity", "revenue", "expense"],
            },
            "currency": _STR,
            "minor_exponent": _INT,
        },
    },
    "ledger.post": {
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "enum": ["posted", "pending", "finalize", "void", "reverse"],
            },
            "description": _STR,
            "source_ref": _STR,
            "tx_id": _STR,
            "idempotency_key": _STR,
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["account_id", "direction", "amount_minor"],
                    "properties": {
                        "account_id": _STR,
                        "direction": {"type": "string", "enum": ["debit", "credit"]},
                        "amount_minor": _INT,
                        "currency": _STR,
                    },
                },
            },
        },
    },
    "ledger.transactions": {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["pending", "posted", "voided"]},
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "ledger.report": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["trial_balance", "income_statement"]},
        },
    },
    "usage.report": {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["summary", "raw"]},
            "agent_id": _STR,
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "outbox.list": {
        "type": "object",
        "properties": {
            "connector_name": _STR,
            "state": {
                "type": "string",
                "enum": ["pending", "succeeded", "failed", "outcome_unknown"],
            },
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "audit.list": {
        "type": "object",
        "properties": {
            "actor_id": _STR,
            "action": _STR,
            "outcome": {"type": "string", "enum": ["allowed", "denied", "error"]},
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "company.status": {
        "type": "object",
        "properties": {},
    },
    "company.publish": {
        "type": "object",
        "required": ["mode", "branch"],
        "properties": {
            "mode": {"type": "string", "enum": ["propose", "merge"]},
            "branch": {
                **_STR,
                "description": "Feature branch name (e.g. 'work/<agent_id>/<slug>').",
            },
            "title": _STR,
            "body": _STR,
            "work_id": {
                **_STR,
                "description": "Linked WorkItem ID (required for atomic complete_work=true).",
            },
            "complete_work": {
                **_BOOL,
                "description": "Atomically mark linked work_id 'done' after merge (mode='merge').",
            },
            "expected_work_version": {
                **_INT,
                "description": "CAS version of work_id when complete_work=true.",
            },
        },
    },
}

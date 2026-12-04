"""Canonical machine-readable JSON Schemas for all 27 Core OS ActionDescriptors (ADR-23/24)."""

from __future__ import annotations

from typing import Any

_STR: dict[str, Any] = {"type": "string"}
_INT: dict[str, Any] = {"type": "integer"}
_BOOL: dict[str, Any] = {"type": "boolean"}
_STR_ARR: dict[str, Any] = {"type": "array", "items": {"type": "string"}}

ACTION_SCHEMAS: dict[str, dict[str, Any]] = {
    "collab.list_channels": {
        "type": "object",
        "properties": {
            "mine_only": {**_BOOL, "description": "Limit to channels where actor is a member."},
            "cursor": _STR,
            "limit": _INT,
        },
    },
    "collab.manage_channel": {
        "type": "object",
        "required": ["mode"],
        "properties": {
            "mode": {"type": "string", "enum": ["create", "add_member"]},
            "name": {**_STR, "description": "Channel slug (required for mode='create')."},
            "kind": {"type": "string", "enum": ["public", "private", "dm"]},
            "topic": _STR,
            "members": {**_STR_ARR, "description": "Initial member IDs for mode='create'."},
            "channel_id": {**_STR, "description": "Target channel_id (required for add_member)."},
            "member_id": {**_STR, "description": "Member ID to add (required for add_member)."},
        },
    },
    "collab.read": {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["unread", "thread", "recent"]},
            "channel_id": _STR,
            "thread_root_id": _INT,
            "limit": _INT,
        },
    },
    "collab.post": {
        "type": "object",
        "required": ["channel_id", "body"],
        "properties": {
            "channel_id": {**_STR, "description": "Target channel_id (from collab.list_channels)."},
            "body": {**_STR, "description": "Message body (supports @agent_id mentions)."},
            "thread_root_id": {**_INT, "description": "Optional root message_id for thread reply."},
            "links": {**_STR_ARR, "description": "Optional refs (e.g. work:<id>, branch, path)."},
            "idempotency_key": _STR,
        },
    },
    "work.list": {
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": ["open", "in_progress", "in_review", "blocked", "done", "cancelled"],
            },
            "assignee_id": _STR,
            "reviewer_id": _STR,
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
        },
    },
    "work.create": {
        "type": "object",
        "required": ["title"],
        "properties": {
            "title": {**_STR, "description": "Concise deliverable title."},
            "description": {**_STR, "description": "Detailed scope and acceptance criteria."},
            "parent_id": {**_STR, "description": "Parent mandate work_id for automatic rollup."},
            "assignee_id": {**_STR, "description": "Assigned employee agent_id (triggers wake)."},
            "reviewer_id": {
                **_STR,
                "description": "Independent reviewer agent_id or board:owner for SoD.",
            },
            "priority": {**_INT, "description": "0 (Board urgent) .. 4 (low); default 2."},
            "blocked_by": {**_STR_ARR, "description": "Prerequisite work_ids (DAG blockers)."},
            "links": {**_STR_ARR, "description": "Related branch names, file paths, or refs."},
            "thread_root_id": _INT,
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
            "status": {
                "type": "string",
                "enum": ["open", "in_progress", "in_review", "blocked", "done", "cancelled"],
            },
            "title": _STR,
            "description": _STR,
            "priority": _INT,
            "assignee_id": _STR,
            "reviewer_id": _STR,
            "links": {
                **_STR_ARR,
                "description": "Full links array (include 'work/<agent>/<slug>' for in_review).",
            },
            "add_blocked_by": _STR_ARR,
            "override_blockers": _BOOL,
            "review_feedback": {
                **_STR,
                "description": "Plain-language critique when returning in_review -> in_progress.",
            },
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

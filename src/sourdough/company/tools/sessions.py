"""L4 monotonic child-session orchestration, egress-gated messaging, and race-free wait tools."""

from __future__ import annotations

import contextlib
import json
from datetime import timedelta
from typing import TYPE_CHECKING

from sourdough.company.tasks import get_task
from sourdough.company.tools.base import (
    BaseCompanyTool,
    CompanyToolDependencies,
    assert_live_session_lease,
    assigned_workspace_ref,
    opt_str_arg,
    persist_tool_result_in_tx,
    str_arg,
)
from sourdough.foundation.clock import format_utc, parse_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    SourdoughError,
    ValidationError,
)
from sourdough.foundation.ports import ToolContext, ToolOutcome
from sourdough.runtime.continuity_store import retire_session_exports
from sourdough.runtime.sessions import (
    append_session_event,
    get_session,
    inspect_wait_targets,
    session_has_untrusted_external,
    spawn_child_session_in_tx,
    transition_session_terminal,
    validate_and_resolve_child_spawn,
    warm_resume_child_session,
)
from sourdough.runtime.trigger_inputs import has_pending_inputs, has_unseen_steer
from sourdough.security.gateway import derive_external_idempotency_key, register_external_action
from sourdough.security.proposals import create_proposal

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.foundation.types import JsonObject, JsonValue
    from sourdough.platform.db.runtime import SqlWriteHandle


async def _destroy_retired_sandboxes(
    deps: CompanyToolDependencies, sandbox_ids: Sequence[str]
) -> None:
    cache = deps.active_sandboxes
    if cache is not None:
        for sid, state in list(cache.items()):
            if state.handle.sandbox_id in sandbox_ids:
                cache.pop(sid, None)
    for sbx_id in dict.fromkeys(sandbox_ids):
        with contextlib.suppress(SourdoughError, OSError, RuntimeError):
            await deps.sandbox.destroy(sbx_id)


def _hold_blind_child_egress_proposal_in_tx(
    tx: SqlWriteHandle,
    *,
    deps: CompanyToolDependencies,
    ctx: ToolContext,
    tool_name: str,
    summary: str,
    proposed_action: Mapping[str, object],
    arguments: JsonObject,
) -> tuple[ToolOutcome, str | None]:
    """Gate tainted parent -> `workspace_blind` child inputs via Read-Tool Egress Lock proposal."""
    now_iso = format_utc(deps.clock.now_utc())
    idem_key = derive_external_idempotency_key(
        company_id=deps.company_id,
        session_id=ctx.session_id,
        llm_output_event_seq=ctx.llm_output_event_seq,
        tool_call_id=ctx.tool_call_id,
    )
    ea, created_new = register_external_action(
        tx,
        session_id=ctx.session_id,
        connector_id=None,
        lease_epoch=ctx.lease_epoch,
        action_risk="read",
        idempotency_key=idem_key,
        request_payload={
            "tool_call_id": ctx.tool_call_id,
            "llm_output_event_seq": ctx.llm_output_event_seq,
            "tool_name": tool_name,
            "arguments": dict(arguments),
        },
        status="held",
        clock=deps.clock,
        scrubber=deps.scrubber,
    )
    if not created_new and ea.proposal_id is not None:
        prop_id = ea.proposal_id
    else:
        prop = create_proposal(
            tx,
            task_id=ctx.task_id,
            session_id=ctx.session_id,
            stop_kind="irreversible_external",
            action_kind="external_action",
            required_role="operator",
            summary=summary,
            proposed_action=dict(proposed_action),
            payload_sha256_override=ea.request_sha256,
            clock=deps.clock,
            scrubber=deps.scrubber,
        )
        prop_id = prop.proposal_id
        tx.execute(
            "UPDATE external_actions SET proposal_id = ?, updated_at = ? "
            "WHERE external_action_id = ?;",
            (prop_id, now_iso, ea.external_action_id),
        )
    row = tx.fetchone("SELECT sandbox_id FROM sessions WHERE session_id = ?;", (ctx.session_id,))
    sbx_id = str(row["sandbox_id"]) if (row is not None and row["sandbox_id"]) else None
    updated = tx.execute(
        "UPDATE sessions SET status = 'waiting_proposal', lease_holder = NULL, "
        "lease_expires_at = NULL, sandbox_id = NULL, sandbox_created_at = NULL, "
        "updated_at = ? "
        "WHERE session_id = ? AND status = 'running' AND lease_epoch = ?;",
        (now_iso, ctx.session_id, ctx.lease_epoch),
    )
    if updated != 1:
        raise ConflictError(
            "session_lease_lost",
            f"Session '{ctx.session_id}' lost lease while holding blind-child egress proposal.",
        )
    tx.execute(
        "UPDATE tasks SET status = 'waiting_human', version = version + 1, updated_at = ? "
        "WHERE task_id = ? AND status NOT IN ('done', 'failed', 'cancelled');",
        (now_iso, ctx.task_id),
    )
    outcome = ToolOutcome(
        payload={
            "status": "held",
            "proposal_id": prop_id,
            "external_action_id": ea.external_action_id,
        },
        provenance="internal_workspace",
        status="already_persisted",
        yield_kind="proposal",
        yield_proposal_id=prop_id,
    )
    return outcome, sbx_id


def _parse_optional_str_id_list(raw: object, *, field_name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValidationError(
            "invalid_session_wait",
            f"{field_name} must be a list of non-empty strings.",
        )
    return [x.strip() for x in raw]


def _assignment_head(
    tx: SqlWriteHandle, deps: CompanyToolDependencies, ctx: ToolContext, scope: str
) -> str | None:
    """Pin a private working copy when its owner or a pinned child delegates or redirects work."""
    if scope != "read_only":
        return None
    if ctx.isolation_scope == "read_only":
        return assigned_workspace_ref(tx, ctx)
    if ctx.isolation_scope != "standard":
        return None
    task = get_task(tx, ctx.task_id)
    if task.review_branch is not None:
        return None
    return deps.git.head_sha(deps.company_id, task.git_branch) or task.base_commit_sha


class SessionSpawnChildTool(BaseCompanyTool):
    """Spawn monotonic isolated `read_only` or `workspace_blind` child `Session`."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Enforce isolation monotonicity, Read-Tool Egress Lock, and spawn child session."""
        requested_scope_raw = opt_str_arg(arguments, "isolation_scope")
        prompt = str_arg(arguments, "prompt")
        raw_fresh = arguments.get("fresh_context", False)
        if not isinstance(raw_fresh, bool):
            raise ValidationError("invalid_session_spawn", "fresh_context must be a boolean.")
        model_override = opt_str_arg(arguments, "model_override")
        limits_obj: dict[str, object] = {}
        max_turns_arg = arguments.get("max_turns")
        if isinstance(max_turns_arg, int) and not isinstance(max_turns_arg, bool):
            limits_obj["max_turns"] = max_turns_arg
        max_cost_arg = arguments.get("max_cost_micros")
        if isinstance(max_cost_arg, int) and not isinstance(max_cost_arg, bool):
            limits_obj["max_cost_micros"] = max_cost_arg
        if arguments.get("output_schema") is not None:
            limits_obj["output_schema"] = arguments["output_schema"]

        held_sbx: str | None = None
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            parent, scope = validate_and_resolve_child_spawn(
                tx,
                parent_session_id=ctx.session_id,
                expected_parent_lease_epoch=ctx.lease_epoch,
                requested_scope_raw=requested_scope_raw,
                max_child_depth=self.deps.config.max_child_depth,
                max_children_per_session=self.deps.config.max_children_per_session,
            )
            if (
                scope == "workspace_blind"
                and parent.isolation_scope in {"standard", "read_only"}
                and session_has_untrusted_external(tx, ctx.session_id)
            ):
                outcome, held_sbx = _hold_blind_child_egress_proposal_in_tx(
                    tx,
                    deps=self.deps,
                    ctx=ctx,
                    tool_name="session_spawn_child",
                    summary=(
                        f"Approve tainted prompt egress to workspace_blind child ({ctx.agent_slug})"
                    ),
                    proposed_action={
                        "tool_name": "session_spawn_child",
                        "target_scope": "workspace_blind",
                        "prompt": prompt,
                        "arguments": dict(arguments),
                    },
                    arguments=arguments,
                )
            else:
                child = spawn_child_session_in_tx(
                    tx,
                    workspace_sha=_assignment_head(tx, self.deps, ctx, scope),
                    parent_session_id=ctx.session_id,
                    expected_parent_lease_epoch=ctx.lease_epoch,
                    requested_scope_raw=requested_scope_raw,
                    prompt=prompt,
                    fresh_context=raw_fresh,
                    model_override=model_override,
                    limits=limits_obj or None,
                    max_child_depth=self.deps.config.max_child_depth,
                    max_children_per_session=self.deps.config.max_children_per_session,
                    clock=self.deps.clock,
                    scrubber=self.deps.scrubber,
                )
                outcome = persist_tool_result_in_tx(
                    tx,
                    self.deps,
                    ctx=ctx,
                    tool_name=self.name,
                    result_payload={
                        "child_session_id": child.session_id,
                        "isolation_scope": child.isolation_scope,
                    },
                )
        if held_sbx is not None:
            await _destroy_retired_sandboxes(self.deps, (held_sbx,))
        return outcome


class SessionMessageTool(BaseCompanyTool):
    """Send warm follow-up message strictly to a direct child session."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate direct-child ownership & egress gate, then warm-resume child session."""
        child_sid = str_arg(arguments, "child_session_id").strip()
        message = str_arg(arguments, "message")
        if not child_sid:
            raise ValidationError(
                "invalid_session_id", "session_message requires child_session_id."
            )
        held_sbx: str | None = None
        held_outcome: ToolOutcome | None = None
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            parent = get_session(tx, ctx.session_id)
            target = get_session(tx, child_sid)
            if target.parent_session_id != ctx.session_id:
                raise ValidationError(
                    "not_direct_child_session",
                    f"Session '{child_sid}' is not a direct child of '{ctx.session_id}'.",
                )
            if target.status in {"failed", "cancelled"}:
                raise ConflictError(
                    "child_session_terminal",
                    f"Cannot message child session in terminal status '{target.status}'.",
                )
            if (
                target.isolation_scope == "workspace_blind"
                and parent.isolation_scope in {"standard", "read_only"}
                and session_has_untrusted_external(tx, ctx.session_id)
            ):
                held_outcome, held_sbx = _hold_blind_child_egress_proposal_in_tx(
                    tx,
                    deps=self.deps,
                    ctx=ctx,
                    tool_name="session_message",
                    summary=(
                        f"Approve tainted message egress to workspace_blind child '{child_sid}'"
                    ),
                    proposed_action={
                        "tool_name": "session_message",
                        "child_session_id": child_sid,
                        "target_scope": "workspace_blind",
                        "message": message,
                        "arguments": dict(arguments),
                    },
                    arguments=arguments,
                )
            else:
                child = warm_resume_child_session(
                    tx,
                    workspace_sha=_assignment_head(tx, self.deps, ctx, target.isolation_scope),
                    parent_session_id=ctx.session_id,
                    expected_parent_lease_epoch=ctx.lease_epoch,
                    child_session_id=child_sid,
                    message=message,
                    clock=self.deps.clock,
                    scrubber=self.deps.scrubber,
                )
        if held_sbx is not None:
            await _destroy_retired_sandboxes(self.deps, (held_sbx,))
        if held_outcome is not None:
            return held_outcome
        return ToolOutcome(
            payload={"child_session_id": child.session_id, "status": child.status},
            provenance="internal_workspace",
        )


class SessionWaitTool(BaseCompanyTool):
    """Race-free `$0`-idle barrier on direct child sessions, child tasks, or `until_at`."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Inspect barrier targets atomically; return immediately if satisfied else park idle."""
        child_sids = _parse_optional_str_id_list(
            arguments.get("child_session_ids"), field_name="child_session_ids"
        )
        child_tids = _parse_optional_str_id_list(
            arguments.get("child_task_ids"), field_name="child_task_ids"
        )
        until_at = opt_str_arg(arguments, "until_at")
        raw_mode = str_arg(arguments, "mode", "all")
        if raw_mode not in {"all", "any"}:
            raise ValidationError("invalid_session_wait", "mode must be 'all' or 'any'.")
        if not (child_sids or child_tids or until_at):
            raise ValidationError(
                "invalid_session_wait",
                "session_wait requires child_session_ids, child_task_ids, or until_at.",
            )
        if child_tids and ctx.isolation_scope != "standard":
            raise AuthorizationError(
                "child_task_wait_forbidden",
                "child_task_ids waits are only allowed in 'standard' sessions.",
            )

        now = self.deps.clock.now_utc()
        now_iso = format_utc(now)
        until_dt = None
        if until_at is not None:
            try:
                until_dt = parse_utc(until_at)
            except ValueError as exc:
                raise ValidationError(
                    "invalid_wait_timestamp",
                    f"until_at must be a valid RFC 3339 timestamp: {until_at!r}",
                ) from exc
        cap_s = (
            self.deps.config.max_task_wait_seconds
            if (child_tids or until_at)
            else self.deps.config.max_child_session_wait_seconds
        )
        max_exp = now + timedelta(seconds=cap_s)
        expires_dt = min(until_dt, max_exp) if until_dt is not None else max_exp
        expires_iso = format_utc(expires_dt)

        cleared_sbx: str | None = None
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            waiting_ses = get_session(tx, ctx.session_id)
            targets, checks, result_provenance = inspect_wait_targets(
                tx,
                waiting_session=waiting_ses,
                child_session_ids=child_sids,
                child_task_ids=child_tids,
                max_child_result_bytes=self.deps.config.max_child_result_bytes,
                max_blob_bytes=self.deps.config.max_blob_bytes,
                max_company_blob_bytes=self.deps.config.max_company_blob_bytes,
                now_utc_iso=now_iso,
                scrubber=self.deps.scrubber,
                blob_store=self.deps.blob_store,
                company_id=self.deps.company_id,
            )
            time_ready = until_dt is not None and until_dt <= now
            already_met = (
                (any(checks) or time_ready)
                if raw_mode == "any"
                else (all(checks) and (until_dt is None or time_ready))
            )
            if not already_met and (
                has_pending_inputs(tx, ctx.task_id)
                if waiting_ses.parent_session_id is None
                else has_unseen_steer(tx, ctx.session_id, ctx.llm_output_event_seq)
            ):
                return ToolOutcome(
                    payload={"status": "interrupted_by_input", "targets": list(targets)},
                    status="interrupted_by_input",
                    yield_kind="input",
                    provenance=result_provenance,
                )
            if already_met:
                targets_val: list[JsonValue] = list(targets)
                return ToolOutcome(
                    payload={
                        "status": "already_satisfied",
                        "child_session_ids": list(child_sids),
                        "child_task_ids": list(child_tids),
                        "targets": targets_val,
                    },
                    provenance=result_provenance,
                )

            spec = {
                "wait_tool_call_id": ctx.tool_call_id,
                "mode": raw_mode,
                "child_session_ids": child_sids,
                "child_task_ids": child_tids,
                "until_at": format_utc(until_dt) if until_dt is not None else None,
            }
            cleared_sbx = waiting_ses.sandbox_id
            self._park_in_tx(tx, ctx, json.dumps(spec, sort_keys=True), expires_iso, now_iso)
        if cleared_sbx is not None:
            await _destroy_retired_sandboxes(self.deps, (cleared_sbx,))
        return ToolOutcome(
            payload={"status": "waiting_async", "wait_expires_at": expires_iso},
            provenance="internal_workspace",
            status="already_persisted",
            yield_kind="async_wait",
        )

    def _park_in_tx(
        self,
        tx: SqlWriteHandle,
        ctx: ToolContext,
        spec_json: str,
        expires_iso: str,
        now_iso: str,
    ) -> None:
        """Close the turn and release the execution slot in one transaction."""
        # A dependency can wake this session as soon as the transaction commits.
        # Close unexecuted siblings under the current lease, before any teardown awaits.
        if ctx.trailing_has_sandbox_export:
            retire_session_exports(tx, session_id=ctx.session_id)
        for call_id in ctx.trailing_tool_call_ids:
            append_session_event(
                tx,
                session_id=ctx.session_id,
                event_type="tool_result",
                provenance="internal_workspace",
                payload={"tool_call_id": call_id, "status": "deferred_due_to_async_yield"},
                clock=self.deps.clock,
                expected_lease_epoch=ctx.lease_epoch,
                require_running=True,
                scrubber=self.deps.scrubber,
            )
        elapsed_ms = 0
        if ctx.tool_batch_started_at is not None:
            elapsed_ms = max(
                0, int((self.deps.clock.monotonic() - ctx.tool_batch_started_at) * 1000)
            )
        updated = tx.execute(
            "UPDATE sessions SET status = 'waiting_async', lease_holder = NULL, "
            "lease_expires_at = NULL, sandbox_id = NULL, sandbox_created_at = NULL, "
            "wait_spec_json = ?, wait_expires_at = ?, "
            "active_duration_ms = active_duration_ms + ?, "
            "updated_at = ? WHERE session_id = ? AND status = 'running' AND lease_epoch = ?;",
            (
                spec_json,
                expires_iso,
                elapsed_ms,
                now_iso,
                ctx.session_id,
                ctx.lease_epoch,
            ),
        )
        if updated != 1:
            raise ConflictError(
                "session_lease_lost",
                f"Session '{ctx.session_id}' lost lease while entering waiting_async.",
            )


class SessionCancelTool(BaseCompanyTool):
    """Cancel a direct child session and tear down any retired sandboxes."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Verify direct-child ownership & live lease, terminate child, and destroy sandboxes."""
        target_sid = str_arg(arguments, "child_session_id").strip()
        if not target_sid:
            raise ValidationError("invalid_session_id", "session_cancel requires child_session_id.")
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            child = get_session(tx, target_sid)
            if child.parent_session_id != ctx.session_id:
                raise AuthorizationError(
                    "not_direct_child_session", "Can only cancel direct child sessions."
                )
            res, sandboxes = transition_session_terminal(
                tx,
                session_id=target_sid,
                target_status="cancelled",
                trace_id=ctx.trace_id,
                clock=self.deps.clock,
                scrubber=self.deps.scrubber,
                blob_store=self.deps.blob_store,
                company_id=self.deps.company_id,
            )
        if sandboxes:
            await _destroy_retired_sandboxes(self.deps, sandboxes)
        return ToolOutcome(
            payload={"session_id": res.session_id, "status": res.status},
            provenance="internal_workspace",
        )

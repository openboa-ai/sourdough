"""L3 `SessionRunner` ordered tool dispatch, parallel read batching, and mid-turn yields."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import ConflictError, SourdoughError, ValidationError
from sourdough.foundation.ports import (
    BlobStore,
    LlmToolCall,
    Tool,
    ToolContext,
    ToolOutcome,
    ToolRegistry,
)
from sourdough.foundation.types import IsolationScope, canonical_json_dumps, sha256_hex
from sourdough.runtime.continuity_store import (
    is_sandbox_export_call,
    record_session_exports,
    retire_exports_if_export_call,
    retire_session_exports,
)
from sourdough.runtime.runner_helpers import (
    PostCommitTeardownHook,
    SessionLimits,
    SessionYield,
)
from sourdough.runtime.sessions import append_session_event, get_session
from sourdough.runtime.trigger_inputs import has_unseen_steer
from sourdough.security.audit import serialize_scrubbed_json

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import CancellationToken, JsonValue
    from sourdough.platform.db.runtime import CompanyDatabase, SqlWriteHandle
    from sourdough.runtime.runner_revalidation import SandboxDestroyer


@dataclass(frozen=True, slots=True)
class ToolDispatchContext:
    """Bundled per-turn identifiers and dependencies for ordered tool execution."""

    company_id: str
    db: CompanyDatabase
    blob_store: BlobStore
    tools: ToolRegistry
    config: RuntimeConfig
    clock: Clock
    scrubber: SecretScrubber
    session_id: str
    task_id: str
    agent_id: str
    agent_slug: str
    isolation_scope: IsolationScope
    priority_lane: int
    lease_epoch: int
    llm_event_seq: int
    tool_batch_started_at: float
    limits: SessionLimits
    cancel_token: CancellationToken
    trace_id: str


def _is_parallel_safe_read(tool: Tool | None, *, isolation_scope: IsolationScope) -> bool:
    """Only contiguous stateless non-yielding `read` tools (not `standard` `web_fetch`) batch."""
    return (
        tool is not None
        and not tool.is_stateful_or_yielding
        and tool.action_risk == "read"
        and not (isolation_scope == "standard" and tool.name == "web_fetch")
    )


async def _run_single_tool(
    dctx: ToolDispatchContext,
    *,
    tc: LlmToolCall,
    tool: Tool | None,
    trailing_tool_call_ids: tuple[str, ...] = (),
    trailing_has_sandbox_export: bool = False,
) -> ToolOutcome:
    """Execute one scope-checked tool call translating domain errors into `ToolOutcome`."""
    if tool is None:
        return ToolOutcome(
            payload={"error": f"Unknown tool '{tc.name}'"},
            provenance="internal_workspace",
            status="error",
        )
    if dctx.isolation_scope not in tool.allowed_isolation_scopes:
        return ToolOutcome(
            payload={"error": f"Tool '{tc.name}' is forbidden in scope '{dctx.isolation_scope}'."},
            provenance="internal_workspace",
            status="denied",
        )
    # Wait and completion check inside their own state transitions.
    if tc.name not in {"session_wait", "task_complete"} and not _is_parallel_safe_read(
        tool, isolation_scope=dctx.isolation_scope
    ):
        with dctx.db.read_conn() as ro:
            if has_unseen_steer(ro, dctx.session_id, dctx.llm_event_seq):
                return ToolOutcome(
                    payload={"status": "interrupted_by_input", "reason": "session_input_pending"},
                    status="interrupted_by_input",
                    yield_kind="input",
                    provenance="internal_workspace",
                )
    ctx = ToolContext(
        company_id=dctx.company_id,
        task_id=dctx.task_id,
        session_id=dctx.session_id,
        agent_id=dctx.agent_id,
        agent_slug=dctx.agent_slug,
        isolation_scope=dctx.isolation_scope,
        priority_lane=dctx.priority_lane,
        lease_epoch=dctx.lease_epoch,
        llm_output_event_seq=dctx.llm_event_seq,
        tool_call_id=tc.tool_call_id,
        trace_id=dctx.trace_id,
        cancel_token=dctx.cancel_token,
        trailing_tool_call_ids=trailing_tool_call_ids,
        trailing_has_sandbox_export=trailing_has_sandbox_export,
        tool_batch_started_at=dctx.tool_batch_started_at,
    )
    try:
        return await tool.execute(ctx, tc.arguments)
    except SourdoughError as exc:
        if tc.name == "task_complete" and exc.code == "task_inputs_pending":
            return ToolOutcome(
                payload={"status": "interrupted_by_input", "reason": exc.code},
                status="interrupted_by_input",
                yield_kind="input",
                provenance="internal_workspace",
            )
        error: dict[str, JsonValue] = {
            "error_code": exc.code,
            "message": exc.message,
            "remediation": exc.remediation,
        }
        changes = exc.details.get("changes_since_selection")
        if exc.code == "task_candidate_changed" and isinstance(changes, str):
            error["changes_since_selection"] = changes
        return ToolOutcome(
            payload=error,
            provenance="internal_workspace",
            status="error",
        )


def _retain_wait_index(
    payload: dict[str, object], targets: list[JsonValue], dctx: ToolDispatchContext
) -> None:
    """Preserve addresses for handoff when the full collection lives in one blob."""
    payload.pop("truncated_preview", None)
    payload["target_count"] = len(targets)
    index: list[dict[str, JsonValue]] = []
    payload["targets"] = index
    remaining = dctx.limits.max_inline_tool_result_bytes - len(
        serialize_scrubbed_json(payload, scrubber=dctx.scrubber).encode("utf-8")
    )
    for target in reversed(targets):
        if not isinstance(target, dict):
            continue
        item = {
            key: target[key]
            for key in ("kind", "id", "ready", "target_status", "rollback_ref")
            if key in target
        }
        remaining -= len(serialize_scrubbed_json(item, scrubber=dctx.scrubber).encode("utf-8"))
        if index:
            remaining -= len(b", ")
        if remaining < 0:
            break
        index.append(item)
    index.reverse()


def _retain_revision(
    payload: dict[str, object], outcome: ToolOutcome, dctx: ToolDispatchContext
) -> None:
    """Keep revision identifiers and recovery instructions usable without the spilled diff."""
    keys = (
        "base_commit_sha",
        "workspace",
        "edits",
        "input_commit_sha",
        "head_commit_sha",
        "diff_digest_sha256",
        "exit_code",
        "cancelled",
        "timed_out",
        "error_code",
        "message",
        "remediation",
    )
    payload["result"] = {key: outcome.payload[key] for key in keys if key in outcome.payload}
    limit = dctx.limits.max_inline_tool_result_bytes
    for key in ("truncated_preview", "result"):
        if len(serialize_scrubbed_json(payload, scrubber=dctx.scrubber).encode()) <= limit:
            break
        payload.pop(key)


def _sync_read_only_sandbox_exports(
    tx: SqlWriteHandle,
    *,
    dctx: ToolDispatchContext,
    tc: LlmToolCall,
    outcome: ToolOutcome,
    payload: dict[str, object],
    event_seq: int,
) -> None:
    if tc.name != "sandbox_exec" or dctx.isolation_scope != "read_only":
        return
    raw_exports = tc.arguments.get("export_paths")
    requested_export = isinstance(raw_exports, list) and len(raw_exports) > 0
    exported_blobs = outcome.payload.get("exported_blobs")
    commit_sha = outcome.payload.get("input_commit_sha")
    if (
        outcome.status == "ok"
        and outcome.payload.get("exit_code") == 0
        and "export_error" not in payload
        and isinstance(commit_sha, str)
        and len(commit_sha) == 40
        and isinstance(exported_blobs, list)
        and exported_blobs
    ):
        turn_row = tx.fetchone(
            "SELECT turn_start_event_seq FROM session_events "
            "WHERE session_id = ? AND event_seq = ?;",
            (dctx.session_id, dctx.llm_event_seq),
        )
        turn_seq = (
            int(turn_row["turn_start_event_seq"] or 0)
            if turn_row is not None and turn_row["turn_start_event_seq"] is not None
            else dctx.llm_event_seq
        )
        record_session_exports(
            tx,
            session_id=dctx.session_id,
            tool_call_id=tc.tool_call_id,
            event_seq=event_seq,
            turn_start_event_seq=turn_seq,
            input_commit_sha=commit_sha,
            exports=[item for item in exported_blobs if isinstance(item, dict)],
        )
    elif requested_export:
        retire_session_exports(tx, session_id=dctx.session_id)


def _persist_tool_outcome(
    dctx: ToolDispatchContext,
    *,
    tc: LlmToolCall,
    outcome: ToolOutcome,
    recent_fail_sigs: list[str],
) -> None:
    """Scrub tool output, spill oversized payloads to `BlobStore`, and append `tool_result`."""
    if outcome.status in {"error", "denied"}:
        sig = sha256_hex(f"{tc.name}:{canonical_json_dumps(dict(tc.arguments))}")
        recent_fail_sigs.append(sig)
    else:
        recent_fail_sigs.clear()

    if outcome.status == "already_persisted":
        return

    payload: dict[str, object] = {
        "tool_call_id": tc.tool_call_id,
        "tool_name": tc.name,
        "status": outcome.status,
        "result": dict(outcome.payload),
    }
    blob_ref = outcome.blob_ref
    encoded = serialize_scrubbed_json(payload, scrubber=dctx.scrubber).encode("utf-8")
    if len(encoded) > dctx.limits.max_inline_tool_result_bytes:
        meta = dctx.blob_store.put(
            dctx.company_id,
            encoded,
            tier="ephemeral",
            content_type="application/json",
            provenance=outcome.provenance,
            created_at=format_utc(dctx.clock.now_utc()),
            max_blob_bytes=dctx.config.max_blob_bytes,
            max_company_blob_bytes=dctx.config.max_company_blob_bytes,
        )
        blob_ref = meta.blob_id
        payload = {
            "tool_call_id": tc.tool_call_id,
            "tool_name": tc.name,
            "status": outcome.status,
            "truncated_preview": encoded[:1024].decode("utf-8", errors="ignore"),
            "blob_ref": blob_ref,
        }
        targets = outcome.payload.get("targets")
        if tc.name == "session_wait" and isinstance(targets, list):
            _retain_wait_index(payload, targets, dctx)
        if (
            tc.name == "sandbox_exec"
            and dctx.isolation_scope == "read_only"
            and outcome.payload.get("exported_blobs")
        ):
            # Preserve file references even when a large log spilled.
            payload.pop("truncated_preview", None)
            payload["result"] = {
                key: outcome.payload[key]
                for key in ("workspace", "input_commit_sha", "exit_code", "exported_blobs")
                if key in outcome.payload
            }
            if len(serialize_scrubbed_json(payload, scrubber=dctx.scrubber).encode()) > (
                dctx.limits.max_inline_tool_result_bytes
            ):
                payload.pop("result")
                payload["export_error"] = "Export fewer files together to return references."
        elif (tc.name in {"workspace_diff", "sandbox_exec"} and outcome.status == "ok") or (
            outcome.payload.get("error_code") == "task_candidate_changed"
        ):
            _retain_revision(payload, outcome, dctx)

    with dctx.db.write_tx() as tx:
        ev = append_session_event(
            tx,
            session_id=dctx.session_id,
            event_type="tool_result",
            provenance=outcome.provenance,
            payload=payload,
            clock=dctx.clock,
            expected_lease_epoch=dctx.lease_epoch,
            require_running=False,
            blob_ref=blob_ref,
            scrubber=dctx.scrubber,
        )
        _sync_read_only_sandbox_exports(
            tx,
            dctx=dctx,
            tc=tc,
            outcome=outcome,
            payload=payload,
            event_seq=ev.event_seq,
        )


def _finish_async_wait(dctx: ToolDispatchContext, call_id: str) -> SessionYield:
    """Check the original barrier or its committed wake without touching a newer lease."""
    with dctx.db.read_conn() as ro:
        # A cancellation probe can fence the lease while leaving this exact wait intact.
        parked = ro.fetchone(
            "SELECT 1 FROM sessions WHERE session_id = ? AND lease_epoch >= ? "
            "AND status = 'waiting_async' "
            "AND json_extract(wait_spec_json, '$.wait_tool_call_id') = ?;",
            (dctx.session_id, dctx.lease_epoch, call_id),
        )
        if (
            parked is None
            and ro.fetchone(
                "SELECT 1 FROM session_events WHERE session_id = ? AND event_seq > ? "
                "AND event_type = 'tool_result' "
                "AND json_extract(payload_json, '$.tool_call_id') = ? "
                "AND json_extract(payload_json, '$.status') IN "
                "('ready','timed_out','interrupted_by_human_steer','interrupted_by_parent_steer',"
                "'interrupted_by_input') "
                "LIMIT 1;",
                (dctx.session_id, dctx.llm_event_seq, call_id),
            )
            is None
        ):
            current = get_session(ro, dctx.session_id)
            if current.status == "cancelled" and current.lease_epoch > dctx.lease_epoch:
                return SessionYield(kind="paused", session_id=dctx.session_id, reason="cancelled")
            raise ConflictError(
                "invalid_async_wait_yield",
                f"Session '{dctx.session_id}' has no wait or wake for this call.",
            )
    return SessionYield(kind="waiting_async", session_id=dctx.session_id, reason="session_wait")


def _verify_durable_yield_in_tx(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    outcome: ToolOutcome,
) -> None:
    live_ses = get_session(tx, session_id)
    if outcome.yield_kind == "proposal":
        prop_id = outcome.yield_proposal_id
        prop_row = (
            tx.fetchone("SELECT status FROM proposals WHERE proposal_id = ?;", (prop_id,))
            if prop_id
            else None
        )
        if (
            live_ses.status != "waiting_proposal"
            or prop_row is None
            or str(prop_row["status"]) != "pending"
        ):
            raise ConflictError(
                "invalid_proposal_yield",
                f"Session '{session_id}' yielded proposal without durable "
                "waiting_proposal status and pending proposal row.",
            )
    elif outcome.yield_kind in {"completed", "failed"}:
        if live_ses.status != outcome.yield_kind:
            raise ConflictError(
                "invalid_completion_yield",
                f"Session '{session_id}' yielded {outcome.yield_kind} but is {live_ses.status}.",
            )
    else:
        raise ValidationError(
            "invalid_yield_kind", f"Unsupported tool yield_kind: {outcome.yield_kind!r}"
        )


def _finalize_mid_turn_yield(
    dctx: ToolDispatchContext,
    *,
    outcome: ToolOutcome,
    trailing_calls: Sequence[LlmToolCall],
) -> SessionYield | None:
    """Finish a batch at a new input, a proposal or a completed task."""
    interrupted = outcome.yield_kind == "input"
    with dctx.db.write_tx() as tx:
        if not interrupted:
            _verify_durable_yield_in_tx(tx, session_id=dctx.session_id, outcome=outcome)
        if interrupted or outcome.yield_kind == "proposal":
            for tc in trailing_calls:
                retire_exports_if_export_call(
                    tx,
                    session_id=dctx.session_id,
                    tool_name=tc.name,
                    arguments=tc.arguments,
                )
                append_session_event(
                    tx,
                    session_id=dctx.session_id,
                    event_type="tool_result",
                    provenance="internal_workspace",
                    payload={
                        "tool_call_id": tc.tool_call_id,
                        "status": "deferred_due_to_input"
                        if interrupted
                        else "deferred_due_to_proposal_yield",
                    },
                    clock=dctx.clock,
                    expected_lease_epoch=dctx.lease_epoch,
                    require_running=interrupted,
                    scrubber=dctx.scrubber,
                )

    if interrupted:
        return None
    if outcome.yield_kind == "proposal":
        return SessionYield(
            kind="waiting_proposal",
            session_id=dctx.session_id,
            proposal_id=outcome.yield_proposal_id,
            reason="proposal_requested",
        )
    if outcome.yield_kind == "failed":
        return SessionYield(
            kind="failed",
            session_id=dctx.session_id,
            proposal_id=outcome.yield_proposal_id,
            reason="merge_conflict",
        )
    return SessionYield(
        kind="completed",
        session_id=dctx.session_id,
        proposal_id=outcome.yield_proposal_id,
        reason="proposal_submitted" if outcome.yield_proposal_id else "task_completed",
    )


async def _run_parallel_read_batch(
    dctx: ToolDispatchContext,
    *,
    batch: Sequence[tuple[LlmToolCall, Tool]],
    recent_fail_sigs: list[str],
) -> tuple[ToolOutcome, tuple[LlmToolCall, ...]] | None:
    """Execute one contiguous batch of stateless `read` tools concurrently and persist in order."""
    tasks = [asyncio.create_task(_run_single_tool(dctx, tc=tc, tool=tool)) for tc, tool in batch]
    try:
        outcomes = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    for pos, ((tc, _), outcome) in enumerate(zip(batch, outcomes, strict=True)):
        if outcome.yield_kind not in {"proposal", "async_wait"}:
            _persist_tool_outcome(dctx, tc=tc, outcome=outcome, recent_fail_sigs=recent_fail_sigs)
        if outcome.yield_kind is not None:
            return outcome, tuple(rem_tc for rem_tc, _ in batch[pos + 1 :])
    return None


async def execute_ordered_tool_calls(
    dctx: ToolDispatchContext,
    *,
    tool_calls: Sequence[LlmToolCall],
    recent_fail_sigs: list[str],
) -> SessionYield | None:
    """Execute emitted tool calls strictly in order, batching only contiguous stateless reads."""
    max_parallel = dctx.limits.max_parallel_tool_calls
    if isinstance(max_parallel, bool) or max_parallel < 1:
        raise ValidationError(
            "invalid_max_parallel_tool_calls",
            f"max_parallel_tool_calls must be >= 1, got {max_parallel!r}.",
        )
    idx = 0
    total = len(tool_calls)
    while idx < total:
        if dctx.cancel_token.is_cancelled:
            return SessionYield(
                kind="paused",
                session_id=dctx.session_id,
                reason="cancelled_between_tools",
            )
        tc = tool_calls[idx]
        tool = dctx.tools.get(tc.name)
        if _is_parallel_safe_read(tool, isolation_scope=dctx.isolation_scope):
            batch: list[tuple[LlmToolCall, Tool]] = []
            while (
                idx < total
                and len(batch) < max_parallel
                and (cand := dctx.tools.get(tool_calls[idx].name)) is not None
                and _is_parallel_safe_read(cand, isolation_scope=dctx.isolation_scope)
            ):
                batch.append((tool_calls[idx], cand))
                idx += 1
            batch_yield = await _run_parallel_read_batch(
                dctx, batch=batch, recent_fail_sigs=recent_fail_sigs
            )
            if batch_yield is not None:
                yield_outcome, batch_trailing = batch_yield
                return _finalize_mid_turn_yield(
                    dctx,
                    outcome=yield_outcome,
                    trailing_calls=(*batch_trailing, *tool_calls[idx:]),
                )
            continue

        trailing_calls = tool_calls[idx + 1 :] if tc.name == "session_wait" else ()
        trailing_ids = tuple(c.tool_call_id for c in trailing_calls)
        trailing_has_export = any(
            is_sandbox_export_call(c.name, c.arguments) for c in trailing_calls
        )
        outcome = await _run_single_tool(
            dctx,
            tc=tc,
            tool=tool,
            trailing_tool_call_ids=trailing_ids,
            trailing_has_sandbox_export=trailing_has_export,
        )
        if outcome.yield_kind == "async_wait":
            return _finish_async_wait(dctx, tc.tool_call_id)
        if outcome.yield_kind != "proposal":
            _persist_tool_outcome(dctx, tc=tc, outcome=outcome, recent_fail_sigs=recent_fail_sigs)
        idx += 1
        if outcome.yield_kind is not None:
            return _finalize_mid_turn_yield(
                dctx,
                outcome=outcome,
                trailing_calls=tool_calls[idx:],
            )
    return None


async def teardown_session_sandbox(
    db: CompanyDatabase,
    *,
    sandbox: SandboxDestroyer,
    session_id: str,
    expected_lease_epoch: int,
    on_sandbox_teardown: PostCommitTeardownHook | None = None,
) -> None:
    """Atomically detach & destroy only the sandbox belonging to `expected_lease_epoch`."""
    sbx_id: str | None = None
    with db.write_tx() as tx:
        row = tx.fetchone(
            "SELECT sandbox_id FROM sessions WHERE session_id = ? AND lease_epoch = ?;",
            (session_id, expected_lease_epoch),
        )
        cand = str(row["sandbox_id"]) if (row is not None and row["sandbox_id"]) else None
        if cand is not None:
            updated = tx.execute(
                "UPDATE sessions SET sandbox_id = NULL, sandbox_created_at = NULL "
                "WHERE session_id = ? AND lease_epoch = ? AND sandbox_id = ?;",
                (session_id, expected_lease_epoch, cand),
            )
            if updated == 1:
                sbx_id = cand
    if sbx_id is None:
        return
    try:
        await sandbox.destroy(sbx_id)
    finally:
        if on_sandbox_teardown is not None:
            await on_sandbox_teardown(sbx_id)

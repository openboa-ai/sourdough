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
from sourdough.runtime.runner_helpers import (
    PostCommitTeardownHook,
    SessionLimits,
    SessionYield,
)
from sourdough.runtime.sessions import append_session_event, get_session
from sourdough.security.audit import serialize_scrubbed_json

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import CancellationToken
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
    )
    try:
        return await tool.execute(ctx, tc.arguments)
    except SourdoughError as exc:
        return ToolOutcome(
            payload={
                "error_code": exc.code,
                "message": exc.message,
                "remediation": exc.remediation,
            },
            provenance="internal_workspace",
            status="error",
        )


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

    with dctx.db.write_tx() as tx:
        append_session_event(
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
    elif outcome.yield_kind == "async_wait":
        if live_ses.status != "waiting_async" or not live_ses.wait_spec_json:
            raise ConflictError(
                "invalid_async_wait_yield",
                f"Session '{session_id}' yielded async_wait without durable "
                "waiting_async status and wait_spec_json.",
            )
    elif outcome.yield_kind == "completed":
        if live_ses.status != "completed":
            raise ConflictError(
                "invalid_completion_yield",
                f"Session '{session_id}' yielded completed without durable completed status.",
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
) -> SessionYield:
    """Verify authoritative DB yield transition, then defer trailing sibling tool calls."""
    with dctx.db.write_tx() as tx:
        _verify_durable_yield_in_tx(tx, session_id=dctx.session_id, outcome=outcome)
        if trailing_calls and outcome.yield_kind in {"proposal", "async_wait"}:
            defer_status = (
                "deferred_due_to_proposal_yield"
                if outcome.yield_kind == "proposal"
                else "deferred_due_to_async_yield"
            )
            for tc in trailing_calls:
                append_session_event(
                    tx,
                    session_id=dctx.session_id,
                    event_type="tool_result",
                    provenance="internal_workspace",
                    payload={"tool_call_id": tc.tool_call_id, "status": defer_status},
                    clock=dctx.clock,
                    expected_lease_epoch=dctx.lease_epoch,
                    require_running=False,
                    scrubber=dctx.scrubber,
                )

    if outcome.yield_kind == "proposal":
        return SessionYield(
            kind="waiting_proposal",
            session_id=dctx.session_id,
            proposal_id=outcome.yield_proposal_id,
            reason="proposal_requested",
        )
    if outcome.yield_kind == "async_wait":
        return SessionYield(
            kind="waiting_async",
            session_id=dctx.session_id,
            reason="session_wait",
        )
    return SessionYield(
        kind="completed",
        session_id=dctx.session_id,
        reason="task_completed",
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

        outcome = await _run_single_tool(dctx, tc=tc, tool=tool)
        # Keep pending proposal / async_wait calls unpaired until approval or wakeup resolves them!
        if outcome.yield_kind not in {"proposal", "async_wait"}:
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

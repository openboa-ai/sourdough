"""L4 pinned-main `StandingCheckRunner` and fenced P1 `GatedMergeFulfiller`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from sourdough.company.agents import get_agent
from sourdough.company.merge_checks import (
    StandingCheck,
    check_matches_paths,
    find_merge_commit_complete,
    load_approved_merge_receipt,
    load_pinned_main_checks,
    paths_overlap_or_touch_checks,
    validate_artifact_refs,
)
from sourdough.company.merge_settlement import (
    complete_gated_merge_db,
    fail_gated_merge_deadlock_in_tx,
    handle_stale_gated_merge,
)
from sourdough.company.tasks import (
    TaskRecord,
    WaitOutput,
    assignment_digest,
    get_task,
    has_active_dependents,
)
from sourdough.foundation.clock import Clock, format_utc, utc_date_str
from sourdough.foundation.errors import ConflictError, SourdoughError, ValidationError
from sourdough.foundation.ids import generate_uuidv7_str
from sourdough.foundation.ports import (
    ExecResult,
    GitProvider,
    SandboxHandle,
    SandboxProvider,
    SandboxSpec,
)
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import AgentPolicy, CancellationToken, CompanyPolicy, MergeReceipt
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.session_budget import (
    reserve_operating_budget,
    settle_operating_spend,
)
from sourdough.runtime.sessions import append_session_event
from sourdough.security.proposals import ProposalRecord, get_proposal

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import BlobStore
    from sourdough.platform.db.runtime import CompanyDatabase, SqlReadHandle, SqlWriteHandle
    from sourdough.security.budget import BudgetReservationOutcome


@dataclass(frozen=True, slots=True)
class StandingCheckRunResult:
    """Structured result of executing matching pinned-`main` standing checks."""

    checks_run: int
    checks_passed: int
    failed_check: str | None = None
    watched_globs: tuple[str, ...] = ()
    has_global: bool = False
    was_cancelled: bool = False
    budget_outcome: BudgetReservationOutcome | None = None


def _excerpt_text(text: str, limit: int) -> str:
    """Keep both head and tail when clipping long check output so errors and summaries survive."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 16:
        return text[:limit]
    marker = "\n...\n"
    head = (limit - len(marker)) // 2
    tail = limit - len(marker) - head
    return text[:head].rstrip() + marker + text[-tail:].lstrip()


def format_check_failure_output(
    stderr: str,
    stdout: str,
    scrubber: SecretScrubber,
    *,
    max_chars: int = 800,
) -> str:
    """Return scrubbed, bounded failure diagnostics (`<= max_chars`) from stderr and/or stdout."""
    if max_chars <= 0:
        return ""
    err = scrubber.scrub_text(stderr).strip()
    out = scrubber.scrub_text(stdout).strip()
    if err and out:
        overhead = len("stderr:  | stdout: ")
        if max_chars > overhead:
            avail = max_chars - overhead
            err_cap = min(len(err), max(avail // 2, avail - len(out)))
            out_cap = avail - err_cap
            return f"stderr: {_excerpt_text(err, err_cap)} | stdout: {_excerpt_text(out, out_cap)}"
        return _excerpt_text(err, max_chars)
    if err:
        return _excerpt_text(err, max_chars)
    if out:
        return _excerpt_text(out, max_chars)
    return "(no output)"[:max_chars]


class StandingCheckRunner:
    """Executes pinned-main `.sourdough/checks.json` inside air-gapped check-only sandboxes."""

    def __init__(
        self,
        *,
        company_id: str,
        db: CompanyDatabase,
        git: GitProvider,
        sandbox: SandboxProvider,
        config: RuntimeConfig,
        clock: Clock,
        scrubber: SecretScrubber | None = None,
    ) -> None:
        """Initialize pinned-main standing-check runner for one mounted company."""
        self._company_id = company_id
        self._db = db
        self._git = git
        self._sandbox = sandbox
        self._config = config
        self._clock = clock
        self._scrubber = scrubber or SecretScrubber()
        self._active_check_sandboxes: set[str] = set()
        self._active_check_tokens: set[CancellationToken] = set()

    def active_sandbox_ids(self) -> frozenset[str]:
        """Return sandbox IDs currently executing Merge Gate standing checks."""
        return frozenset(self._active_check_sandboxes)

    def cancel_active_checks(self, reason: str = "company_paused") -> tuple[str, ...]:
        """Cancel active standing-check tokens and return check sandbox IDs for teardown."""
        for token in list(self._active_check_tokens):
            token.cancel(reason)
        return tuple(self._active_check_sandboxes)

    async def destroy_sandboxes(self, sandbox_ids: Sequence[str]) -> None:
        """Best-effort teardown of retired task sandboxes after merge settlement commits."""
        for sbx_id in dict.fromkeys(sandbox_ids):
            with contextlib.suppress(SourdoughError, OSError, RuntimeError):
                await self._sandbox.destroy(sbx_id)

    async def _exec_metered_standing_check(
        self,
        *,
        handle: SandboxHandle,
        spec: SandboxSpec,
        chk: StandingCheck,
        task_id: str,
        session_id: str,
        agent_id: str,
        company_policy: CompanyPolicy,
        agent_policy: AgentPolicy,
        trace_id: str,
        cancel_token: CancellationToken | None,
        bypass_operating_budget: bool,
    ) -> tuple[ExecResult | None, BudgetReservationOutcome | None]:
        rate_micros = self._config.sandbox_compute_second_micros
        call_id = f"chk_{generate_uuidv7_str()}"
        window_date = utc_date_str(self._clock.now_utc())
        reserved_est = 0
        reserved = False
        effective_timeout = chk.timeout_seconds
        if rate_micros > 0 and not bypass_operating_budget:
            factor = self._sandbox.profile_billing_factor(spec)
            per_second = factor * Decimal(rate_micros)
            full_est = math.ceil(Decimal(chk.timeout_seconds) * per_second)
            min_viable = max(1, math.ceil(per_second))

            def _fit_micros(avail_micros: int) -> int | None:
                if per_second <= 0:
                    return None
                secs = min(chk.timeout_seconds, int(Decimal(avail_micros) // per_second))
                if secs < 1:
                    return None
                return math.ceil(Decimal(secs) * per_second)

            with self._db.write_tx() as tx:
                resv = reserve_operating_budget(
                    tx,
                    session_id=session_id,
                    task_id=task_id,
                    agent_id=agent_id,
                    call_id=call_id,
                    call_max_micros=full_est,
                    min_viable_micros=min_viable,
                    company_policy=company_policy,
                    agent_policy=agent_policy,
                    default_session_cost_cap=self._config.max_session_cost_micros,
                    trace_id=trace_id,
                    clock=self._clock,
                    fit_call_micros=_fit_micros,
                )
            if resv.kind != "reserved":
                return None, resv
            reserved_est = resv.reserved_micros
            if per_second > 0:
                effective_timeout = max(
                    1, min(chk.timeout_seconds, int(Decimal(reserved_est) // per_second))
                )
            window_date = resv.window_date or window_date
            reserved = True

        billed_micros: int | None = None
        try:
            res = await self._sandbox.exec(
                handle,
                chk.argv,
                cwd=chk.cwd,
                timeout_seconds=effective_timeout,
                cancel_token=cancel_token,
            )
            billed_micros = (
                math.ceil(res.billed_compute_seconds * Decimal(rate_micros))
                if rate_micros > 0
                else 0
            )
        finally:
            if reserved or (billed_micros is not None and billed_micros > 0):
                exact_cost = reserved_est if billed_micros is None else billed_micros
                with self._db.write_tx() as tx:
                    settle_operating_spend(
                        tx,
                        session_id=session_id,
                        agent_id=agent_id,
                        call_id=call_id,
                        exact_cost_micros=exact_cost,
                        window_date=window_date,
                        trace_id=trace_id,
                        clock=self._clock,
                        event_name="spend.sandbox.settled",
                    )
        return res, None

    def _build_pinned_check_workspace_files(
        self,
        *,
        pinned_main_sha: str,
        branch_ref: str,
    ) -> tuple[dict[str, bytes], dict[str, int]]:
        files: dict[str, bytes] = {}
        file_modes: dict[str, int] = {}
        for entry in self._git.tree_manifest(self._company_id, branch_ref):
            if not entry.path.startswith(".sourdough/"):
                files[entry.path] = self._git.read_file(self._company_id, branch_ref, entry.path)
                file_modes[entry.path] = entry.mode
        for entry in self._git.list_tree(self._company_id, pinned_main_sha, ".sourdough"):
            files[entry.path] = self._git.read_file(self._company_id, pinned_main_sha, entry.path)
            file_modes[entry.path] = entry.mode
        return files, file_modes

    @contextlib.asynccontextmanager
    async def _check_sandbox(
        self,
        session_id: str,
        spec: SandboxSpec,
        branch_ref: str,
        files: Mapping[str, bytes],
        file_modes: Mapping[str, int],
    ) -> AsyncIterator[SandboxHandle]:
        """Start each command from the pinned inputs, including after a mutating check."""
        sandbox_id = f"chk_{generate_uuidv7_str()}"
        self._active_check_sandboxes.add(sandbox_id)
        try:
            handle = await self._sandbox.create(sandbox_id, self._company_id, session_id, spec)
            await self._sandbox.sync_in(
                handle, files, (), target_head_sha=branch_ref, file_modes=file_modes
            )
            yield handle
        finally:
            try:
                await self._sandbox.destroy(sandbox_id)
            finally:
                self._active_check_sandboxes.discard(sandbox_id)

    def _check_cancelled_or_paused(
        self,
        *,
        cancel_token: CancellationToken | None,
        prefix: str,
        executed: int = 0,
        passed: int = 0,
        watched_globs: Sequence[str] = (),
        has_global: bool = False,
    ) -> StandingCheckRunResult | None:
        if cancel_token is not None and cancel_token.is_cancelled:
            return StandingCheckRunResult(
                executed,
                passed,
                failed_check=f"{prefix}: cancelled ({cancel_token.reason or 'cancelled'})",
                watched_globs=tuple(watched_globs),
                has_global=has_global,
                was_cancelled=True,
            )
        with self._db.read_conn() as ro:
            if get_company(ro).paused:
                if cancel_token is not None:
                    cancel_token.cancel("company_paused")
                return StandingCheckRunResult(
                    executed,
                    passed,
                    failed_check=f"{prefix}: cancelled (company_paused)",
                    watched_globs=tuple(watched_globs),
                    has_global=has_global,
                    was_cancelled=True,
                )
        return None

    async def run_standing_checks(
        self,
        *,
        pinned_main_sha: str,
        branch_ref: str,
        changed_paths: Sequence[str],
        sandbox_image: str,
        task_id: str,
        session_id: str,
        agent_id: str,
        company_policy: CompanyPolicy,
        agent_policy: AgentPolicy,
        trace_id: str,
        cancel_token: CancellationToken | None,
        bypass_operating_budget: bool,
    ) -> StandingCheckRunResult:
        """Run matching pinned-main checks and return structured check/budget/cancel outcome."""
        early_stop = self._check_cancelled_or_paused(
            cancel_token=cancel_token, prefix="standing_checks"
        )
        if early_stop is not None:
            return early_stop

        checks = load_pinned_main_checks(
            self._git, self._company_id, pinned_main_sha=pinned_main_sha
        )
        matching = [c for c in checks if check_matches_paths(c, changed_paths)]
        if not matching:
            return StandingCheckRunResult(0, 0)

        files, file_modes = self._build_pinned_check_workspace_files(
            pinned_main_sha=pinned_main_sha, branch_ref=branch_ref
        )
        eff_token = cancel_token if cancel_token is not None else CancellationToken()
        executed = 0
        passed = 0
        watched_globs: list[str] = []
        has_global = any(not c.path_globs for c in matching)
        spec = SandboxSpec(
            image=sandbox_image,
            max_vcpu=self._config.max_vcpu,
            max_memory_bytes=self._config.max_memory_bytes,
            max_disk_bytes=self._config.max_disk_bytes,
            max_pids=self._config.max_pids,
        )
        self._active_check_tokens.add(eff_token)
        try:
            for chk in matching:
                async with self._check_sandbox(
                    session_id, spec, branch_ref, files, file_modes
                ) as handle:
                    stop = self._check_cancelled_or_paused(
                        cancel_token=eff_token,
                        prefix=chk.name,
                        executed=executed,
                        passed=passed,
                        watched_globs=watched_globs,
                        has_global=has_global,
                    )
                    if stop is not None:
                        return stop
                    watched_globs.extend(chk.path_globs)
                    res, budget_out = await self._exec_metered_standing_check(
                        handle=handle,
                        spec=spec,
                        chk=chk,
                        task_id=task_id,
                        session_id=session_id,
                        agent_id=agent_id,
                        company_policy=company_policy,
                        agent_policy=agent_policy,
                        trace_id=trace_id,
                        cancel_token=eff_token,
                        bypass_operating_budget=bypass_operating_budget,
                    )
                if budget_out is not None or res is None:
                    return StandingCheckRunResult(
                        executed,
                        passed,
                        failed_check=chk.name,
                        watched_globs=tuple(watched_globs),
                        has_global=has_global,
                        budget_outcome=budget_out,
                    )
                if eff_token.is_cancelled:
                    return StandingCheckRunResult(
                        executed,
                        passed,
                        failed_check=f"{chk.name}: cancelled ({eff_token.reason or 'cancelled'})",
                        watched_globs=tuple(watched_globs),
                        has_global=has_global,
                        was_cancelled=True,
                    )
                executed += 1
                if res.exit_code != 0 or res.timed_out or res.cancelled:
                    detail_tag = ", timed out" if res.timed_out else ""
                    if res.cancelled:
                        detail_tag += ", cancelled"
                    detail = format_check_failure_output(res.stderr, res.stdout, self._scrubber)
                    return StandingCheckRunResult(
                        executed,
                        passed,
                        failed_check=f"{chk.name} (exit={res.exit_code}{detail_tag}): {detail}",
                        watched_globs=tuple(watched_globs),
                        has_global=has_global,
                    )
                passed += 1
        finally:
            self._active_check_tokens.discard(eff_token)
        return StandingCheckRunResult(
            executed, passed, watched_globs=tuple(watched_globs), has_global=has_global
        )


class GatedMergeFulfiller:
    """Executes fenced P1 `fulfillment_lease_epoch` landing for approved `gated_merge` proposals."""

    def __init__(
        self,
        *,
        company_id: str,
        db: CompanyDatabase,
        git: GitProvider,
        check_runner: StandingCheckRunner,
        config: RuntimeConfig,
        clock: Clock,
        scrubber: SecretScrubber | None = None,
        blob_store: BlobStore | None = None,
        fulfillment_heartbeat_interval_seconds: float | None = None,
    ) -> None:
        """Initialize fenced gated-merge fulfiller."""
        self._company_id = company_id
        self._db = db
        self._git = git
        self._check_runner = check_runner
        self._config = config
        self._clock = clock
        self._scrubber = scrubber or SecretScrubber()
        self._blob_store = blob_store
        self._fulfillment_heartbeat_interval = fulfillment_heartbeat_interval_seconds

    def _start_fulfillment_heartbeat(
        self,
        *,
        proposal_id: str,
        worker_id: str,
        lease_epoch: int,
        token: CancellationToken,
    ) -> asyncio.Task[None]:
        interval = (
            self._fulfillment_heartbeat_interval
            if self._fulfillment_heartbeat_interval is not None
            else max(1.0, min(self._config.lease_ttl_seconds / 3.0, 20.0))
        )

        async def _beat() -> None:
            while not token.is_cancelled:
                try:
                    await asyncio.wait_for(token.wait(), timeout=interval)
                except TimeoutError:
                    pass
                else:
                    return
                now = self._clock.now_utc()
                exp_iso = format_utc(now + timedelta(seconds=self._config.lease_ttl_seconds))
                with self._db.write_tx() as tx:
                    if get_company(tx).paused:
                        token.cancel("company_paused")
                        return
                    updated = tx.execute(
                        "UPDATE proposals SET fulfillment_lease_expires_at = ? "
                        "WHERE proposal_id = ? AND status = 'approved' "
                        "AND fulfillment_status = 'pending' "
                        "AND fulfillment_lease_holder = ? AND fulfillment_lease_epoch = ?;",
                        (exp_iso, proposal_id, worker_id, lease_epoch),
                    )
                if updated != 1:
                    token.cancel("fulfillment_lease_lost")
                    return

        return asyncio.create_task(_beat())

    def _claim_gated_fulfillment_in_tx(
        self,
        *,
        proposal_id: str,
        worker_id: str,
    ) -> (
        tuple[ProposalRecord, TaskRecord, str, str, str | None, AgentPolicy, CompanyPolicy, int]
        | None
    ):
        with self._db.write_tx() as tx:
            company = get_company(tx)
            if company.status != "active" or company.paused:
                return None
            prop = get_proposal(tx, proposal_id)
            if prop.status != "approved" or prop.fulfillment_status != "pending":
                return None
            task = get_task(tx, prop.task_id)
            if task.status != "waiting_human":
                return None
            agent = get_agent(tx, task.owner_agent_id)
            if agent.status != "active":
                return None
            now = self._clock.now_utc()
            now_iso = format_utc(now)
            lease_exp_iso = format_utc(now + timedelta(seconds=self._config.lease_ttl_seconds))
            epoch = prop.fulfillment_lease_epoch + 1
            claimed = tx.execute(
                "UPDATE proposals SET fulfillment_lease_holder = ?, "
                "fulfillment_lease_epoch = ?, fulfillment_lease_expires_at = ? "
                "WHERE proposal_id = ? AND status = 'approved' AND fulfillment_status = 'pending' "
                "AND fulfillment_lease_epoch = ? "
                "AND (fulfillment_lease_expires_at IS NULL OR fulfillment_lease_expires_at < ?);",
                (
                    worker_id,
                    epoch,
                    lease_exp_iso,
                    proposal_id,
                    prop.fulfillment_lease_epoch,
                    now_iso,
                ),
            )
            if claimed != 1:
                return None
            return (
                prop,
                task,
                agent.name,
                agent.slug,
                agent.sandbox_image,
                agent.policy,
                company.policy,
                epoch,
            )

    def _is_fulfillment_lease_valid(
        self, handle: SqlReadHandle | SqlWriteHandle, proposal_id: str, task: TaskRecord, epoch: int
    ) -> bool:
        now_iso = format_utc(self._clock.now_utc())
        live_comp = get_company(handle)
        if live_comp.status != "active" or live_comp.paused:
            return False
        if get_task(handle, task.task_id).status != "waiting_human":
            return False
        if get_agent(handle, task.owner_agent_id).status != "active":
            return False
        live_prop = get_proposal(handle, proposal_id)
        return (
            live_prop.status == "approved"
            and live_prop.fulfillment_status == "pending"
            and live_prop.fulfillment_lease_epoch == epoch
            and live_prop.fulfillment_lease_expires_at is not None
            and live_prop.fulfillment_lease_expires_at > now_iso
        )

    def _handle_stale(
        self,
        prop: ProposalRecord,
        task_id: str,
        epoch: int,
        trace_id: str,
        *,
        assignment_changed: bool = False,
    ) -> None:
        handle_stale_gated_merge(
            self._db,
            prop=prop,
            task_id=task_id,
            lease_epoch=epoch,
            assignment_changed=assignment_changed,
            config=self._config,
            trace_id=trace_id,
            clock=self._clock,
            scrubber=self._scrubber,
        )

    def _prepare_gated_check_ref(
        self,
        *,
        prop: ProposalRecord,
        task: TaskRecord,
        agent_name: str,
        agent_slug: str,
        lease_epoch: int,
        base_main_sha: str,
        live_main: str,
        approved_head: str,
        changed_paths: tuple[str, ...],
        trace_id: str,
    ) -> tuple[str, str | None] | None:
        if live_main == base_main_sha:
            return approved_head, None
        intervening = self._git.diff(self._company_id, base_main_sha, live_main)
        if paths_overlap_or_touch_checks(intervening.changed_paths, changed_paths, ()):
            self._handle_stale(prop, task.task_id, lease_epoch, trace_id)
            return None
        ephemeral = f"sourdough/check-{prop.proposal_id}-{lease_epoch}-{generate_uuidv7_str()}"
        self._git.create_branch(self._company_id, ephemeral, approved_head)
        try:
            combined = self._git.merge_into_branch(
                self._company_id,
                live_main,
                ephemeral,
                approved_head,
                author_name=agent_name,
                author_email=f"{agent_slug}@sourdough.local",
            )
        except BaseException:
            with contextlib.suppress(SourdoughError, OSError):
                self._git.delete_branch(self._company_id, ephemeral)
            raise
        if combined.has_conflicts:
            self._git.delete_branch(self._company_id, ephemeral)
            self._handle_stale(prop, task.task_id, lease_epoch, trace_id)
            return None
        return ephemeral, ephemeral

    async def _run_gated_checks_with_heartbeat(
        self,
        *,
        proposal_id: str,
        worker_id: str,
        lease_epoch: int,
        pinned_main_sha: str,
        check_ref: str,
        ephemeral_branch: str | None,
        changed_paths: tuple[str, ...],
        sandbox_image: str,
        task_id: str,
        session_id: str,
        agent_id: str,
        company_policy: CompanyPolicy,
        agent_policy: AgentPolicy,
        trace_id: str,
    ) -> tuple[StandingCheckRunResult, bool]:
        cancel_token = CancellationToken()
        heartbeat = self._start_fulfillment_heartbeat(
            proposal_id=proposal_id,
            worker_id=worker_id,
            lease_epoch=lease_epoch,
            token=cancel_token,
        )
        try:
            res = await self._check_runner.run_standing_checks(
                pinned_main_sha=pinned_main_sha,
                branch_ref=check_ref,
                changed_paths=changed_paths,
                sandbox_image=sandbox_image,
                task_id=task_id,
                session_id=session_id,
                agent_id=agent_id,
                company_policy=company_policy,
                agent_policy=agent_policy,
                trace_id=trace_id,
                cancel_token=cancel_token,
                bypass_operating_budget=True,
            )
        finally:
            cancel_token.cancel("checks_finished")
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            if ephemeral_branch is not None:
                with contextlib.suppress(SourdoughError, OSError):
                    self._git.delete_branch(self._company_id, ephemeral_branch)
        yielded = res.was_cancelled or cancel_token.reason in {
            "fulfillment_lease_lost",
            "company_paused",
        }
        return res, yielded

    def _settle_pre_landing_error_if_leased(
        self,
        *,
        prop: ProposalRecord,
        task: TaskRecord,
        epoch: int,
        error_msg: str,
    ) -> None:
        with self._db.write_tx() as tx:
            if not self._is_fulfillment_lease_valid(tx, prop.proposal_id, task, epoch):
                return
            fail_gated_merge_deadlock_in_tx(
                tx,
                prop=prop,
                task=task,
                lease_epoch=epoch,
                error_msg=error_msg,
                clock=self._clock,
                scrubber=self._scrubber,
            )

    def _persist_gated_pre_receipt(
        self,
        *,
        prop: ProposalRecord,
        task: TaskRecord,
        epoch: int,
        checks_run: int,
        checks_passed: int,
        receipt: MergeReceipt,
    ) -> bool:
        pre_receipt = receipt.model_copy(
            update={
                "checks_executed": checks_run,
                "checks_passed": checks_passed,
                "coverage_complete": True,
            }
        )
        with self._db.write_tx() as tx:
            if not self._is_fulfillment_lease_valid(tx, prop.proposal_id, task, epoch):
                return False
            append_session_event(
                tx,
                session_id=prop.session_id,
                event_type="merge_gate_receipt",
                provenance="internal_workspace",
                payload={
                    "merge_id": prop.proposal_id,
                    "receipt": json.loads(pre_receipt.model_dump_json()),
                },
                clock=self._clock,
            )
            return True

    def _can_publish(
        self,
        prop: ProposalRecord,
        task: TaskRecord,
        epoch: int,
        assignment: str | None,
        trace_id: str,
    ) -> bool:
        """Check the lease and approved scope together immediately before every Git attempt."""
        with self._db.read_conn() as ro:
            if not self._is_fulfillment_lease_valid(ro, prop.proposal_id, task, epoch):
                return False
            if not self._assignment_changed(ro, prop, assignment):
                return True
        self._handle_stale(prop, task.task_id, epoch, trace_id, assignment_changed=True)
        return False

    def _cas_land_gated_merge_round(
        self,
        *,
        prop: ProposalRecord,
        task: TaskRecord,
        agent_name: str,
        agent_slug: str,
        epoch: int,
        approved_head: str,
        assignment: str | None,
        initial_main: str,
        changed_paths: tuple[str, ...],
        watched_globs: Sequence[str],
        has_global_checks: bool,
        remaining_attempts: int,
        trace_id: str,
    ) -> tuple[str | None, str | None, int]:
        """Try CAS landing; return `(landed_sha, reverify_main_sha, attempts_used)`."""
        cur_main = initial_main
        attempts_used = 0
        while attempts_used < remaining_attempts:
            if not self._can_publish(prop, task, epoch, assignment, trace_id):
                return None, None, attempts_used
            attempts_used += 1
            try:
                sha = self._git.merge_branch(
                    self._company_id,
                    approved_head,
                    cur_main,
                    prop.proposal_id,
                    author_name=agent_name,
                    author_email=f"{agent_slug}@sourdough.local",
                    message=f"Approved gated merge {prop.proposal_id}: {task.title}",
                )
            except ConflictError as exc:
                if exc.code == "merge_conflict":
                    self._handle_stale(prop, task.task_id, epoch, trace_id)
                    return None, None, attempts_used
                if exc.code != "git_cas_conflict":
                    raise
                next_main = self._git.head_sha(self._company_id, "main")
                if next_main is None:
                    raise
                intervening = self._git.diff(self._company_id, cur_main, next_main)
                if paths_overlap_or_touch_checks(
                    intervening.changed_paths, changed_paths, (), has_global_checks=False
                ):
                    self._handle_stale(prop, task.task_id, epoch, trace_id)
                    return None, None, attempts_used
                if paths_overlap_or_touch_checks(
                    intervening.changed_paths,
                    changed_paths,
                    watched_globs,
                    has_global_checks=has_global_checks,
                ):
                    return None, next_main, attempts_used
                cur_main = next_main
            else:
                return sha, None, attempts_used
        return None, None, attempts_used

    @staticmethod
    def _parse_gated_action(prop: ProposalRecord) -> tuple[str, str, tuple[str, ...], str | None]:
        action = json.loads(prop.proposed_action_json)
        if not isinstance(action, dict):
            raise ValidationError("invalid_gated_action", "proposed_action_json must be object")
        return (
            str(action["base_main_sha"]),
            str(action["head_commit_sha"]),
            tuple(str(p) for p in action.get("changed_paths", [])),
            str(action["assignment_sha256"]) if "assignment_sha256" in action else None,
        )

    @staticmethod
    def _assignment_changed(
        ro: SqlReadHandle, prop: ProposalRecord, assignment: str | None
    ) -> bool:
        if has_active_dependents(ro, prop.task_id):
            return True
        if assignment is not None:
            return assignment_digest(get_task(ro, prop.task_id)) != assignment
        # Older proposals did not bind scope. A same-time edit is ambiguous.
        return (
            ro.fetchone(
                "SELECT 1 FROM audit_log WHERE event_name='task.updated' AND target_ref=? "
                "AND created_at>=? LIMIT 1;",
                (prop.task_id, prop.created_at),
            )
            is not None
        )

    async def _run_pre_landing_gated_round(
        self,
        *,
        prop: ProposalRecord,
        task: TaskRecord,
        agent_name: str,
        agent_slug: str,
        agent_sbx_img: str | None,
        agent_pol: AgentPolicy,
        comp_pol: CompanyPolicy,
        worker_id: str,
        epoch: int,
        base_main_sha: str,
        live_main: str,
        approved_head: str,
        assignment: str | None,
        changed_paths: tuple[str, ...],
        trace_id: str,
    ) -> tuple[StandingCheckRunResult, tuple[str, ...]] | None:
        # Return changed scope before spending check or rebase budget on the obsolete draft.
        if not self._can_publish(prop, task, epoch, assignment, trace_id):
            return None
        receipt = load_approved_merge_receipt(prop, task)
        # An approved file can be unchanged by this task. Pin it during both main-movement
        # checks without making it count as a changed file for standing checks.
        guarded_paths = (
            *changed_paths,
            *(ref.path for ref in receipt.artifact_refs if ref.path is not None),
        )
        prepared = self._prepare_gated_check_ref(
            prop=prop,
            task=task,
            agent_name=agent_name,
            agent_slug=agent_slug,
            lease_epoch=epoch,
            base_main_sha=base_main_sha,
            live_main=live_main,
            approved_head=approved_head,
            changed_paths=guarded_paths,
            trace_id=trace_id,
        )
        if prepared is None:
            return None
        check_ref, ephemeral_branch = prepared
        check_res, yielded = await self._run_gated_checks_with_heartbeat(
            proposal_id=prop.proposal_id,
            worker_id=worker_id,
            lease_epoch=epoch,
            pinned_main_sha=live_main,
            check_ref=check_ref,
            ephemeral_branch=ephemeral_branch,
            changed_paths=changed_paths,
            sandbox_image=agent_sbx_img or comp_pol.default_sandbox_image,
            task_id=task.task_id,
            session_id=prop.session_id,
            agent_id=task.owner_agent_id,
            company_policy=comp_pol,
            agent_policy=agent_pol,
            trace_id=trace_id,
        )
        if yielded:
            return None
        if check_res.failed_check is not None:
            self._settle_pre_landing_error_if_leased(
                prop=prop,
                task=task,
                epoch=epoch,
                error_msg=f"Approved merge failed standing check: {check_res.failed_check}",
            )
            return None
        validate_artifact_refs(
            receipt.artifact_refs,
            company_id=self._company_id,
            git=self._git,
            blob_store=self._blob_store,
            commit_sha=approved_head,
        )
        if not self._persist_gated_pre_receipt(
            prop=prop,
            receipt=receipt,
            task=task,
            epoch=epoch,
            checks_run=check_res.checks_run,
            checks_passed=check_res.checks_passed,
        ):
            return None
        return check_res, guarded_paths

    async def _finish_landed_gated_merge(
        self,
        *,
        prop: ProposalRecord,
        task: TaskRecord,
        commit_sha: str,
        trace_id: str,
        checks_executed: int | None = None,
        checks_passed: int | None = None,
    ) -> str:
        _, retired_sbx = complete_gated_merge_db(
            self._db,
            prop=prop,
            task=task,
            commit_sha=commit_sha,
            trace_id=trace_id,
            clock=self._clock,
            checks_executed=checks_executed,
            checks_passed=checks_passed,
            scrubber=self._scrubber,
            wait_output=WaitOutput(self._config, self._blob_store, self._company_id),
        )
        await self._check_runner.destroy_sandboxes(retired_sbx)
        self._git.delete_branch(self._company_id, task.git_branch)
        return commit_sha

    async def fulfill_approved_gated_merge(
        self,
        *,
        proposal_id: str,
        worker_id: str,
        trace_id: str,
    ) -> str | None:
        """Execute fenced P1 gated-merge fulfillment for an approved `gated_merge` Proposal."""
        claimed = self._claim_gated_fulfillment_in_tx(proposal_id=proposal_id, worker_id=worker_id)
        if claimed is None:
            return None
        prop, task, agent_name, agent_slug, agent_sbx_img, agent_pol, comp_pol, epoch = claimed
        pre_landing_errs = (
            SourdoughError,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            LookupError,
        )
        try:
            base_main_sha, approved_head, changed_paths, assignment = self._parse_gated_action(prop)
        except pre_landing_errs as exc:
            self._settle_pre_landing_error_if_leased(
                prop=prop,
                task=task,
                epoch=epoch,
                error_msg=f"Malformed approved merge proposal payload: {exc}",
            )
            return None

        existing_sha = find_merge_commit_complete(
            self._git, self._company_id, proposal_id, base_main_sha
        )
        if existing_sha is not None:
            return await self._finish_landed_gated_merge(
                prop=prop, task=task, commit_sha=existing_sha, trace_id=trace_id
            )

        remaining_cas = max(1, self._config.max_cas_retries)
        live_main = self._git.head_sha(self._company_id, "main") or base_main_sha
        while remaining_cas > 0:
            try:
                verified = await self._run_pre_landing_gated_round(
                    prop=prop,
                    task=task,
                    agent_name=agent_name,
                    agent_slug=agent_slug,
                    agent_sbx_img=agent_sbx_img,
                    agent_pol=agent_pol,
                    comp_pol=comp_pol,
                    worker_id=worker_id,
                    epoch=epoch,
                    base_main_sha=base_main_sha,
                    live_main=live_main,
                    approved_head=approved_head,
                    assignment=assignment,
                    changed_paths=changed_paths,
                    trace_id=trace_id,
                )
            except pre_landing_errs as exc:
                self._settle_pre_landing_error_if_leased(
                    prop=prop,
                    task=task,
                    epoch=epoch,
                    error_msg=f"Approved merge fulfillment error: {exc}",
                )
                return None
            if verified is None:
                return None
            check_res, guarded_paths = verified

            try:
                landed_sha, reverify_main, used = self._cas_land_gated_merge_round(
                    prop=prop,
                    task=task,
                    agent_name=agent_name,
                    agent_slug=agent_slug,
                    epoch=epoch,
                    approved_head=approved_head,
                    assignment=assignment,
                    initial_main=live_main,
                    changed_paths=guarded_paths,
                    watched_globs=check_res.watched_globs,
                    has_global_checks=check_res.has_global,
                    remaining_attempts=remaining_cas,
                    trace_id=trace_id,
                )
            except pre_landing_errs as exc:
                return await self._reconcile_or_settle_cas_error(
                    prop=prop,
                    task=task,
                    epoch=epoch,
                    base_main_sha=base_main_sha,
                    check_res=check_res,
                    trace_id=trace_id,
                    error=exc,
                    probe_errs=pre_landing_errs,
                )
            remaining_cas -= used
            if landed_sha is not None:
                return await self._finish_landed_gated_merge(
                    prop=prop,
                    task=task,
                    commit_sha=landed_sha,
                    trace_id=trace_id,
                    checks_executed=check_res.checks_run,
                    checks_passed=check_res.checks_passed,
                )
            if reverify_main is None:
                break
            live_main = reverify_main

        self._settle_stale_if_leased(prop=prop, task=task, epoch=epoch, trace_id=trace_id)
        return None

    def _settle_stale_if_leased(
        self, *, prop: ProposalRecord, task: TaskRecord, epoch: int, trace_id: str
    ) -> None:
        with self._db.read_conn() as ro:
            still_valid = self._is_fulfillment_lease_valid(ro, prop.proposal_id, task, epoch)
        if still_valid:
            self._handle_stale(prop, task.task_id, epoch, trace_id)

    async def _reconcile_or_settle_cas_error(
        self,
        *,
        prop: ProposalRecord,
        task: TaskRecord,
        epoch: int,
        base_main_sha: str,
        check_res: StandingCheckRunResult,
        trace_id: str,
        error: Exception,
        probe_errs: tuple[type[Exception], ...],
    ) -> str | None:
        try:
            maybe_sha = find_merge_commit_complete(
                self._git, self._company_id, prop.proposal_id, base_main_sha
            )
        except probe_errs:
            return None
        if maybe_sha is not None:
            return await self._finish_landed_gated_merge(
                prop=prop,
                task=task,
                commit_sha=maybe_sha,
                trace_id=trace_id,
                checks_executed=check_res.checks_run,
                checks_passed=check_res.checks_passed,
            )
        self._settle_pre_landing_error_if_leased(
            prop=prop,
            task=task,
            epoch=epoch,
            error_msg=f"Approved merge landing error: {error}",
        )
        return None

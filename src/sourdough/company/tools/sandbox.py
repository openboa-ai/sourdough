"""L4 lazy air-gapped `SandboxExecTool` with compute metering, `/blobs` bridge, and CBSE diff."""

from __future__ import annotations

import contextlib
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from sourdough.company.agents import get_agent
from sourdough.company.tasks import get_task
from sourdough.company.tools.base import (
    BaseCompanyTool,
    CachedSandboxState,
    assert_live_session_lease,
    assert_work_owner,
    assigned_workspace_ref,
    int_arg,
    str_arg,
)
from sourdough.foundation.clock import format_utc, utc_date_str, utc_month_start_str
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    SourdoughError,
    ValidationError,
)
from sourdough.foundation.ids import generate_uuidv7_str, new_id
from sourdough.foundation.ports import (
    BlobMount,
    FileChange,
    SandboxHandle,
    SandboxSpec,
    ToolContext,
    ToolOutcome,
)
from sourdough.foundation.types import (
    AgentPolicy,
    CompanyPolicy,
    Provenance,
    canonical_json_dumps,
    sha256_hex,
)
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.session_budget import (
    CONTENTION_DEFERRAL_WAIT_SPEC_JSON,
    reserve_operating_budget,
    settle_operating_spend,
)
from sourdough.runtime.sessions import (
    park_session_queued,
    session_has_untrusted_external,
)
from sourdough.security.audit import append_audit_event
from sourdough.security.policy import classify_workspace_path

if TYPE_CHECKING:
    from sourdough.company.tasks import TaskRecord
    from sourdough.foundation.types import JsonObject, JsonValue
    from sourdough.security.budget import BudgetReservationOutcome


@dataclass(frozen=True, slots=True)
class _SandboxSource:
    """One resolved input determines capture, lifetime and the evidence returned to the agent."""

    workspace: Literal["draft", "main", "commit", "private"]
    revision: str

    @property
    def disposable(self) -> bool:
        """Explicit revisions are single-use regardless of command outcome."""
        return self.workspace in {"main", "commit"}

    def evidence(self) -> JsonObject:
        """Identify the Git input separately from any later captured write."""
        result: dict[str, JsonValue] = {
            "workspace": self.workspace,
            "input_commit_sha": self.revision,
        }
        if self.disposable:
            result["edits"] = "discarded"
        return result


class SandboxExecTool(BaseCompanyTool):
    """Lazy air-gapped compute execution with `/blobs` bridge, metering, and CBSE `capture_diff`."""

    def _untrusted_sbx_set(self) -> set[str]:
        existing: set[str] | None = getattr(self, "_untrusted_sandbox_ids", None)
        if existing is None:
            existing = set()
            self._untrusted_sandbox_ids = existing
        return existing

    def _evict_sandboxes(self, sandbox_ids: tuple[str, ...]) -> None:
        """Never allow a discarded copy to re-enter the session cache."""
        untrusted_ids = self._untrusted_sbx_set()
        for sbx_id in sandbox_ids:
            untrusted_ids.discard(sbx_id)
        cache = self.deps.active_sandboxes
        if cache is not None:
            for sid, state in list(cache.items()):
                if state.handle.sandbox_id in sandbox_ids:
                    cache.pop(sid, None)

    async def _reset_session_sandbox(self, ctx: ToolContext, sandbox_id: str) -> None:
        with self.deps.db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET sandbox_id = NULL, sandbox_created_at = NULL "
                "WHERE session_id = ? AND sandbox_id = ?;",
                (ctx.session_id, sandbox_id),
            )
        self._evict_sandboxes((sandbox_id,))
        try:
            await self.deps.sandbox.destroy(sandbox_id)
        except (OSError, RuntimeError) as exc:
            raise ServiceUnavailableError(
                "sandbox_teardown_unconfirmed",
                "Sandbox removal was not confirmed. The discarded copy will not be reused.",
            ) from exc

    def _park_scope_on_budget_exhaustion(
        self,
        *,
        ctx: ToolContext,
        res_out: BudgetReservationOutcome,
    ) -> tuple[str, ...]:
        now = self.deps.clock.now_utc()
        now_iso = format_utc(now)
        if res_out.kind == "contention_backoff":
            with self.deps.db.write_tx() as tx:
                row = tx.fetchone(
                    "SELECT sandbox_id FROM sessions WHERE session_id = ?;",
                    (ctx.session_id,),
                )
                sbx_id = str(row["sandbox_id"]) if (row is not None and row["sandbox_id"]) else None
                parked = park_session_queued(
                    tx,
                    session_id=ctx.session_id,
                    not_before_at=res_out.defer_until_utc,
                    expected_lease_epoch=ctx.lease_epoch,
                    clock=self.deps.clock,
                )
                if parked:
                    tx.execute(
                        "UPDATE sessions SET wait_spec_json = ? WHERE session_id = ?;",
                        (CONTENTION_DEFERRAL_WAIT_SPEC_JSON, ctx.session_id),
                    )
            return (sbx_id,) if (parked and sbx_id is not None) else ()

        if res_out.kind not in {
            "company_daily_exhausted",
            "company_monthly_exhausted",
            "agent_daily_exhausted",
        }:
            return ()

        scope_agent = ctx.agent_id if res_out.kind == "agent_daily_exhausted" else None
        wait_spec = canonical_json_dumps({"deferral_kind": res_out.kind})
        where = (
            "status = 'running'" if scope_agent is None else "agent_id = ? AND status = 'running'"
        )
        sel_params: tuple[str, ...] = () if scope_agent is None else (scope_agent,)
        upd_params: tuple[str | None, ...] = (
            (wait_spec, res_out.defer_until_utc, now_iso)
            if scope_agent is None
            else (wait_spec, res_out.defer_until_utc, now_iso, scope_agent)
        )
        with self.deps.db.write_tx() as tx:
            rows = tx.fetch_bounded(
                f"SELECT sandbox_id FROM sessions WHERE {where};", sel_params, max_rows=500
            ).items
            tx.execute(
                "UPDATE sessions SET status = 'queued', lease_holder = NULL, "
                "lease_expires_at = NULL, sandbox_id = NULL, sandbox_created_at = NULL, "
                f"lease_epoch = lease_epoch + 1, wait_spec_json = ?, not_before_at = ?, "
                f"updated_at = ? WHERE {where};",
                upd_params,
            )
            append_audit_event(
                tx,
                actor_type="system",
                actor_id="sandbox_exec",
                event_name=f"operating_budget.{res_out.kind}",
                target_ref=ctx.session_id,
                outcome="denied",
                trace_id=ctx.trace_id,
                clock=self.deps.clock,
                details={"defer_until_utc": res_out.defer_until_utc},
            )
            if res_out.kind == "company_monthly_exhausted":
                month_str = utc_month_start_str(now)
                dedupe_key = f"critical:operating_budget.monthly_exhausted:{month_str[:7]}"
                existing = tx.fetchone(
                    "SELECT finding_id FROM findings WHERE dedupe_key = ? "
                    "AND status = 'open' LIMIT 1;",
                    (dedupe_key,),
                )
                if existing is None:
                    tx.execute(
                        "INSERT INTO findings ("
                        "finding_id, kind, dedupe_key, title, summary, evidence_refs_json, "
                        "status, created_at, updated_at"
                        ") VALUES (?, 'anomaly', ?, ?, ?, ?, 'open', ?, ?);",
                        (
                            new_id("finding"),
                            dedupe_key,
                            f"Company monthly operating budget exhausted ({month_str[:7]})",
                            "Company monthly operating budget exhausted during sandbox compute.",
                            canonical_json_dumps([ctx.session_id]),
                            now_iso,
                            now_iso,
                        ),
                    )
        return tuple(str(r["sandbox_id"]) for r in rows if r["sandbox_id"] is not None)

    async def _reserve_compute_budget(
        self,
        *,
        ctx: ToolContext,
        spec: SandboxSpec,
        timeout_s: int,
        company_policy: CompanyPolicy,
        agent_policy: AgentPolicy,
    ) -> tuple[str, str, int, int, bool]:
        """Reserve fitted budget; commit recovery BEFORE raising structured denial."""
        call_id = f"sbx_{generate_uuidv7_str()}"
        rate_micros = self.deps.config.sandbox_compute_second_micros
        window_date = utc_date_str(self.deps.clock.now_utc())
        if rate_micros <= 0:
            return call_id, window_date, 0, timeout_s, False
        factor = self.deps.sandbox.profile_billing_factor(spec)
        per_second = factor * Decimal(rate_micros)
        full_est = math.ceil(Decimal(timeout_s) * per_second)
        min_viable = max(1, math.ceil(per_second))

        def _fit_micros(avail_micros: int) -> int | None:
            if per_second <= 0:
                return None
            secs = min(timeout_s, int(Decimal(avail_micros) // per_second))
            if secs < 1:
                return None
            return math.ceil(Decimal(secs) * per_second)

        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            res_out = reserve_operating_budget(
                tx,
                session_id=ctx.session_id,
                task_id=ctx.task_id,
                agent_id=ctx.agent_id,
                call_id=call_id,
                call_max_micros=full_est,
                min_viable_micros=min_viable,
                company_policy=company_policy,
                agent_policy=agent_policy,
                default_session_cost_cap=self.deps.config.max_session_cost_micros,
                trace_id=ctx.trace_id,
                clock=self.deps.clock,
                fit_call_micros=_fit_micros,
            )
        # Transaction committed above so any crash-recovered prior reservation stays settled!
        if res_out.kind != "reserved":
            retired = self._park_scope_on_budget_exhaustion(ctx=ctx, res_out=res_out)
            self._evict_sandboxes(retired)
            for sandbox_id in dict.fromkeys(retired):
                with contextlib.suppress(SourdoughError, OSError, RuntimeError):
                    await self.deps.sandbox.destroy(sandbox_id)
            raise ConflictError(
                res_out.kind,
                f"Operating budget blocked sandbox_exec ({res_out.kind}).",
                details={
                    "budget_kind": res_out.kind,
                    "remaining_micros": res_out.remaining_micros,
                    "defer_until_utc": res_out.defer_until_utc,
                },
            )
        effective_timeout = (
            max(1, min(timeout_s, int(Decimal(res_out.reserved_micros) // per_second)))
            if per_second > 0
            else timeout_s
        )
        return (
            call_id,
            (res_out.window_date or window_date),
            res_out.reserved_micros,
            effective_timeout,
            True,
        )

    def _settle_compute_budget(
        self,
        *,
        ctx: ToolContext,
        call_id: str,
        window_date: str,
        exact_cost_micros: int,
        event_name: str,
    ) -> None:
        with self.deps.db.write_tx() as tx:
            settle_operating_spend(
                tx,
                session_id=ctx.session_id,
                agent_id=ctx.agent_id,
                call_id=call_id,
                exact_cost_micros=exact_cost_micros,
                window_date=window_date,
                trace_id=ctx.trace_id,
                clock=self.deps.clock,
                event_name=event_name,
            )

    def _release_reservation_if_needed(
        self, *, ctx: ToolContext, call_id: str, window_date: str, reserved: bool
    ) -> None:
        if reserved:
            self._settle_compute_budget(
                ctx=ctx,
                call_id=call_id,
                window_date=window_date,
                exact_cost_micros=0,
                event_name="spend.sandbox.released",
            )

    def _parse_exec_arguments(
        self, arguments: JsonObject
    ) -> tuple[list[str], str, int, list[str], list[str]]:
        argv_raw = arguments.get("argv")
        if (
            not isinstance(argv_raw, list)
            or not argv_raw
            or not all(isinstance(a, str) and a for a in argv_raw)
        ):
            raise ValidationError(
                "invalid_argv", "sandbox_exec requires non-empty list of strings."
            )
        cwd = str_arg(arguments, "cwd", "/workspace")
        timeout_s = max(1, min(int_arg(arguments, "timeout_seconds", 120), 900))
        raw_inputs = arguments.get("input_blob_ids")
        input_blob_ids = (
            [str(b) for b in raw_inputs if isinstance(b, str) and b.strip()]
            if isinstance(raw_inputs, list)
            else []
        )
        raw_exports = arguments.get("export_paths")
        export_paths = (
            [str(p) for p in raw_exports if isinstance(p, str) and p.strip()]
            if isinstance(raw_exports, list)
            else []
        )
        return list(argv_raw), cwd, timeout_s, input_blob_ids, export_paths

    @staticmethod
    def _parse_ref(arguments: JsonObject) -> str | None:
        """Reject invalid selectors before a command can fall back to writable execution."""
        if "ref" not in arguments:
            return None
        ref = arguments["ref"]
        if not isinstance(ref, str) or not re.fullmatch(r"main|[0-9a-f]{40}", ref):
            raise ValidationError(
                "invalid_sandbox_ref",
                "Use ref='main' or a full lowercase commit SHA.",
            )
        return ref

    def _assert_ready_for_dispatch(self, ctx: ToolContext) -> None:
        if ctx.cancel_token is not None and ctx.cancel_token.is_cancelled:
            raise ConflictError(
                "sandbox_exec_cancelled",
                ctx.cancel_token.reason or "sandbox_exec cancelled before dispatch.",
            )
        with self.deps.db.read_conn() as ro:
            assert_live_session_lease(ro, ctx, clock=self.deps.clock)

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Provision/sync lazy sandbox, run `argv`, settle compute, and commit CBSE diffs."""
        if ctx.isolation_scope == "workspace_blind":
            raise AuthorizationError(
                "sandbox_exec_scope_denied",
                "workspace_blind sessions cannot invoke sandbox_exec.",
            )
        argv, cwd, timeout_s, input_blob_ids, export_paths = self._parse_exec_arguments(arguments)
        ref = self._parse_ref(arguments)
        with self.deps.db.read_conn() as ro:
            if ref is not None:
                assert_work_owner(ro, ctx, company_id=self.deps.company_id, clock=self.deps.clock)
            else:
                assert_live_session_lease(ro, ctx, clock=self.deps.clock)
            company = get_company(ro)
            agent = get_agent(ro, ctx.agent_id)
            if agent.status != "active":
                raise ConflictError("agent_not_active", f"Agent '{agent.slug}' is not active.")
            task = get_task(ro, ctx.task_id)
            session_untrusted = session_has_untrusted_external(ro, ctx.session_id)

        spec = SandboxSpec(
            image=agent.sandbox_image or company.policy.default_sandbox_image,
            max_vcpu=self.deps.config.max_vcpu,
            max_memory_bytes=self.deps.config.max_memory_bytes,
            max_disk_bytes=self.deps.config.max_disk_bytes,
            max_pids=self.deps.config.max_pids,
        )
        (
            call_id,
            window_date,
            est_micros,
            eff_timeout,
            reserved,
        ) = await self._reserve_compute_budget(
            ctx=ctx,
            spec=spec,
            timeout_s=timeout_s,
            company_policy=company.policy,
            agent_policy=agent.policy,
        )
        try:
            cached, mounted_untrusted, source = await self._ensure_synced_sandbox(
                ctx=ctx,
                spec=spec,
                task=task,
                ref=ref,
                input_blob_ids=input_blob_ids,
            )
        except BaseException:
            self._release_reservation_if_needed(
                ctx=ctx, call_id=call_id, window_date=window_date, reserved=reserved
            )
            raise

        has_untrusted = (
            session_untrusted
            or mounted_untrusted
            or cached.handle.sandbox_id in self._untrusted_sbx_set()
        )
        result_provenance: Provenance = (
            "untrusted_external" if has_untrusted else "internal_workspace"
        )

        rate_micros = self.deps.config.sandbox_compute_second_micros
        billed_micros: int | None = None
        discard = True
        try:
            try:
                exec_res = await self.deps.sandbox.exec(
                    cached.handle,
                    argv,
                    cwd=cwd,
                    env_non_secret={},
                    timeout_seconds=eff_timeout,
                    cancel_token=ctx.cancel_token,
                )
                billed_micros = (
                    math.ceil(exec_res.billed_compute_seconds * Decimal(rate_micros))
                    if rate_micros > 0
                    else 0
                )
            finally:
                if reserved:
                    self._settle_compute_budget(
                        ctx=ctx,
                        call_id=call_id,
                        window_date=window_date,
                        exact_cost_micros=(est_micros if billed_micros is None else billed_micros),
                        event_name="spend.sandbox.settled",
                    )

            changed_files: list[str] = []
            new_head: str | None = None
            exported_refs: list[JsonValue] = []
            if not exec_res.timed_out and not exec_res.cancelled:
                discard = source.disposable
                changed_files, new_head, exported_refs = await self._capture_and_export_outputs(
                    ctx=ctx,
                    cached=cached,
                    company_policy=company.policy,
                    agent_policy=agent.policy,
                    agent_name=agent.name,
                    agent_slug=agent.slug,
                    task_branch=task.git_branch if source.workspace == "draft" else None,
                    argv0=argv[0],
                    export_paths=export_paths,
                    has_untrusted_inputs=has_untrusted,
                )
        finally:
            if discard:
                await self._reset_session_sandbox(ctx, cached.handle.sandbox_id)
        return ToolOutcome(
            payload={
                **source.evidence(),
                "exit_code": exec_res.exit_code,
                "stdout": self.deps.scrubber.scrub_text(exec_res.stdout),
                "stderr": self.deps.scrubber.scrub_text(exec_res.stderr),
                "timed_out": exec_res.timed_out,
                "cancelled": exec_res.cancelled,
                "changed_files": changed_files,
                "head_commit_sha": new_head,
                "exported_blobs": exported_refs,
            },
            provenance=result_provenance,
        )

    async def _resync_scrubbed_files(
        self,
        *,
        ctx: ToolContext,
        cached: CachedSandboxState,
        raw_changes: tuple[FileChange, ...],
        clean_changes: list[FileChange],
        new_head: str,
    ) -> None:
        scrubbed_sync: dict[str, bytes] = {}
        scrubbed_modes: dict[str, int] = {}
        for raw_c, clean_c in zip(raw_changes, clean_changes, strict=True):
            if (
                not clean_c.delete
                and raw_c.content is not None
                and clean_c.content is not None
                and clean_c.content != raw_c.content
            ):
                scrubbed_sync[clean_c.path] = clean_c.content
                scrubbed_modes[clean_c.path] = 0o100755 if clean_c.executable else 0o100644
        if not scrubbed_sync:
            return
        try:
            await self.deps.sandbox.sync_in(
                cached.handle,
                scrubbed_sync,
                (),
                target_head_sha=new_head,
                readonly_blobs=(),
                file_modes=scrubbed_modes,
            )
        except BaseException:
            await self._reset_session_sandbox(ctx, cached.handle.sandbox_id)
            raise

    async def _capture_and_export_outputs(
        self,
        *,
        ctx: ToolContext,
        cached: CachedSandboxState,
        company_policy: CompanyPolicy,
        agent_policy: AgentPolicy,
        agent_name: str,
        agent_slug: str,
        task_branch: str | None,
        argv0: str,
        export_paths: list[str],
        has_untrusted_inputs: bool = False,
    ) -> tuple[list[str], str | None, list[JsonValue]]:
        """Atomically capture CBSE workspace diffs against `cached.synced_sha` & export blobs."""
        changed_files: list[str] = []
        new_head: str | None = None
        if ctx.isolation_scope == "standard" and task_branch is not None:
            wdiff = await self.deps.sandbox.capture_diff(
                cached.handle,
                cached.baseline,
                baseline_modes=cached.baseline_modes,
                max_file_bytes=self.deps.config.max_file_bytes,
                max_commit_diff_bytes=self.deps.config.max_commit_diff_bytes,
                max_diff_entries=self.deps.config.max_commit_diff_entries,
                max_scan_entries=self.deps.config.max_sandbox_scan_entries,
            )
            denied_paths = [
                c.path
                for c in wdiff.changes
                if classify_workspace_path(
                    normalized_path=c.path,
                    acting_agent_slug=ctx.agent_slug,
                    company_policy=company_policy,
                    agent_policy=agent_policy,
                    is_delete=c.delete,
                )
                == "hard_denied"
            ]
            all_rejected = tuple(dict.fromkeys([*wdiff.rejected_paths, *denied_paths]))
            if all_rejected:
                await self._reset_session_sandbox(ctx, cached.handle.sandbox_id)
                raise AuthorizationError(
                    "sandbox_diff_rejected",
                    "Sandbox diff rejected atomically due to forbidden or invalid paths: "
                    f"{', '.join(all_rejected)}",
                    details={"rejected_paths": list(all_rejected)},
                )
            changes = [
                FileChange(
                    path=c.path,
                    content=(
                        self.deps.scrubber.scrub_bytes(c.content) if c.content is not None else None
                    ),
                    delete=c.delete,
                    executable=c.executable,
                )
                for c in wdiff.changes
            ]
            if changes:
                with self.deps.db.read_conn() as ro:
                    assert_live_session_lease(ro, ctx, clock=self.deps.clock)
                try:
                    new_head = self.deps.git.commit_tree(
                        self.deps.company_id,
                        task_branch,
                        cached.synced_sha,
                        changes,
                        author_name=agent_name,
                        author_email=f"{agent_slug}@sourdough.local",
                        message=self.deps.scrubber.scrub_text(f"Sandbox exec changes ({argv0})"),
                        max_file_bytes=self.deps.config.max_file_bytes,
                        max_commit_diff_bytes=self.deps.config.max_commit_diff_bytes,
                    )
                except ConflictError:
                    await self._reset_session_sandbox(ctx, cached.handle.sandbox_id)
                    raise
                await self._resync_scrubbed_files(
                    ctx=ctx,
                    cached=cached,
                    raw_changes=wdiff.changes,
                    clean_changes=changes,
                    new_head=new_head,
                )
                changed_files = [c.path for c in changes]
                cached.synced_sha = new_head
                manifest = self.deps.git.tree_manifest(self.deps.company_id, new_head)
                cached.tree_blob_shas = {e.path: e.blob_sha for e in manifest}
                for c in changes:
                    if c.delete:
                        cached.baseline.pop(c.path, None)
                        cached.baseline_modes.pop(c.path, None)
                    elif c.content is not None:
                        cached.baseline[c.path] = sha256_hex(c.content)
                        cached.baseline_modes[c.path] = 0o100755 if c.executable else 0o100644

        exported_refs: list[JsonValue] = []
        if export_paths:
            with self.deps.db.read_conn() as ro:
                has_untrusted = has_untrusted_inputs or session_has_untrusted_external(
                    ro, ctx.session_id
                )
            blob_prov: Provenance = "untrusted_external" if has_untrusted else "internal_workspace"
            files_out = await self.deps.sandbox.export_blobs(
                cached.handle,
                export_paths,
                max_blob_bytes=self.deps.config.max_blob_bytes,
            )
            for f in files_out:
                scrubbed_blob = self.deps.scrubber.scrub_bytes(f.data)
                meta = self.deps.blob_store.put(
                    self.deps.company_id,
                    scrubbed_blob,
                    tier="artifacts",
                    content_type="application/octet-stream",
                    provenance=blob_prov,
                    created_at=format_utc(self.deps.clock.now_utc()),
                    max_blob_bytes=self.deps.config.max_blob_bytes,
                    max_company_blob_bytes=self.deps.config.max_company_blob_bytes,
                )
                exported_refs.append(
                    {
                        "path": f.path,
                        "blob_id": meta.blob_id,
                        "size_bytes": meta.size_bytes,
                        "sha256": meta.sha256,
                    }
                )
        return changed_files, new_head, exported_refs

    def _resolve_snapshot(
        self,
        ctx: ToolContext,
        task: TaskRecord,
        *,
        ref: str | None,
    ) -> _SandboxSource:
        if ref is not None:
            revision = self.deps.git.head_sha(self.deps.company_id, ref)
            if revision is None:
                raise NotFoundError("git_ref_not_found", f"Git ref not found: {ref}")
            return _SandboxSource("main" if ref == "main" else "commit", revision)
        if ctx.isolation_scope == "read_only":
            with self.deps.db.read_conn() as ro:
                assigned = assigned_workspace_ref(ro, ctx)
            if assigned:
                return _SandboxSource("private", assigned)
        if task.review_branch is not None:
            sha = self.deps.git.head_sha(self.deps.company_id, task.review_branch)
            if sha is None:
                raise NotFoundError(
                    "review_branch_not_found",
                    f"Peer-review target branch '{task.review_branch}' no longer exists.",
                )
            return _SandboxSource("private", sha)
        head = self.deps.git.head_sha(self.deps.company_id, task.git_branch)
        return _SandboxSource(
            "draft" if ctx.isolation_scope == "standard" else "private",
            head or task.base_commit_sha,
        )

    def _build_sync_delta(
        self,
        *,
        hydrated_sha: str,
        existing: CachedSandboxState | None,
    ) -> tuple[
        dict[str, bytes],
        dict[str, int],
        tuple[str, ...],
        dict[str, str],
        dict[str, int],
        dict[str, str],
    ]:
        """Compute minimal delta files/deletions and next verified manifest for `hydrated_sha`."""
        if existing is not None and existing.synced_sha == hydrated_sha:
            return (
                {},
                {},
                (),
                dict(existing.baseline),
                dict(existing.baseline_modes),
                dict(existing.tree_blob_shas),
            )
        manifest = self.deps.git.tree_manifest(self.deps.company_id, hydrated_sha)
        prev_blobs = existing.tree_blob_shas if existing is not None else {}
        prev_modes = existing.baseline_modes if existing is not None else {}
        prev_baseline = existing.baseline if existing is not None else {}
        delta_files: dict[str, bytes] = {}
        delta_modes: dict[str, int] = {}
        next_baseline: dict[str, str] = {}
        next_modes: dict[str, int] = {}
        next_blobs: dict[str, str] = {}
        for entry in manifest:
            next_blobs[entry.path] = entry.blob_sha
            next_modes[entry.path] = entry.mode
            if (
                existing is not None
                and prev_blobs.get(entry.path) == entry.blob_sha
                and prev_modes.get(entry.path) == entry.mode
                and entry.path in prev_baseline
            ):
                next_baseline[entry.path] = prev_baseline[entry.path]
                continue
            data = self.deps.git.read_file(self.deps.company_id, hydrated_sha, entry.path)
            delta_files[entry.path] = data
            delta_modes[entry.path] = entry.mode
            next_baseline[entry.path] = sha256_hex(data)
        deleted_paths = tuple(sorted(set(prev_baseline) - set(next_baseline)))
        return delta_files, delta_modes, deleted_paths, next_baseline, next_modes, next_blobs

    async def _provision_new_sandbox(self, ctx: ToolContext, spec: SandboxSpec) -> SandboxHandle:
        sbx_id = f"sbx_{generate_uuidv7_str()}"
        now_iso = format_utc(self.deps.clock.now_utc())
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            updated = tx.execute(
                "UPDATE sessions SET sandbox_id = ?, sandbox_created_at = ?, updated_at = ? "
                "WHERE session_id = ? AND status = 'running' AND lease_epoch = ?;",
                (sbx_id, now_iso, now_iso, ctx.session_id, ctx.lease_epoch),
            )
            if updated != 1:
                raise ConflictError(
                    "session_lease_lost",
                    f"Session '{ctx.session_id}' lost lease before provisioning sandbox.",
                )
        try:
            return await self.deps.sandbox.create(
                sbx_id, self.deps.company_id, ctx.session_id, spec
            )
        except BaseException:
            with self.deps.db.write_tx() as tx:
                tx.execute(
                    "UPDATE sessions SET sandbox_id = NULL, sandbox_created_at = NULL "
                    "WHERE session_id = ? AND sandbox_id = ?;",
                    (ctx.session_id, sbx_id),
                )
            raise

    def _load_mounts(self, input_blob_ids: list[str]) -> tuple[list[BlobMount], bool]:
        mounts: list[BlobMount] = []
        total_in = 0
        mounted_untrusted = False
        for bid in input_blob_ids:
            bdata, bmeta = self.deps.blob_store.get(self.deps.company_id, bid)
            if bmeta.provenance == "untrusted_external":
                mounted_untrusted = True
            total_in += len(bdata)
            if total_in > self.deps.config.max_sandbox_input_bytes:
                raise ValidationError("sandbox_inputs_too_large", "input_blob_ids exceed size cap.")
            mounts.append(BlobMount(blob_id=bid, data=bdata))
        return mounts, mounted_untrusted

    async def _ensure_synced_sandbox(
        self,
        *,
        ctx: ToolContext,
        spec: SandboxSpec,
        task: TaskRecord,
        ref: str | None,
        input_blob_ids: list[str],
    ) -> tuple[CachedSandboxState, bool, _SandboxSource]:
        cache = self.deps.active_sandboxes
        if cache is None:
            cache = {}
            self.deps.active_sandboxes = cache

        mounts, mounted_untrusted = self._load_mounts(input_blob_ids)
        source = self._resolve_snapshot(ctx, task, ref=ref)
        hydrated_sha = source.revision
        existing = cache.get(ctx.session_id)
        if existing is not None:
            with self.deps.db.read_conn() as ro:
                s_row = ro.fetchone(
                    "SELECT sandbox_id FROM sessions WHERE session_id = ?;",
                    (ctx.session_id,),
                )
            live_sbx = (
                str(s_row["sandbox_id"]) if (s_row is not None and s_row["sandbox_id"]) else None
            )
            if live_sbx != existing.handle.sandbox_id:
                cache.pop(ctx.session_id, None)
                existing = None
            elif source.disposable:
                # A warm copy can contain ignored files and output from a failed capture.
                await self._reset_session_sandbox(ctx, existing.handle.sandbox_id)
                existing = None

        delta_files, delta_modes, deleted_paths, next_base, next_modes, next_blobs = (
            self._build_sync_delta(hydrated_sha=hydrated_sha, existing=existing)
        )
        handle = (
            existing.handle
            if existing is not None
            else await self._provision_new_sandbox(ctx, spec)
        )
        needs_sync = existing is None or bool(delta_files) or bool(deleted_paths) or bool(mounts)
        try:
            if needs_sync:
                await self.deps.sandbox.sync_in(
                    handle,
                    delta_files,
                    deleted_paths,
                    target_head_sha=hydrated_sha,
                    readonly_blobs=mounts,
                    file_modes=delta_modes,
                )
            # A replacement worker can publish its sandbox while this sync is in flight.
            self._assert_ready_for_dispatch(ctx)
        except BaseException:
            await self._reset_session_sandbox(ctx, handle.sandbox_id)
            raise

        if mounted_untrusted:
            self._untrusted_sbx_set().add(handle.sandbox_id)
        next_state = CachedSandboxState(
            handle=handle,
            synced_sha=hydrated_sha,
            baseline=next_base,
            baseline_modes=next_modes,
            tree_blob_shas=next_blobs,
        )
        if not source.disposable:
            cache[ctx.session_id] = next_state
        return next_state, mounted_untrusted, source

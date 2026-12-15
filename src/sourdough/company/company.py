"""L2 Company lifecycle, CRUD, `$0`-LLM Briefing, Findings, and serialized `0ms` Pause/Resume."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import shutil
import threading
from typing import TYPE_CHECKING, Final, Protocol

from sourdough.company import validators as v
from sourdough.company.briefing import build_briefing
from sourdough.company.validators import policy_from_mapping, policy_to_json
from sourdough.domain import errors as err
from sourdough.domain import policy as kp
from sourdough.domain.clock import format_utc, is_canonical_utc_str, now_utc_str

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence

    from sourdough.domain import types as kt
    from sourdough.domain.clock import Clock
    from sourdough.domain.ids import IdGenerator
    from sourdough.domain.ports import SecretStore
    from sourdough.platform.db import CompanyDatabase, ReadSqlTx, SqlTx
    from sourdough.platform.git_cli import GitWorkspace
    from sourdough.platform.secrets import SecretScrubber

__all__ = ("CompanyService", "PauseKillCallback", "policy_from_mapping", "policy_to_json")
_SEVERITY_RANK: Final[dict[str, int]] = {"info": 0, "warning": 1, "critical": 2}


class PauseKillCallback(Protocol):
    """Hook run during `0ms` Pause (urgent before Git barrier, drain after Git barrier)."""

    def __call__(self) -> object:
        """Revoke tokens, cancel pre-connect egress, and kill active worker/check sessions."""


class CompanyService:
    """Sovereign Company OS core service managing identity, CRUD, Briefing, and `0ms` Pause."""

    def __init__(
        self,
        *,
        db: CompanyDatabase,
        git_ws: GitWorkspace,
        secret_store: SecretStore,
        scrubber: SecretScrubber,
        clock: Clock,
        ids: IdGenerator,
        on_event: Callable[[str, dict[str, object]], None] | None = None,
    ) -> None:
        """Bind storage, workspace, secrets, clock, IDs, and hydrate `SecretScrubber`."""
        self.db, self.git_ws, self.secret_store = db, git_ws, secret_store
        self.scrubber, self.clock, self.ids = scrubber, clock, ids
        self.workspace_git_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._secret_lock = threading.RLock()
        self._on_event = on_event
        self._urgent_pause_hooks: list[PauseKillCallback] = []
        self._pause_hooks: list[PauseKillCallback] = []
        self._agent_pause_hooks: list[Callable[[str], None]] = []
        self.hydrate_scrubber()

    def register_pause_hook(self, hook: PauseKillCallback, *, urgent: bool = False) -> None:
        """Register a sync or async kill hook invoked during `0ms` Company Pause."""
        if urgent:
            if hook in self._pause_hooks:
                self._pause_hooks.remove(hook)
            if hook not in self._urgent_pause_hooks:
                self._urgent_pause_hooks.append(hook)
            return
        if hook in self._urgent_pause_hooks or hook in self._pause_hooks:
            return
        self._pause_hooks.append(hook)

    def register_agent_pause_hook(self, hook: Callable[[str], None]) -> None:
        """Register a synchronous hook invoked immediately when an agent is paused."""
        if hook not in self._agent_pause_hooks:
            self._agent_pause_hooks.append(hook)

    def notify_parent_task_tx(
        self, tx: SqlTx, *, child_row: Mapping[str, object], outcome_text: str, now: str
    ) -> str | None:
        """Record child outcome on parent task and wake parent when zero open children remain."""
        pid = child_row.get("parent_task_id")
        if not isinstance(pid, str) or not pid:
            return None
        parent = tx.fetchone("SELECT task_id, status FROM tasks WHERE task_id = ?", (pid,))
        if parent is None:
            return None
        clean_out = self.scrubber.scrub_text(outcome_text)
        self.append_task_update(
            tx,
            task_id=pid,
            source="child_task",
            text=f"Child task {child_row['task_id']} ({child_row['mode']}) -> {clean_out}",
        )
        open_row = tx.fetchone(
            "SELECT COUNT(*) AS c FROM tasks WHERE parent_task_id = ? "
            "AND status IN ('queued','running','waiting_children','blocked_proposal')",
            (pid,),
        )
        if parent["status"] == "waiting_children" and (
            open_row is None or int(str(open_row["c"])) == 0
        ):
            cur = tx.execute(
                "UPDATE tasks SET status = 'queued', updated_at = ? "
                "WHERE task_id = ? AND status = 'waiting_children'",
                (now, pid),
            )
            return pid if cur.rowcount == 1 else None
        return None

    def hydrate_scrubber(self) -> int:
        """Load ALL active secrets from `SecretStore` into `SecretScrubber` without truncation."""
        count, offset = 0, 0
        while True:
            with self.db.read_tx() as tx:
                rows, trunc = tx.fetch_bounded(
                    "SELECT secret_id FROM secrets WHERE status = 'active' "
                    "ORDER BY secret_id ASC LIMIT -1 OFFSET ?",
                    (offset,),
                    limit=5000,
                )
            for row in rows:
                with contextlib.suppress(err.NotFoundError):
                    self.scrubber.register(self.secret_store.get(str(row["secret_id"])))
                    count += 1
            if not trunc:
                return count
            offset += len(rows)

    def emit_event(self, event_type: str, payload: Mapping[str, object]) -> None:
        """Emit a recursively scrubbed SSE notification to attached Control Plane subscribers."""
        if self._on_event is None:
            return
        safe = v.scrub_json_value(self.scrubber, dict(payload))
        if isinstance(safe, dict):
            with contextlib.suppress(RuntimeError, ValueError, OSError):
                self._on_event(event_type, safe)

    def record_audit(
        self,
        tx: SqlTx,
        *,
        actor_type: kt.ActorType,
        actor_id: str,
        event_type: str,
        resource_type: str,
        resource_id: str,
        detail: Mapping[str, object] | None = None,
    ) -> str:
        """Append one recursively scrubbed immutable row into `audit_log` inside an active tx."""
        audit_id, now = self.ids.new_id("audit"), now_utc_str(self.clock)
        detail_json = json.dumps(
            v.scrub_json_value(self.scrubber, dict(detail or {})), sort_keys=True
        )
        params = (
            audit_id,
            now,
            actor_type,
            actor_id,
            event_type,
            resource_type,
            resource_id,
            detail_json,
        )
        tx.execute(
            "INSERT INTO audit_log (audit_id, occurred_at, actor_type, actor_id, event_type, "
            "resource_type, resource_id, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            params,
        )
        return audit_id

    def _audit_founder(
        self,
        tx: SqlTx,
        event: str,
        res_type: str,
        res_id: str,
        detail: Mapping[str, object] | None = None,
    ) -> str:
        return self.record_audit(
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type=event,
            resource_type=res_type,
            resource_id=res_id,
            detail=detail,
        )

    def append_task_update(self, tx: SqlTx, *, task_id: str, source: str, text: str) -> int:
        """Atomically append one chronologically sequenced update to `tasks.updates_json`."""
        row = tx.fetchone(
            "SELECT updates_json, latest_update_seq FROM tasks WHERE task_id = ?", (task_id,)
        )
        if row is None:
            raise err.NotFoundError("task_not_found", f"Task not found: {task_id}")
        raw_updates = json.loads(str(row["updates_json"]))
        updates = list(raw_updates) if isinstance(raw_updates, list) else []
        next_seq, now = int(str(row["latest_update_seq"])) + 1, now_utc_str(self.clock)
        entry = {
            "seq": next_seq,
            "received_at": now,
            "source": source,
            "text": self.scrubber.scrub_text(text),
        }
        updates.append(entry)
        tx.execute(
            "UPDATE tasks SET updates_json = ?, latest_update_seq = ?, updated_at = ? "
            "WHERE task_id = ?",
            (json.dumps(updates), next_seq, now, task_id),
        )
        return next_seq

    def require_company_row(self, tx: ReadSqlTx) -> dict[str, object]:
        """Return singleton `company` row or raise `404 company_not_initialized`."""
        row = tx.fetchone("SELECT * FROM company WHERE singleton_slot = 1")
        if row is None:
            raise err.NotFoundError("company_not_initialized", "Company has not been initialized.")
        return row

    def require_active_company(self, tx: ReadSqlTx) -> tuple[dict[str, object], kt.CompanyPolicy]:
        """Return `(company_row, policy)` failing closed with `409 company_paused` if paused."""
        row = self.require_company_row(tx)
        if row["status"] != "active":
            raise err.PausedError(
                "company_paused", f"Company is paused: {row.get('pause_reason') or ''}"
            )
        return row, policy_from_mapping(json.loads(str(row["policy_json"])))

    def get_company(self) -> dict[str, object]:
        """Return singleton company record with parsed policy."""
        with self.db.read_tx() as tx:
            row = self.require_company_row(tx)
        return {**row, "policy": json.loads(str(row["policy_json"]))}

    def _validate_init_inputs(
        self,
        name: str,
        charter_md: str,
        checks_json: str | None,
        policy: Mapping[str, object] | None,
    ) -> tuple[str, kt.CompanyPolicy]:
        clean_name = name.strip()
        if not clean_name:
            raise err.ValidationError("invalid_company_name", "Company name cannot be blank.")
        if not charter_md.strip():
            raise err.ValidationError("invalid_charter", "COMPANY.md charter cannot be blank.")
        if self.scrubber.contains_secret(charter_md):
            raise err.ValidationError(
                "secret_leak_detected", "Charter contains a potential secret."
            )
        if checks_json is not None:
            if self.scrubber.contains_secret(checks_json):
                raise err.ValidationError("secret_leak_detected", "checks.json contains a secret.")
            kp.parse_checks_config(checks_json)
        return clean_name, policy_from_mapping(policy)

    def _insert_company_row(
        self, cid: str, name: str, policy_json: str, main_sha: str, now: str
    ) -> None:
        with self.db.write_tx() as tx:
            if tx.fetchone("SELECT company_id FROM company WHERE singleton_slot = 1"):
                raise err.ConflictError("company_already_initialized", "Already initialized.")
            tx.execute(
                "INSERT INTO company (company_id, singleton_slot, name, status, pause_reason, "
                "policy_json, created_at, updated_at) VALUES (?, 1, ?, 'active', NULL, ?, ?, ?)",
                (cid, name, policy_json, now, now),
            )
            self._audit_founder(
                tx, "company.initialized", "company", cid, {"main_sha": main_sha, "name": name}
            )

    async def init_company(
        self,
        *,
        name: str,
        charter_md: str,
        checks_json: str | None = None,
        policy: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """Initialize Sovereign Company DB + bare `workspace.git` (409 if already initialized)."""
        clean_name, parsed_policy = self._validate_init_inputs(
            name, charter_md, checks_json, policy
        )
        async with self.workspace_git_lock:
            with self.db.read_tx() as tx:
                if tx.fetchone("SELECT company_id FROM company WHERE singleton_slot = 1"):
                    raise err.ConflictError("company_already_initialized", "Already initialized.")
                cnt = tx.fetchone("SELECT COUNT(*) AS c FROM audit_log")
                db_empty = cnt is not None and int(str(cnt["c"])) == 0
            cancelled = False
            if db_empty and self.git_ws.bare_dir.exists():
                _, c1 = await self._await_shielded(
                    asyncio.to_thread(shutil.rmtree, self.git_ws.bare_dir, ignore_errors=True)
                )
                cancelled = cancelled or c1
            main_sha, c2 = await self._await_shielded(
                asyncio.to_thread(
                    self.git_ws.init_workspace, charter_md=charter_md, checks_json=checks_json
                )
            )
            cancelled = cancelled or c2
            company_id, now = self.ids.new_id("company"), now_utc_str(self.clock)
            try:
                self._insert_company_row(
                    company_id, clean_name, policy_to_json(parsed_policy), main_sha, now
                )
            except BaseException:
                await self._await_shielded(
                    asyncio.to_thread(shutil.rmtree, self.git_ws.bare_dir, ignore_errors=True)
                )
                raise
            if cancelled:
                raise asyncio.CancelledError
        self.emit_event("company.initialized", {"company_id": company_id, "main_sha": main_sha})
        return {**self.get_company(), "main_sha": main_sha}

    def update_policy(self, policy: Mapping[str, object]) -> dict[str, object]:
        """Validate and persist updated `kt.CompanyPolicy`."""
        parsed = policy_from_mapping(policy)
        now = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            row = self.require_company_row(tx)
            tx.execute(
                "UPDATE company SET policy_json = ?, updated_at = ? WHERE singleton_slot = 1",
                (policy_to_json(parsed), now),
            )
            self._audit_founder(
                tx,
                "company.policy_updated",
                "company",
                str(row["company_id"]),
                {"policy": json.loads(policy_to_json(parsed))},
            )
            company_id = str(row["company_id"])
        self.emit_event("company.policy_updated", {"company_id": company_id})
        return self.get_company()

    async def _await_shielded[T](self, coro: Coroutine[object, object, T]) -> tuple[T, bool]:
        task = asyncio.create_task(coro)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        return task.result(), cancelled

    async def edit_protected_file(
        self,
        *,
        rel_path: str,
        content: str,
        message: str,
        expected_main_sha: str | None = None,
    ) -> dict[str, object]:
        """Founder-authorized edit to `COMPANY.md`, `.sourdough/checks.json`, or meta-skills."""
        norm = kp.normalize_repo_path(rel_path)
        low = norm.lower()
        if low == "company.md" and not content.strip():
            raise err.ValidationError("invalid_charter", "COMPANY.md charter cannot be blank.")
        if self.scrubber.contains_secret(content):
            raise err.ValidationError("secret_leak_detected", f"Refusing secret leak in {norm}.")
        if low == ".sourdough/checks.json":
            kp.parse_checks_config(content)
        elif low.startswith("skills/") and low.endswith("/skill.md"):
            kp.validate_skill_frontmatter(norm, content)
        clean_msg = self.scrubber.scrub_text(message.strip() or f"chore: founder edit {norm}")
        async with self.workspace_git_lock:
            with self.db.read_tx() as tx:
                cid = str(self.require_company_row(tx)["company_id"])
            old_sha = await asyncio.to_thread(self.git_ws.main_sha)
            new_sha, caller_cancelled = await self._await_shielded(
                asyncio.to_thread(
                    self.git_ws.write_protected_file,
                    rel_path=norm,
                    content=content,
                    message=clean_msg,
                    expected_main_sha=expected_main_sha,
                )
            )
            if new_sha != old_sha:
                with self.db.write_tx() as tx:
                    self._audit_founder(
                        tx,
                        "workspace.protected_file_updated",
                        "company",
                        cid,
                        {"path": norm, "main_sha": new_sha},
                    )
            if caller_cancelled:
                raise asyncio.CancelledError
        if new_sha != old_sha:
            self.emit_event("workspace.updated", {"path": norm, "main_sha": new_sha})
        return {"path": norm, "main_sha": new_sha, "changed": new_sha != old_sha}

    async def _run_pause_hooks(self, hooks: Sequence[PauseKillCallback]) -> list[str]:
        errs: list[str] = []
        pending: list[Awaitable[object]] = []
        for hook in hooks:
            try:
                res = hook()
                if inspect.isawaitable(res):
                    pending.append(res)
            except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
                errs.append(self.scrubber.scrub_text(str(exc)))
        if pending:
            errs.extend(
                self.scrubber.scrub_text(str(outcome))
                for outcome in await asyncio.gather(*pending, return_exceptions=True)
                if isinstance(outcome, Exception)
            )
        return errs

    async def pause_company(
        self, *, reason: str, on_pause_kill: PauseKillCallback | None = None
    ) -> dict[str, object]:
        """`0ms` Company Pause: mark paused & revoke tokens before shielded Git-locked drain."""
        clean_reason = self.scrubber.scrub_text(reason.strip() or "Founder paused company")
        async with self._lifecycle_lock:
            now = now_utc_str(self.clock)
            with self.db.write_tx() as tx:
                comp = self.require_company_row(tx)
                cid = str(comp["company_id"])
                tx.execute(
                    "UPDATE company SET status = 'paused', pause_reason = ?, updated_at = ? "
                    "WHERE singleton_slot = 1",
                    (clean_reason, now),
                )
                self._audit_founder(tx, "company.paused", "company", cid, {"reason": clean_reason})
            # 0ms urgent token revocation executes immediately without blocking on Git merges.
            urgent_errs, urgent_cancelled = await self._await_shielded(
                self._run_pause_hooks(tuple(self._urgent_pause_hooks))
            )
            drain_hooks: list[PauseKillCallback] = list(self._pause_hooks)
            if on_pause_kill is not None:
                drain_hooks.append(on_pause_kill)

            async def _drain_and_finalize() -> None:
                # Barrier: let any in-flight Phase B/C merge complete; company is already paused
                # under _lifecycle_lock so no new merge can start, and releasing the lock before
                # drain_hooks prevents lock-order inversion with _settle_session.
                async with self.workspace_git_lock:
                    pass
                drain_errs = await self._run_pause_hooks(drain_hooks)
                async with self.workspace_git_lock:
                    self._finalize_paused_sessions_and_tasks(
                        cid, clean_reason, "; ".join([*urgent_errs, *drain_errs]) or None
                    )

            _, drain_cancelled = await self._await_shielded(_drain_and_finalize())
            self.emit_event("company.paused", {"reason": clean_reason})
            if urgent_cancelled or drain_cancelled:
                raise asyncio.CancelledError
        return self.get_company()

    def _finalize_paused_sessions_and_tasks(
        self, company_id: str, clean_reason: str, kill_err_msg: str | None
    ) -> None:
        now_after = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET status = 'interrupted', finished_at = ?, "
                "cost_basis = CASE "
                "WHEN cost_micros IS NULL THEN 'unknown_killed' "
                "WHEN cost_basis = 'exact_proxy' THEN 'partial_proxy' "
                "WHEN cost_basis = 'harness_reported' THEN 'unknown_killed' "
                "ELSE cost_basis END "
                "WHERE status = 'running'",
                (now_after,),
            )
            while True:
                running_tasks, trunc = tx.fetch_bounded(
                    "SELECT task_id FROM tasks WHERE status = 'running'", limit=5000
                )
                for row in running_tasks:
                    tid = str(row["task_id"])
                    kids = tx.fetchone(
                        "SELECT COUNT(*) AS c FROM tasks WHERE parent_task_id = ? "
                        "AND status NOT IN ('done', 'failed', 'cancelled')",
                        (tid,),
                    )
                    nxt = "waiting_children" if (kids and int(str(kids["c"])) > 0) else "queued"
                    tx.execute(
                        "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                        (nxt, now_after, tid),
                    )
                    self.append_task_update(
                        tx,
                        task_id=tid,
                        source="system",
                        text=f"Company paused ({clean_reason}); task transitioned to {nxt}.",
                    )
                if not trunc or not running_tasks:
                    break
            if kill_err_msg is not None:
                self.record_audit(
                    tx,
                    actor_type="system",
                    actor_id="pause",
                    event_type="company.pause_kill_error",
                    resource_type="company",
                    resource_id=company_id,
                    detail={"error": kill_err_msg},
                )

    async def resume_company(self) -> dict[str, object]:
        """Resume a paused company so priority dispatch restarts cleanly."""
        async with self._lifecycle_lock, self.workspace_git_lock:
            now = now_utc_str(self.clock)
            with self.db.write_tx() as tx:
                comp = self.require_company_row(tx)
                tx.execute(
                    "UPDATE company SET status = 'active', pause_reason = NULL, updated_at = ? "
                    "WHERE singleton_slot = 1",
                    (now,),
                )
                self._audit_founder(tx, "company.resumed", "company", str(comp["company_id"]), {})
        self.emit_event("company.resumed", {})
        return self.get_company()

    def create_agent(
        self,
        *,
        slug: str,
        name: str,
        harness: kt.HarnessKind,
        model: str,
        role_summary: str = "",
        writable_path_globs: Sequence[str] = (),
        daily_budget_micros: int = 5_000_000,
    ) -> dict[str, object]:
        """Register one persistent living Agent."""
        clean_slug = v.validate_slug(slug, "agent")
        if harness not in v.VALID_HARNESSES:
            raise err.ValidationError("invalid_harness", f"Unsupported harness: {harness!r}")
        clean_name, clean_model = name.strip(), model.strip()
        if not clean_name or not clean_model:
            raise err.ValidationError("invalid_agent", "Agent name and model must be non-empty.")
        if isinstance(daily_budget_micros, bool) or daily_budget_micros < 0:
            raise err.ValidationError("invalid_budget", "daily_budget_micros must be >= 0.")
        globs = list(v.validate_glob_sequence(writable_path_globs, "writable_path_globs"))
        agent_id, now = self.ids.new_id("agent"), now_utc_str(self.clock)
        params = (
            agent_id,
            clean_slug,
            clean_name,
            role_summary.strip(),
            harness,
            clean_model,
            json.dumps(globs),
            daily_budget_micros,
            now,
            now,
        )
        with self.db.write_tx() as tx:
            self.require_company_row(tx)
            if tx.fetchone("SELECT agent_id FROM agents WHERE slug = ?", (clean_slug,)):
                raise err.ConflictError("agent_slug_exists", f"Agent slug '{clean_slug}' exists.")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, harness, model, "
                "writable_path_globs_json, daily_budget_micros, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                params,
            )
            detail = {"slug": clean_slug, "harness": harness, "model": clean_model}
            self._audit_founder(tx, "agent.created", "agent", agent_id, detail)
            created = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
        return v.require_row(created, "agent")

    def list_agents(self, *, limit: int = 1000, offset: int = 0) -> dict[str, object]:
        """List registered agents with explicit pagination and truncation indicator."""
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise err.ValidationError("invalid_offset", "offset must be a non-negative integer.")
        with self.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT * FROM agents ORDER BY created_at ASC, agent_id ASC LIMIT -1 OFFSET ?",
                (offset,),
                limit=limit,
            )
            total_row = tx.fetchone("SELECT COUNT(*) AS c FROM agents")
        total = int(str(total_row["c"])) if total_row is not None else len(rows)
        return {
            "agents": rows,
            "truncated": trunc,
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    def _retire_agent_tx(self, tx: SqlTx, agent_id: str, now: str) -> None:
        checks = (
            "SELECT COUNT(*) AS c FROM tasks WHERE agent_id = ? AND status = 'running'",
            "SELECT COUNT(*) AS c FROM tasks WHERE agent_id = ? AND pending_merge_id IS NOT NULL",
            "SELECT COUNT(*) AS c FROM sessions WHERE agent_id = ? AND status = 'running'",
            (
                "SELECT COUNT(*) AS c FROM external_actions "
                "WHERE agent_id = ? AND status IN ('executing', 'unknown')"
            ),
            (
                "SELECT COUNT(*) AS c FROM proposals "
                "WHERE agent_id = ? AND fulfillment_status = 'pending'"
            ),
        )
        for q in checks:
            row = tx.fetchone(q, (agent_id,))
            if row is not None and int(str(row["c"])) > 0:
                raise err.ConflictError("agent_has_active_work", "Resolve active work first.")
        tx.execute(
            "UPDATE triggers SET enabled = 0, updated_at = ? WHERE agent_id = ?", (now, agent_id)
        )
        tx.execute(
            "UPDATE proposals SET status = 'superseded', resolved_at = ? "
            "WHERE agent_id = ? AND status = 'pending'",
            (now, agent_id),
        )
        tx.execute(
            "UPDATE external_actions SET status = 'cancelled', updated_at = ? "
            "WHERE agent_id = ? AND status = 'held'",
            (now, agent_id),
        )
        open_tasks: list[dict[str, object]] = []
        cursor_id = ""
        while True:
            page, trunc = tx.fetch_bounded(
                "SELECT task_id, parent_task_id, mode FROM tasks "
                "WHERE agent_id = ? "
                "AND status IN ('queued', 'waiting_children', 'blocked_proposal') "
                "AND task_id > ? ORDER BY task_id ASC LIMIT ?",
                (agent_id, cursor_id, 501),
                limit=500,
            )
            open_tasks.extend(page)
            if not trunc or not page:
                break
            cursor_id = str(page[-1]["task_id"])
        tx.execute(
            "UPDATE tasks SET status = 'cancelled', completed_at = ?, updated_at = ? "
            "WHERE agent_id = ? AND status IN ('queued', 'waiting_children', 'blocked_proposal')",
            (now, now, agent_id),
        )
        for child_row in open_tasks:
            self.notify_parent_task_tx(
                tx, child_row=child_row, outcome_text="cancelled (agent retired)", now=now
            )

    def update_agent(
        self,
        agent_id: str,
        *,
        status: kt.AgentStatus | None = None,
        model: str | None = None,
        writable_path_globs: Sequence[str] | None = None,
        daily_budget_micros: int | None = None,
        role_summary: str | None = None,
    ) -> dict[str, object]:
        """Update agent configuration; retiring disables triggers & cancels pending tasks."""
        if status is not None and status not in v.VALID_AGENT_STATUSES:
            raise err.ValidationError("invalid_agent_status", f"Invalid agent status: {status!r}")
        now = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            row = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
            if row is None:
                raise err.NotFoundError("agent_not_found", f"Agent not found: {agent_id}")
            new_status = status if status is not None else str(row["status"])
            new_model = model.strip() if model is not None else str(row["model"])
            if not new_model:
                raise err.ValidationError("invalid_agent", "Agent model cannot be empty.")
            if writable_path_globs is not None:
                new_globs = json.dumps(
                    list(v.validate_glob_sequence(writable_path_globs, "writable_path_globs"))
                )
            else:
                new_globs = str(row["writable_path_globs_json"])
            new_budget = (
                daily_budget_micros
                if daily_budget_micros is not None
                else int(str(row["daily_budget_micros"]))
            )
            if isinstance(new_budget, bool) or new_budget < 0:
                raise err.ValidationError("invalid_budget", "daily_budget_micros must be >= 0.")
            new_role = (
                role_summary.strip() if role_summary is not None else str(row["role_summary"])
            )
            if new_status == "retired":
                self._retire_agent_tx(tx, agent_id, now)
            tx.execute(
                "UPDATE agents SET status = ?, model = ?, writable_path_globs_json = ?, "
                "daily_budget_micros = ?, role_summary = ?, updated_at = ? WHERE agent_id = ?",
                (new_status, new_model, new_globs, new_budget, new_role, now, agent_id),
            )
            detail = {"status": new_status, "model": new_model}
            self._audit_founder(tx, "agent.updated", "agent", agent_id, detail)
            updated = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
        if new_status == "paused":
            for pause_hook in tuple(self._agent_pause_hooks):
                with contextlib.suppress(RuntimeError, OSError, ValueError):
                    pause_hook(agent_id)
        self.emit_event("agent.updated", {"agent_id": agent_id, "status": new_status})
        return v.require_row(updated, "agent")

    def _check_secret_scope(
        self, slug: str, existing: Mapping[str, object], scope: kt.SecretScope
    ) -> None:
        if str(existing["scope"]) != scope:
            raise err.ConflictError(
                "secret_scope_mismatch", f"Secret '{slug}' exists with scope '{existing['scope']}'."
            )

    def set_secret(self, *, slug: str, scope: kt.SecretScope, plaintext: str) -> dict[str, object]:
        """Create or rotate one server-side encrypted secret atomically with rollback safety."""
        clean_slug = v.validate_slug(slug, "secret")
        if scope not in v.VALID_SECRET_SCOPES:
            raise err.ValidationError("invalid_secret_scope", f"Invalid secret scope: {scope!r}")
        if len(plaintext) < 6:
            raise err.ValidationError(
                "invalid_secret", "Secret value must be at least 6 characters for scrubbing."
            )
        with self._secret_lock:
            now, old_plaintext, secret_id, vault_written = now_utc_str(self.clock), None, "", False
            try:
                with self.db.write_tx() as tx:
                    self.require_company_row(tx)
                    existing = tx.fetchone("SELECT * FROM secrets WHERE slug = ?", (clean_slug,))
                    if existing is not None:
                        self._check_secret_scope(clean_slug, existing, scope)
                        secret_id = str(existing["secret_id"])
                        with contextlib.suppress(err.NotFoundError):
                            old_plaintext = self.secret_store.get(secret_id)
                            self.scrubber.register(old_plaintext)
                        tx.execute(
                            "UPDATE secrets SET version = version + 1, status = 'active', "
                            "rotated_at = ?, revoked_at = NULL WHERE secret_id = ?",
                            (now, secret_id),
                        )
                        ev = "secret.rotated"
                    else:
                        secret_id = self.ids.new_id("secret")
                        tx.execute(
                            "INSERT INTO secrets (secret_id, slug, scope, version, status, "
                            "created_at) VALUES (?, ?, ?, 1, 'active', ?)",
                            (secret_id, clean_slug, scope, now),
                        )
                        ev = "secret.created"
                    self.secret_store.put(secret_id, plaintext)
                    vault_written = True
                    self.scrubber.register(plaintext)
                    self._audit_founder(
                        tx, ev, "secret", secret_id, {"slug": clean_slug, "scope": scope}
                    )
                    row = tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (secret_id,))
            except BaseException:
                if vault_written and secret_id:
                    with contextlib.suppress(OSError, err.InvariantError):
                        if old_plaintext is not None:
                            self.secret_store.put(secret_id, old_plaintext)
                        else:
                            self.secret_store.delete(secret_id)
                raise
            return v.require_row(row, "secret")

    def revoke_secret(self, secret_id: str) -> dict[str, object]:
        """Commit revoked metadata first, preserve scrubber entry, then delete ciphertext."""
        with self._secret_lock:
            now = now_utc_str(self.clock)
            with self.db.write_tx() as tx:
                row = tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (secret_id,))
                if row is None:
                    raise err.NotFoundError("secret_not_found", f"Secret not found: {secret_id}")
                with contextlib.suppress(err.NotFoundError):
                    self.scrubber.register(self.secret_store.get(secret_id))
                tx.execute(
                    "UPDATE secrets SET status = 'revoked', revoked_at = ? WHERE secret_id = ?",
                    (now, secret_id),
                )
                self._audit_founder(
                    tx, "secret.revoked", "secret", secret_id, {"slug": str(row["slug"])}
                )
                updated = tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (secret_id,))
            self.secret_store.delete(secret_id)
            return v.require_row(updated, "secret")

    def _validate_connector_url(self, base_url: str, hosts: Sequence[str]) -> str:
        try:
            _, host, _, _ = kp.parse_connector_base_url(base_url)
            allowed = {kp.canonical_ascii_host(h) for h in hosts}
        except (err.ValidationError, err.ForbiddenError) as exc:
            raise err.ValidationError("invalid_connector_url", exc.message) from exc
        if host not in allowed:
            raise err.ValidationError(
                "invalid_connector_url", "base_url host must be in allowed_hosts."
            )
        return base_url.strip()

    def create_connector(
        self,
        *,
        slug: str,
        kind: kt.ConnectorKind,
        base_url: str,
        allowed_hosts: Sequence[str],
        allowed_methods: Sequence[str] = ("GET", "POST"),
        allowed_paths: Sequence[str] = ("/",),
        allowed_tools: Sequence[str] = (),
        operation_rules: Sequence[Mapping[str, object]] = (),
        secret_id: str | None = None,
        auth_injection: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """Register one strictly validated server-owned outbound connector allowlist."""
        clean_slug = v.validate_slug(slug, "connector")
        if kind not in v.VALID_CONNECTOR_KINDS:
            raise err.ValidationError("invalid_connector_kind", f"Unsupported kind: {kind!r}")
        hosts = v.validate_allowed_hosts(allowed_hosts)
        clean_url = self._validate_connector_url(base_url, hosts)
        methods = [m.upper() for m in v.validate_str_list(allowed_methods, "allowed_methods")]
        if not all(v.HTTP_METHOD_RE.fullmatch(m) for m in methods):
            raise err.ValidationError(
                "invalid_connector", "Invalid HTTP method in allowed_methods."
            )
        paths = [
            v.validate_connector_path_glob(p)
            for p in v.validate_str_list(allowed_paths, "allowed_paths")
        ]
        tools = v.validate_str_list(allowed_tools, "allowed_tools", allow_empty=True)
        rules = v.validate_operation_rules(operation_rules)
        auth_cfg = v.validate_auth_injection(
            auth_injection, has_secret=secret_id is not None, scrubber=self.scrubber
        )
        connector_id, now = self.ids.new_id("connector"), now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            self.require_company_row(tx)
            if secret_id is not None:
                sec = tx.fetchone(
                    "SELECT scope, status FROM secrets WHERE secret_id = ?", (secret_id,)
                )
                if sec is None or sec["scope"] != "connector" or sec["status"] != "active":
                    raise err.ValidationError(
                        "invalid_connector_secret", "Need active connector secret."
                    )
            if tx.fetchone("SELECT connector_id FROM connectors WHERE slug = ?", (clean_slug,)):
                raise err.ConflictError(
                    "connector_slug_exists", f"Connector '{clean_slug}' exists."
                )
            conn_params = (
                connector_id,
                clean_slug,
                kind,
                clean_url,
                json.dumps(hosts),
                json.dumps(methods),
                json.dumps(paths),
                json.dumps(tools),
                json.dumps(rules),
                secret_id,
                json.dumps(auth_cfg),
                now,
                now,
            )
            tx.execute(
                "INSERT INTO connectors (connector_id, slug, kind, base_url, allowed_hosts_json, "
                "allowed_methods_json, allowed_paths_json, allowed_tools_json, "
                "operation_rules_json, secret_id, auth_injection_json, enabled, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                conn_params,
            )
            self._audit_founder(
                tx,
                "connector.created",
                "connector",
                connector_id,
                {"slug": clean_slug, "kind": kind},
            )
            created = tx.fetchone(
                "SELECT * FROM connectors WHERE connector_id = ?", (connector_id,)
            )
        return v.require_row(created, "connector")

    def record_finding_tx(
        self,
        tx: SqlTx,
        *,
        severity: kt.FindingSeverity,
        title: str,
        summary: str,
        evidence: Mapping[str, object] | None = None,
        task_id: str | None = None,
        session_id: str | None = None,
        agent_id: str | None = None,
        dedup_key: str | None = None,
    ) -> dict[str, object]:
        """Persist or deduplicate one `Finding` inside an existing write transaction."""
        if severity not in v.VALID_FINDING_SEVERITIES:
            raise err.ValidationError("invalid_finding", f"Invalid severity: {severity!r}")
        clean_title = self.scrubber.scrub_text(title.strip())
        if not clean_title:
            raise err.ValidationError("invalid_finding", "Finding title cannot be blank.")
        clean_summary = self.scrubber.scrub_text(summary.strip())
        clean_dedup = dedup_key.strip() or None if dedup_key is not None else None
        if clean_dedup is not None and self.scrubber.contains_secret(clean_dedup):
            raise err.ValidationError(
                "secret_leak_detected", "Finding dedup_key cannot contain secret."
            )
        ev_json = json.dumps(
            v.scrub_json_value(self.scrubber, dict(evidence or {})), sort_keys=True
        )
        now = now_utc_str(self.clock)
        if clean_dedup is not None:
            existing = tx.fetchone(
                "SELECT * FROM findings WHERE dedup_key = ? AND status = 'open'", (clean_dedup,)
            )
            if existing is not None:
                if existing["agent_id"] != agent_id or (
                    task_id is not None and existing["task_id"] != task_id
                ):
                    raise err.ForbiddenError(
                        "finding_dedup_owner_mismatch",
                        "Cannot overwrite an open finding owned by another agent or task.",
                    )
                cur_sev = str(existing["severity"])
                eff_sev = (
                    severity
                    if _SEVERITY_RANK.get(severity, 0) >= _SEVERITY_RANK.get(cur_sev, 0)
                    else cur_sev
                )
                tx.execute(
                    "UPDATE findings SET severity = ?, summary = ?, evidence_json = ?, "
                    "updated_at = ? WHERE finding_id = ?",
                    (eff_sev, clean_summary, ev_json, now, str(existing["finding_id"])),
                )
                updated_row = tx.fetchone(
                    "SELECT * FROM findings WHERE finding_id = ?",
                    (str(existing["finding_id"]),),
                )
                return v.require_row(updated_row, "finding")
        finding_id = self.ids.new_id("finding")
        f_params = (
            finding_id,
            task_id,
            session_id,
            agent_id,
            clean_dedup,
            severity,
            clean_title,
            clean_summary,
            ev_json,
            now,
            now,
        )
        tx.execute(
            "INSERT INTO findings (finding_id, task_id, session_id, agent_id, dedup_key, "
            "severity, title, summary, evidence_json, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
            f_params,
        )
        created = tx.fetchone("SELECT * FROM findings WHERE finding_id = ?", (finding_id,))
        return v.require_row(created, "finding")

    def record_finding(
        self,
        *,
        severity: kt.FindingSeverity,
        title: str,
        summary: str,
        evidence: Mapping[str, object] | None = None,
        task_id: str | None = None,
        session_id: str | None = None,
        agent_id: str | None = None,
        dedup_key: str | None = None,
    ) -> dict[str, object]:
        """Persist or owner-safely deduplicate an evidence-backed `Finding` and emit SSE."""
        with self.db.write_tx() as tx:
            result = self.record_finding_tx(
                tx,
                severity=severity,
                title=title,
                summary=summary,
                evidence=evidence,
                task_id=task_id,
                session_id=session_id,
                agent_id=agent_id,
                dedup_key=dedup_key,
            )
        self.emit_event(
            "finding.recorded",
            {
                "finding_id": str(result["finding_id"]),
                "severity": str(result["severity"]),
                "task_id": task_id,
            },
        )
        return result

    def update_finding_status(self, finding_id: str, status: kt.FindingStatus) -> dict[str, object]:
        """Acknowledge or dismiss one finding with founder audit logging."""
        if status not in v.VALID_FINDING_STATUSES:
            raise err.ValidationError(
                "invalid_finding_status", f"Invalid finding status: {status!r}"
            )
        now = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            updated = tx.returning_one(
                "UPDATE findings SET status = ?, updated_at = ? WHERE finding_id = ? RETURNING *",
                (status, now, finding_id),
            )
            if updated is None:
                raise err.NotFoundError("finding_not_found", f"Finding not found: {finding_id}")
            self._audit_founder(
                tx, "finding.status_updated", "finding", finding_id, {"status": status}
            )
        self.emit_event("finding.updated", {"finding_id": finding_id, "status": status})
        return updated

    def list_findings(
        self, *, status: str | None = None, limit: int = 100, offset: int = 0
    ) -> dict[str, object]:
        """List findings optionally filtered by `status` with bounded pagination."""
        lim, off = v.validate_page_bounds(limit, offset)
        where = "WHERE status = ? " if status else ""
        params: tuple[object, ...] = (status, lim + 1, off) if status else (lim + 1, off)
        with self.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                f"SELECT * FROM findings {where}ORDER BY created_at DESC, finding_id ASC "
                "LIMIT ? OFFSET ?",
                params,
                limit=lim,
            )
        return {"findings": rows, "truncated": trunc, "limit": lim, "offset": off}

    def list_secrets(self, *, limit: int = 100, offset: int = 0) -> dict[str, object]:
        """List server-side secret metadata rows (never plaintext or ciphertext)."""
        lim, off = v.validate_page_bounds(limit, offset)
        with self.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT secret_id, slug, scope, version, status, created_at, rotated_at, "
                "revoked_at FROM secrets ORDER BY slug ASC, secret_id ASC LIMIT ? OFFSET ?",
                (lim + 1, off),
                limit=lim,
            )
        return {"secrets": rows, "truncated": trunc, "limit": lim, "offset": off}

    def list_connectors(self, *, limit: int = 100, offset: int = 0) -> dict[str, object]:
        """List outbound connectors ordered by slug with bounded pagination."""
        lim, off = v.validate_page_bounds(limit, offset)
        with self.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT * FROM connectors ORDER BY slug ASC, connector_id ASC LIMIT ? OFFSET ?",
                (lim + 1, off),
                limit=lim,
            )
        return {"connectors": rows, "truncated": trunc, "limit": lim, "offset": off}

    def patch_connector(self, connector_id: str, *, enabled: bool) -> dict[str, object]:
        """Enable or disable one outbound connector with audit logging."""
        now = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            updated = tx.returning_one(
                "UPDATE connectors SET enabled = ?, updated_at = ? "
                "WHERE connector_id = ? RETURNING *",
                (1 if enabled else 0, now, connector_id),
            )
            if updated is None:
                raise err.NotFoundError(
                    "connector_not_found", f"Connector not found: {connector_id}"
                )
            self._audit_founder(
                tx, "connector.updated", "connector", connector_id, {"enabled": enabled}
            )
        return updated

    def list_audit(self, *, limit: int = 100, offset: int = 0) -> dict[str, object]:
        """List append-only audit log entries newest-first with bounded pagination."""
        lim, off = v.validate_page_bounds(limit, offset)
        with self.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT * FROM audit_log ORDER BY occurred_at DESC, audit_id DESC LIMIT ? OFFSET ?",
                (lim + 1, off),
                limit=lim,
            )
        return {"audit": rows, "truncated": trunc, "limit": lim, "offset": off}

    def require_session_exists(self, session_id: str) -> None:
        """Verify that `session_id` exists in `sessions` or fail closed with `404`."""
        with self.db.read_tx() as tx:
            row = tx.fetchone("SELECT session_id FROM sessions WHERE session_id = ?", (session_id,))
        if row is None:
            raise err.NotFoundError("session_not_found", f"Session not found: {session_id}")

    def _check_trigger_agent_capacity(
        self,
        tx: SqlTx,
        agent_id: str,
        policy: kt.CompanyPolicy,
        actor_type: kt.ActorType,
        pre: list[str] | None,
    ) -> None:
        agent = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (agent_id,))
        if agent is None:
            raise err.NotFoundError("agent_not_found", f"Agent not found: {agent_id}")
        if agent["status"] != "active":
            raise err.ConflictError("agent_not_active", "Cannot attach trigger to inactive agent.")
        cnt = tx.fetchone(
            "SELECT COUNT(*) AS c FROM triggers WHERE agent_id = ? AND enabled = 1", (agent_id,)
        )
        if cnt is not None and int(str(cnt["c"])) >= policy.max_triggers_per_agent:
            raise err.ConflictError(
                "trigger_limit_reached", "Agent reached max_triggers_per_agent."
            )
        if pre is not None and actor_type == "agent" and not policy.allow_agent_precheck_cmds:
            raise err.ValidationError("precheck_forbidden", "Agents cannot set precheck_cmd.")

    def create_trigger(
        self,
        *,
        agent_id: str,
        kind: kt.TriggerKind,
        schedule_expr: str,
        task_template: Mapping[str, object],
        next_fire_at: str,
        precheck_cmd: Sequence[str] | None = None,
        actor_type: kt.ActorType = "founder",
        actor_id: str = "founder",
    ) -> dict[str, object]:
        """Create one validated `$0`-idle cron/timer trigger enforcing policy caps."""
        if kind not in v.VALID_TRIGGER_KINDS:
            raise err.ValidationError("invalid_trigger", f"Unsupported trigger kind: {kind!r}")
        clean_expr = schedule_expr.strip()
        if not clean_expr or not is_canonical_utc_str(next_fire_at):
            raise err.ValidationError(
                "invalid_trigger", "Valid schedule_expr and UTC next_fire_at req."
            )
        clean_pre = v.validate_precheck_cmd(precheck_cmd)
        tpl_title = task_template.get("title")
        if not isinstance(tpl_title, str) or not tpl_title.strip():
            raise err.ValidationError(
                "invalid_trigger", "task_template.title must be non-empty str."
            )
        scrubbed_tpl = v.scrub_json_value(self.scrubber, dict(task_template))
        now_dt, trigger_id = self.clock.now_utc(), self.ids.new_id("trigger")
        now = format_utc(now_dt)
        with self.db.write_tx() as tx:
            if actor_type == "agent":
                _, policy = self.require_active_company(tx)
            else:
                policy = policy_from_mapping(
                    json.loads(str(self.require_company_row(tx)["policy_json"]))
                )
            if kind == "cron":
                v.validate_cron_min_interval(clean_expr, policy.min_trigger_interval_seconds)
            else:
                v.validate_timer_schedule(
                    clean_expr, next_fire_at, now_dt, policy.min_trigger_interval_seconds
                )
            self._check_trigger_agent_capacity(tx, agent_id, policy, actor_type, clean_pre)
            pre_json = json.dumps(clean_pre) if clean_pre is not None else None
            tpl_json = json.dumps(scrubbed_tpl, sort_keys=True)
            t_params = (
                trigger_id,
                agent_id,
                kind,
                clean_expr,
                pre_json,
                tpl_json,
                next_fire_at,
                now,
                now,
            )
            tx.execute(
                "INSERT INTO triggers (trigger_id, agent_id, kind, schedule_expr, "
                "precheck_cmd_json, task_template_json, enabled, next_fire_at, last_fired_at, "
                "consecutive_failures, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, ?, NULL, 0, ?, ?)",
                t_params,
            )
            self.record_audit(
                tx,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="trigger.created",
                resource_type="trigger",
                resource_id=trigger_id,
                detail={"agent_id": agent_id, "kind": kind, "schedule_expr": clean_expr},
            )
            created = tx.fetchone("SELECT * FROM triggers WHERE trigger_id = ?", (trigger_id,))
        return v.require_row(created, "trigger")

    def get_briefing(self) -> dict[str, object]:
        """Compute calm `$0`-LLM Briefing and strict 3-state Presence from SQLite."""
        return build_briefing(self.db, self.clock)

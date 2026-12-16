"""L2 Company lifecycle, agent/finding CRUD, audit trail, and serialized `0ms` Pause/Resume."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import shutil
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Protocol

from sourdough.company import validators as v
from sourdough.company.validators import policy_from_mapping, policy_to_json
from sourdough.domain import errors as err
from sourdough.domain import policy as kp
from sourdough.domain.clock import now_utc_str

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from sourdough.domain import types as kt
    from sourdough.domain.clock import Clock
    from sourdough.domain.ids import IdGenerator
    from sourdough.domain.ports import SecretStore
    from sourdough.platform.db import CompanyDatabase, ReadSqlTx, SqlTx
    from sourdough.platform.git_cli import GitWorkspace
    from sourdough.platform.secrets import SecretScrubber

__all__ = (
    "UNSET_CONNECTORS",
    "CompanyService",
    "PauseKillCallback",
    "UnsetConnectors",
    "policy_from_mapping",
    "policy_to_json",
)


class UnsetConnectors(Enum):
    """Sentinel distinguishing omitted `allowed_connectors` from explicit `None` reset."""

    UNSET = 0


UNSET_CONNECTORS: Final[UnsetConnectors] = UnsetConnectors.UNSET
_SEVERITY_RANK: Final[Mapping[str, int]] = MappingProxyType(
    {"info": 0, "warning": 1, "critical": 2}
)


def _resolve_updated_connectors_json(
    current_json: object, allowed_connectors: Sequence[str] | UnsetConnectors | None
) -> str | None:
    if isinstance(allowed_connectors, UnsetConnectors):
        return current_json if isinstance(current_json, str) else None
    cleaned = v.validate_allowed_connectors(allowed_connectors)
    return None if cleaned is None else json.dumps(cleaned)


class PauseKillCallback(Protocol):
    """Hook run during `0ms` Pause (urgent before Git barrier, drain after Git barrier)."""

    def __call__(self) -> object:
        """Revoke tokens, cancel pre-connect egress, and kill active worker/check sessions."""


class CompanyService:
    """Sovereign Company OS core service managing identity, agents, findings, and `0ms` Pause."""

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
        if parent["status"] == "waiting_children" and v.count_open_children_tx(tx, pid) == 0:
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
        return v.require_company_row(tx)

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
                db_empty = tx.fetch_int("SELECT COUNT(*) FROM audit_log") == 0
            cancelled = False
            if db_empty and self.git_ws.bare_dir.exists():
                _, c1 = await v.await_shielded(
                    asyncio.to_thread(shutil.rmtree, self.git_ws.bare_dir, ignore_errors=True)
                )
                cancelled = cancelled or c1
            main_sha, c2 = await v.await_shielded(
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
                await v.await_shielded(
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
            new_sha, caller_cancelled = await v.await_shielded(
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
            urgent_errs, urgent_cancelled = await v.await_shielded(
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

            _, drain_cancelled = await v.await_shielded(_drain_and_finalize())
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
                f"cost_basis = {v.CRASH_COST_BASIS_SQL} WHERE status = 'running'",
                (now_after,),
            )
            while True:
                running_tasks, trunc = tx.fetch_bounded(
                    "SELECT task_id FROM tasks WHERE status = 'running'", limit=5000
                )
                for row in running_tasks:
                    tid = str(row["task_id"])
                    nxt = "waiting_children" if v.count_open_children_tx(tx, tid) > 0 else "queued"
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
        allowed_connectors: Sequence[str] | None = None,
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
        clean_conns = v.validate_allowed_connectors(allowed_connectors)
        conns_json = None if clean_conns is None else json.dumps(clean_conns)
        agent_id, now = self.ids.new_id("agent"), now_utc_str(self.clock)
        params = (
            agent_id,
            clean_slug,
            clean_name,
            role_summary.strip(),
            harness,
            clean_model,
            json.dumps(globs),
            conns_json,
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
                "writable_path_globs_json, allowed_connectors_json, daily_budget_micros, status, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                params,
            )
            detail: dict[str, object] = {
                "slug": clean_slug,
                "harness": harness,
                "model": clean_model,
                "allowed_connectors": clean_conns,
            }
            self._audit_founder(tx, "agent.created", "agent", agent_id, detail)
            created = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
        return v.require_row(created, "agent")

    def list_agents(self, *, limit: int = 1000, offset: int = 0) -> dict[str, object]:
        """List registered agents with explicit pagination and truncation indicator."""
        v.validate_page_bounds(limit=limit, offset=offset)
        with self.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT * FROM agents ORDER BY created_at ASC, agent_id ASC LIMIT -1 OFFSET ?",
                (offset,),
                limit=limit,
            )
            total = tx.fetch_int("SELECT COUNT(*) FROM agents")
        return {
            "agents": rows,
            "truncated": trunc,
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    def _retire_agent_tx(self, tx: SqlTx, agent_id: str, now: str) -> None:
        checks = (
            "SELECT COUNT(*) FROM tasks WHERE agent_id = ? AND status = 'running'",
            "SELECT COUNT(*) FROM tasks WHERE agent_id = ? AND pending_merge_id IS NOT NULL",
            "SELECT COUNT(*) FROM sessions WHERE agent_id = ? AND status = 'running'",
            (
                "SELECT COUNT(*) FROM external_actions "
                "WHERE agent_id = ? AND status IN ('executing', 'unknown')"
            ),
            (
                "SELECT COUNT(*) FROM proposals "
                "WHERE agent_id = ? AND fulfillment_status = 'pending'"
            ),
        )
        for q in checks:
            if tx.fetch_int(q, (agent_id,)) > 0:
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
        allowed_connectors: Sequence[str] | UnsetConnectors | None = UNSET_CONNECTORS,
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
            new_globs = (
                json.dumps(
                    list(v.validate_glob_sequence(writable_path_globs, "writable_path_globs"))
                )
                if writable_path_globs is not None
                else str(row["writable_path_globs_json"])
            )
            new_conns_json = _resolve_updated_connectors_json(
                row["allowed_connectors_json"], allowed_connectors
            )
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
                "allowed_connectors_json = ?, daily_budget_micros = ?, role_summary = ?, "
                "updated_at = ? WHERE agent_id = ?",
                (
                    new_status,
                    new_model,
                    new_globs,
                    new_conns_json,
                    new_budget,
                    new_role,
                    now,
                    agent_id,
                ),
            )
            detail: dict[str, object] = {
                "status": new_status,
                "model": new_model,
                "allowed_connectors": (
                    None if new_conns_json is None else json.loads(new_conns_json)
                ),
            }
            self._audit_founder(tx, "agent.updated", "agent", agent_id, detail)
            updated = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
        if new_status == "paused":
            for pause_hook in tuple(self._agent_pause_hooks):
                with contextlib.suppress(RuntimeError, OSError, ValueError):
                    pause_hook(agent_id)
        self.emit_event("agent.updated", {"agent_id": agent_id, "status": new_status})
        return v.require_row(updated, "agent")

    def _validate_supersedes_tx(
        self,
        tx: SqlTx,
        *,
        clean_sup: str | None,
        agent_id: str | None,
        task_id: str | None,
        caller_mode: str | None,
        caller_parent_id: str | None,
    ) -> dict[str, object] | None:
        if clean_sup is None:
            return None
        target = tx.fetchone(
            "SELECT f.agent_id, f.task_id, f.status, f.supersedes_finding_id, "
            "t.mode, t.parent_task_id FROM findings f "
            "LEFT JOIN tasks t ON t.task_id = f.task_id WHERE f.finding_id = ?",
            (clean_sup,),
        )
        if target is None:
            raise err.NotFoundError(
                "finding_not_found", f"Superseded finding not found: {clean_sup}"
            )
        if agent_id is None:
            return dict(target)
        same_task = task_id is not None and target["task_id"] == task_id
        same_review_parent = (
            caller_mode == "review"
            and caller_parent_id is not None
            and target["mode"] == "review"
            and target["parent_task_id"] == caller_parent_id
        )
        if (
            target["agent_id"] != agent_id
            or str(target["status"]) != "open"
            or not (same_task or same_review_parent)
        ):
            raise err.ForbiddenError(
                "finding_supersede_forbidden",
                "Cannot supersede another agent's, non-open, or out-of-scope finding.",
            )
        return dict(target)

    def _dismiss_superseded_and_prior_review_findings_tx(
        self,
        tx: SqlTx,
        *,
        new_finding_id: str,
        agent_id: str | None,
        task_id: str | None,
        caller_mode: str | None,
        caller_parent_id: str | None,
        caller_target_sha: str | None,
        caller_created_at: str | None,
        outcome: str | None,
        reviewed_sha: str | None,
        supersedes_finding_id: str | None,
        now: str,
    ) -> None:
        if supersedes_finding_id is not None:
            tx.execute(
                "UPDATE findings SET status = 'dismissed', updated_at = ? "
                "WHERE finding_id = ? AND status = 'open'",
                (now, supersedes_finding_id),
            )
        if (
            task_id is None
            or caller_mode != "review"
            or not caller_parent_id
            or caller_created_at is None
            or not caller_target_sha
            or outcome not in {"approved", "changes_requested"}
            or (reviewed_sha or "").lower() != caller_target_sha.lower()
        ):
            return
        tx.execute(
            "UPDATE findings SET status = 'dismissed', updated_at = ? "
            "WHERE status = 'open' AND finding_id != ? AND task_id IN ("
            "  SELECT task_id FROM tasks WHERE parent_task_id = ? AND mode = 'review' "
            "  AND task_id != ? AND status IN ('done', 'failed', 'cancelled') "
            "  AND COALESCE(target_sha, '') != COALESCE(?, '') "
            "  AND (created_at < ? OR (created_at = ? AND task_id < ?))"
            ") AND json_type(evidence_json) = 'object' "
            "AND json_extract(evidence_json, '$.outcome') IN ('approved', 'changes_requested')",
            (
                now,
                new_finding_id,
                caller_parent_id,
                task_id,
                caller_target_sha,
                caller_created_at,
                caller_created_at,
                task_id,
            ),
        )
        if agent_id is None:
            return
        if outcome == "approved":
            tx.execute(
                "UPDATE findings SET status = 'dismissed', updated_at = ? "
                "WHERE status = 'open' AND finding_id != ? AND agent_id = ? AND task_id IN ("
                "  SELECT task_id FROM tasks WHERE parent_task_id = ? AND mode = 'review' "
                "  AND (task_id = ? OR (status IN ('done', 'failed', 'cancelled') "
                "    AND (created_at < ? OR (created_at = ? AND task_id < ?))))"
                ") AND json_type(evidence_json) = 'object' "
                "AND json_extract(evidence_json, '$.outcome') = 'changes_requested'",
                (
                    now,
                    new_finding_id,
                    agent_id,
                    caller_parent_id,
                    task_id,
                    caller_created_at,
                    caller_created_at,
                    task_id,
                ),
            )
            return
        eff_sha = reviewed_sha or caller_target_sha or ""
        tx.execute(
            "UPDATE findings SET status = 'dismissed', updated_at = ? "
            "WHERE status = 'open' AND finding_id != ? AND agent_id = ? AND task_id IN ("
            "  SELECT task_id FROM tasks WHERE parent_task_id = ? AND mode = 'review'"
            ") AND json_type(evidence_json) = 'object' "
            "AND json_extract(evidence_json, '$.outcome') = 'approved' "
            "AND COALESCE(json_extract(evidence_json, '$.reviewed_sha'), '') = ?",
            (now, new_finding_id, agent_id, caller_parent_id, eff_sha),
        )

    def _normalize_finding_evidence(
        self,
        evidence: Mapping[str, object] | None,
        *,
        require_observations: bool,
        verdict_recorded_at: str | None,
        verdict_seq: int | None,
    ) -> tuple[str | None, str | None, str]:
        ev_dict: dict[str, object] = dict(evidence or {})
        ev_dict.pop("verdict_recorded_at", None)
        ev_dict.pop("verdict_seq", None)
        raw_out = ev_dict.get("outcome")
        clean_out: str | None = None
        if raw_out is not None:
            if not isinstance(raw_out, str):
                raise err.ValidationError("invalid_finding", "evidence.outcome must be a string.")
            clean_out = raw_out.strip().lower()
            if clean_out not in {"approved", "changes_requested"}:
                raise err.ValidationError(
                    "invalid_finding",
                    f"evidence.outcome must be 'approved' or 'changes_requested', got {raw_out!r}.",
                )
            ev_dict["outcome"] = clean_out
        if clean_out is not None or require_observations:
            ev_dict["observations"] = list(kp.validate_review_observations(ev_dict))
        if clean_out is not None:
            if verdict_recorded_at is not None:
                ev_dict["verdict_recorded_at"] = verdict_recorded_at
            if verdict_seq is not None:
                ev_dict["verdict_seq"] = verdict_seq
        raw_sha = ev_dict.get("reviewed_sha")
        rev_sha = raw_sha.strip().lower() if isinstance(raw_sha, str) and raw_sha.strip() else None
        ev_json = json.dumps(v.scrub_json_value(self.scrubber, ev_dict), sort_keys=True)
        return clean_out, rev_sha, ev_json

    def _prepare_finding_inputs(
        self,
        *,
        severity: kt.FindingSeverity,
        title: str,
        summary: str,
        evidence: Mapping[str, object] | None,
        agent_id: str | None,
        dedup_key: str | None,
        supersedes_finding_id: str | None,
        update_if_exists: bool,
        require_observations: bool,
        verdict_recorded_at: str | None = None,
        verdict_seq: int | None = None,
    ) -> tuple[str, str, str | None, str | None, str | None, str | None, str]:
        if severity not in v.VALID_FINDING_SEVERITIES:
            raise err.ValidationError("invalid_finding", f"Invalid severity: {severity!r}")
        clean_title = self.scrubber.scrub_text(title.strip())
        if not clean_title:
            raise err.ValidationError("invalid_finding", "Finding title cannot be blank.")
        clean_summary = self.scrubber.scrub_text(summary.strip())
        clean_dedup = dedup_key.strip() or None if dedup_key is not None else None
        clean_sup = (
            supersedes_finding_id.strip() or None if supersedes_finding_id is not None else None
        )
        if (
            not (agent_id is None and not update_if_exists)
            and clean_dedup is not None
            and self.scrubber.contains_secret(clean_dedup)
        ):
            raise err.ValidationError(
                "secret_leak_detected", "Finding dedup_key cannot contain secret."
            )
        clean_out, rev_sha, ev_json = self._normalize_finding_evidence(
            evidence,
            require_observations=require_observations,
            verdict_recorded_at=verdict_recorded_at,
            verdict_seq=verdict_seq,
        )
        return clean_title, clean_summary, clean_dedup, clean_sup, clean_out, rev_sha, ev_json

    def _next_review_verdict_seq_tx(
        self, tx: SqlTx, *, caller_parent_id: str | None, agent_id: str | None
    ) -> int | None:
        if caller_parent_id is None or agent_id is None:
            return None
        cur_max = tx.fetch_int(
            "SELECT COALESCE(MAX(CASE "
            "  WHEN json_type(f.evidence_json) = 'object' "
            "  AND json_type(f.evidence_json, '$.verdict_seq') = 'integer' "
            "  THEN CAST(json_extract(f.evidence_json, '$.verdict_seq') AS INTEGER) ELSE 0 "
            "END), 0) FROM findings f JOIN tasks rt ON rt.task_id = f.task_id "
            "WHERE rt.parent_task_id = ? AND rt.mode = 'review' AND f.agent_id = ?",
            (caller_parent_id, agent_id),
        )
        return cur_max + 1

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
        supersedes_finding_id: str | None = None,
        update_if_exists: bool = True,
    ) -> dict[str, object]:
        """Persist or deduplicate one `Finding` inside an existing write transaction."""
        caller_task = (
            tx.fetchone(
                "SELECT mode, parent_task_id, target_sha, created_at FROM tasks WHERE task_id = ?",
                (task_id,),
            )
            if task_id is not None
            else None
        )
        caller_mode = str(caller_task["mode"]) if caller_task is not None else None
        caller_parent_id = (
            str(caller_task["parent_task_id"])
            if caller_task is not None and caller_task["parent_task_id"] is not None
            else None
        )
        caller_target_sha = (
            str(caller_task["target_sha"])
            if caller_task is not None and caller_task["target_sha"] is not None
            else None
        )
        caller_created_at = (
            str(caller_task["created_at"])
            if caller_task is not None and caller_task["created_at"] is not None
            else None
        )
        now = now_utc_str(self.clock)
        verdict_seq = (
            self._next_review_verdict_seq_tx(
                tx, caller_parent_id=caller_parent_id, agent_id=agent_id
            )
            if caller_mode == "review"
            else None
        )
        clean_title, clean_summary, clean_dedup, clean_sup, outcome, rev_sha, ev_json = (
            self._prepare_finding_inputs(
                severity=severity,
                title=title,
                summary=summary,
                evidence=evidence,
                agent_id=agent_id,
                dedup_key=dedup_key,
                supersedes_finding_id=supersedes_finding_id,
                update_if_exists=update_if_exists,
                require_observations=(caller_mode == "review"),
                verdict_recorded_at=now,
                verdict_seq=verdict_seq,
            )
        )
        sup_target = self._validate_supersedes_tx(
            tx,
            clean_sup=clean_sup,
            agent_id=agent_id,
            task_id=task_id,
            caller_mode=caller_mode,
            caller_parent_id=caller_parent_id,
        )
        if clean_dedup is not None:
            existing = tx.fetchone(
                "SELECT * FROM findings WHERE dedup_key = ? AND status = 'open'", (clean_dedup,)
            )
            if existing is not None:
                if not update_if_exists:
                    return dict(existing)
                if existing["agent_id"] != agent_id or (
                    task_id is not None and existing["task_id"] != task_id
                ):
                    raise err.ForbiddenError(
                        "finding_dedup_owner_mismatch",
                        "Cannot overwrite an open finding owned by another agent or task.",
                    )
                cur_fid = str(existing["finding_id"])
                if clean_sup == cur_fid or (
                    sup_target is not None and sup_target["supersedes_finding_id"] == cur_fid
                ):
                    raise err.ValidationError(
                        "invalid_finding",
                        "Finding cannot supersede itself or create a supersession cycle.",
                    )
                cur_sev = str(existing["severity"])
                eff_sev = (
                    severity
                    if _SEVERITY_RANK.get(severity, 0) >= _SEVERITY_RANK.get(cur_sev, 0)
                    else cur_sev
                )
                tx.execute(
                    "UPDATE findings SET severity = ?, summary = ?, evidence_json = ?, "
                    "supersedes_finding_id = COALESCE(?, supersedes_finding_id), updated_at = ? "
                    "WHERE finding_id = ?",
                    (eff_sev, clean_summary, ev_json, clean_sup, now, cur_fid),
                )
                self._dismiss_superseded_and_prior_review_findings_tx(
                    tx,
                    new_finding_id=cur_fid,
                    agent_id=agent_id,
                    task_id=task_id,
                    caller_mode=caller_mode,
                    caller_parent_id=caller_parent_id,
                    caller_target_sha=caller_target_sha,
                    caller_created_at=caller_created_at,
                    outcome=outcome,
                    reviewed_sha=rev_sha,
                    supersedes_finding_id=clean_sup,
                    now=now,
                )
                updated_row = tx.fetchone(
                    "SELECT * FROM findings WHERE finding_id = ?",
                    (cur_fid,),
                )
                return v.require_row(updated_row, "finding")
        finding_id = self.ids.new_id("finding")
        f_params = (
            finding_id,
            task_id,
            session_id,
            agent_id,
            clean_sup,
            clean_dedup,
            severity,
            clean_title,
            clean_summary,
            ev_json,
            now,
            now,
        )
        tx.execute(
            "INSERT INTO findings (finding_id, task_id, session_id, agent_id, "
            "supersedes_finding_id, dedup_key, severity, title, summary, evidence_json, status, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
            f_params,
        )
        self._dismiss_superseded_and_prior_review_findings_tx(
            tx,
            new_finding_id=finding_id,
            agent_id=agent_id,
            task_id=task_id,
            caller_mode=caller_mode,
            caller_parent_id=caller_parent_id,
            caller_target_sha=caller_target_sha,
            caller_created_at=caller_created_at,
            outcome=outcome,
            reviewed_sha=rev_sha,
            supersedes_finding_id=clean_sup,
            now=now,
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
        supersedes_finding_id: str | None = None,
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
                supersedes_finding_id=supersedes_finding_id,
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

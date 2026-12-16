"""L2 session-runtime helpers: worker prompts, clone lifecycle, operating budgets, findings."""

from __future__ import annotations

import contextlib
import json
import shutil
import stat
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Protocol

from sourdough.company.tasks import parse_stored_owned_paths
from sourdough.company.validators import CRASH_COST_BASIS_SQL
from sourdough.domain.errors import InvariantError, NotFoundError, SourdoughError
from sourdough.domain.policy import evaluate_operating_budget, review_daily_limit_micros
from sourdough.platform.containment import make_tree_writable_nofollow

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping

    from sourdough.company.company import CompanyService
    from sourdough.domain.types import CompanyPolicy, TaskMode
    from sourdough.platform.db import ReadSqlTx, SqlTx

MODE_TOOLS: Final[Mapping[TaskMode, tuple[str, ...]]] = MappingProxyType(
    {
        "standard": (
            "sourdough_submit",
            "sourdough_external_call",
            "sourdough_request_decision",
            "sourdough_spawn_task",
            "sourdough_record_finding",
            "sourdough_schedule_trigger",
            "sourdough_company_state",
        ),
        "review": (
            "sourdough_record_finding",
            "sourdough_company_state",
        ),
        "blind_research": (
            "sourdough_external_call",
            "sourdough_record_finding",
            "sourdough_company_state",
        ),
    }
)


class McpSessionRegistry(Protocol):
    """Minimal L2 session-token registry contract consumed by `Scheduler`."""

    def issue_session_token(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        mode: TaskMode,
        clone_dir: pathlib.Path,
    ) -> str:
        """Issue one ephemeral CSPRNG MCP token bound to the running session."""

    def revoke_session(self, session_id: str) -> None:
        """Revoke one session MCP token immediately."""

    def revoke_all(self) -> int:
        """Revoke all active session MCP tokens (`0ms` Pause)."""


def remove_path_sync(path: pathlib.Path) -> None:
    """Safely remove a file, symlink, or directory tree (including read-only review clones)."""
    try:
        st = path.lstat()
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        return
    with contextlib.suppress(OSError):
        make_tree_writable_nofollow(path)
    with contextlib.suppress(OSError):
        shutil.rmtree(path)


def clean_dir_children_sync(root: pathlib.Path) -> None:
    """Remove all files, symlinks, and subdirectories inside `root`."""
    if not root.exists():
        return
    for child in list(root.iterdir()):
        remove_path_sync(child)


def build_worker_prompt(*, task: dict[str, object], mode: TaskMode, charter_md: str) -> str:
    """Build deterministic worker prompt separating instructions from numbered updates."""
    lines: list[str] = [
        f"TASK_ID: {task['task_id']}",
        f"MODE: {mode}",
        f"TITLE: {task['title']}",
        f"LATEST_UPDATE_SEQ: {task['latest_update_seq']}",
    ]
    if task.get("claim_key"):
        lines.append(f"CLAIM_KEY: {task['claim_key']}")
    owned = parse_stored_owned_paths(task.get("owned_paths_json"))
    if owned:
        lines.append(f"OWNED_PATHS: {json.dumps(list(owned))}")
    lines.append("")
    if mode != "blind_research" and charter_md.strip():
        lines.extend(["## Company Charter (COMPANY.md)", charter_md.strip(), ""])
    lines.extend(["## Original Instructions", str(task["instructions"]).strip(), ""])
    raw_updates = json.loads(str(task["updates_json"]))
    if isinstance(raw_updates, list) and raw_updates:
        lines.append("## Chronological Updates (Newer Facts Supersede Prior Assumptions)")
        lines.extend(
            f"- [seq={it.get('seq')} | {it.get('received_at')} | {it.get('source')}] "
            f"{it.get('text')}"
            for it in raw_updates
            if isinstance(it, dict)
        )
        lines.append("")
    if mode == "standard":
        lines.append(
            "Deliver completed work by calling `sourdough_submit` with `summary` and "
            f"`expected_update_seq={task['latest_update_seq']}` (or current `latest_update_seq` "
            "from `sourdough_company_state`)."
        )
    elif mode == "review":
        lines.append(
            "Clean-room review on a read-only checkout. Complete strictly by calling "
            f"`sourdough_record_finding` with `reviewed_sha={task['target_sha']!r}`, "
            "`outcome` in {'approved', 'changes_requested'}, and non-empty verbatim "
            "`evidence.observations` ([{source, excerpt}])."
        )
    else:
        lines.append(
            "Blind research task in an isolated empty directory. Complete strictly by "
            "calling `sourdough_record_finding` with evidence-backed findings."
        )
    return "\n".join(lines) + "\n"


def increment_budget_windows_tx(
    tx: SqlTx,
    *,
    company_id: str,
    agent_id: str,
    day_key: str,
    month_key: str,
    cost_micros: int,
    now: str,
    mode: TaskMode = "standard",
) -> None:
    """Atomically add integer operating `cost_micros` across company/agent/review windows."""
    if cost_micros <= 0:
        return
    windows = [
        ("company_daily", company_id, day_key),
        ("company_monthly", company_id, month_key),
        ("agent_daily", agent_id, day_key),
    ]
    if mode == "review":
        windows.append(("review_daily", company_id, day_key))
    for wk, scope, key in windows:
        tx.execute(
            "INSERT INTO budget_windows (window_kind, scope_ref, window_key, spent_micros, "
            "financial_committed_micros, updated_at) VALUES (?, ?, ?, ?, 0, ?) "
            "ON CONFLICT(window_kind, scope_ref, window_key) DO UPDATE SET "
            "spent_micros = spent_micros + excluded.spent_micros, updated_at = excluded.updated_at",
            (wk, scope, key, cost_micros, now),
        )


def _read_spent_micros(tx: ReadSqlTx, window_kind: str, scope_ref: str, window_key: str) -> int:
    return tx.fetch_int(
        "SELECT spent_micros FROM budget_windows "
        "WHERE window_kind = ? AND scope_ref = ? AND window_key = ?",
        (window_kind, scope_ref, window_key),
    )


def budget_exhaustion_reason_tx(
    tx: ReadSqlTx,
    *,
    company_id: str,
    agent_id: str,
    policy: CompanyPolicy,
    day_key: str,
    month_key: str,
    mode: TaskMode = "standard",
) -> tuple[str, str] | None:
    """Evaluate operating & review budgets, returning `(dedup_key, reason)` when capped."""
    ag_limit = tx.fetch_int(
        "SELECT daily_budget_micros FROM agents WHERE agent_id = ?", (agent_id,)
    )
    c_day = _read_spent_micros(tx, "company_daily", company_id, day_key)
    c_mon = _read_spent_micros(tx, "company_monthly", company_id, month_key)
    a_day = _read_spent_micros(tx, "agent_daily", agent_id, day_key)
    ev = evaluate_operating_budget(
        company_daily_spent_micros=c_day,
        company_monthly_spent_micros=c_mon,
        agent_daily_spent_micros=a_day,
        agent_daily_budget_micros=ag_limit,
        policy=policy,
    )
    if ev.allowed:
        if mode == "review":
            rev_limit = review_daily_limit_micros(policy)
            rev_spent = _read_spent_micros(tx, "review_daily", company_id, day_key)
            if rev_spent >= rev_limit:
                msg = (
                    f"review_daily budget cap exhausted ({rev_spent}/{rev_limit}, "
                    f"{policy.review_budget_cap_bps} bps of daily_budget_micros)."
                )
                return f"review_budget_exhausted:{company_id}:{day_key}", msg
        return None
    mapping = {
        "company_daily_budget_exceeded": (
            "company_daily",
            company_id,
            day_key,
            c_day,
            policy.daily_budget_micros,
        ),
        "company_monthly_budget_exceeded": (
            "company_monthly",
            company_id,
            month_key,
            c_mon,
            policy.monthly_budget_micros,
        ),
        "agent_daily_budget_exceeded": ("agent_daily", agent_id, day_key, a_day, ag_limit),
    }
    matched = mapping.get(ev.code)
    if matched is None:
        raise InvariantError(
            "unknown_budget_code", f"Unexpected operating budget code: {ev.code!r}"
        )
    wk, scope, wkey, spent, limit = matched
    return (
        f"budget_exhausted:{wk}:{scope}:{wkey}",
        f"{wk} operating budget exhausted ({spent}/{limit}).",
    )


def should_checkpoint_standard_tx(tx: ReadSqlTx, task_id: str, task_status: str) -> bool:
    """True when a standard task clone holds unsubmitted WIP (running or non-gated block)."""
    if task_status == "running":
        return True
    if task_status != "blocked_proposal":
        return False
    gated = tx.fetchone(
        "SELECT 1 FROM proposals WHERE task_id = ? AND action_kind = 'gated_merge' "
        "AND (status = 'pending' OR fulfillment_status = 'pending')",
        (task_id,),
    )
    return gated is None


def is_session_launch_allowed(company: CompanyService, session_id: str) -> bool:
    """Re-verify company active and session still running right before issuing tokens."""
    with company.db.read_tx() as tx:
        comp = tx.fetchone("SELECT status FROM company WHERE singleton_slot = 1")
        ses = tx.fetchone("SELECT status FROM sessions WHERE session_id = ?", (session_id,))
    return (
        comp is not None
        and comp["status"] == "active"
        and ses is not None
        and ses["status"] == "running"
    )


def checkpoint_clone_sync(
    company: CompanyService,
    *,
    clone_dir: pathlib.Path,
    base_sha: str,
    task_id: str,
    summary: str,
) -> tuple[str | None, str | None]:
    """Commit unsubmitted worker clone edits to `refs/tasks/<task_id>` or return scrubbed error."""
    if not clone_dir.exists():
        return None, None
    try:
        snap = company.git_ws.stage_worker_snapshot(
            clone_dir, task_id=task_id, base_sha=base_sha, message=summary
        )
    except (SourdoughError, OSError) as exc:
        return None, company.scrubber.scrub_text(str(exc))[:300]
    return (snap.commit_sha if snap.has_changes else None), None


def prepare_session_clone_sync(
    company: CompanyService, *, session_id: str, task_row: dict[str, object], mode: TaskMode
) -> tuple[pathlib.Path, str]:
    """Prepare isolated per-session clone according to `standard`, `review`, or `blind_research`."""
    if mode == "blind_research":
        return company.git_ws.prepare_worker_clone(session_id, mode="blind_research"), ""
    if mode == "review":
        target = str(task_row["target_sha"] or task_row["base_sha"] or company.git_ws.main_sha())
        return company.git_ws.prepare_worker_clone(
            session_id, mode="review", ref_sha=target
        ), target
    start_sha = str(task_row["base_sha"] or company.git_ws.main_sha())
    return company.git_ws.prepare_worker_clone(
        session_id, mode="standard", ref_sha=start_sha
    ), start_sha


def read_charter_sync(company: CompanyService) -> str:
    """Read `COMPANY.md` at live `main` SHA for prompt construction."""
    with contextlib.suppress(NotFoundError, SourdoughError):
        return company.git_ws.read_blob_at_ref(company.git_ws.main_sha(), "COMPANY.md").decode(
            "utf-8", errors="replace"
        )
    return ""


__all__ = (
    "CRASH_COST_BASIS_SQL",
    "MODE_TOOLS",
    "McpSessionRegistry",
    "budget_exhaustion_reason_tx",
    "build_worker_prompt",
    "checkpoint_clone_sync",
    "clean_dir_children_sync",
    "increment_budget_windows_tx",
    "is_session_launch_allowed",
    "prepare_session_clone_sync",
    "read_charter_sync",
    "remove_path_sync",
    "should_checkpoint_standard_tx",
)

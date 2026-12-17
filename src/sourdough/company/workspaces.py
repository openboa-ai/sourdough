"""Dual-Plane `Workspace` management (`company.git` + `0..N` `attached_git` repositories)."""

from __future__ import annotations

import json
import pathlib
from typing import TYPE_CHECKING

from sourdough.company.runtime import (
    CompanyRuntime,
    get_company_required,
    row_to_workspace,
    write_audit,
)
from sourdough.domain.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from sourdough.domain.ids import new_id
from sourdough.domain.policy import normalize_repo_path, validate_slug
from sourdough.domain.types import StandingCheckSpec, WorkspaceRecord
from sourdough.platform.git_cli import (
    commit_direct_files_cas,
    read_file_at_ref,
    resolve_ref_sha,
)

if TYPE_CHECKING:
    from sourdough.platform.db import WriteTransaction


def get_workspace_by_id(
    rt: CompanyRuntime, workspace_id: str, *, tx: WriteTransaction | None = None
) -> WorkspaceRecord:
    """Fetch a registered `WorkspaceRecord` by `workspace_id`."""
    sql = "SELECT * FROM workspaces WHERE workspace_id = ?"
    row = (
        tx.fetchone(sql, (workspace_id,))
        if tx is not None
        else rt.db.fetchone(sql, (workspace_id,))
    )
    if row is None:
        raise NotFoundError("workspace_not_found", f"Workspace {workspace_id!r} not found.")
    return row_to_workspace(dict(row))


def get_workspace_by_slug(
    rt: CompanyRuntime, slug: str, *, tx: WriteTransaction | None = None
) -> WorkspaceRecord:
    """Fetch a registered `WorkspaceRecord` by unique `slug`."""
    sql = "SELECT * FROM workspaces WHERE slug = ?"
    row = tx.fetchone(sql, (slug,)) if tx is not None else rt.db.fetchone(sql, (slug,))
    if row is None:
        raise NotFoundError("workspace_not_found", f"Workspace slug {slug!r} not found.")
    return row_to_workspace(dict(row))


def list_workspaces(rt: CompanyRuntime) -> tuple[WorkspaceRecord, ...]:
    """List all registered workspaces ordered with built-in `company` first."""
    rows = rt.db.fetchall("SELECT * FROM workspaces ORDER BY (kind != 'company'), slug")
    return tuple(row_to_workspace(dict(r)) for r in rows)


async def attach_git_workspace(
    rt: CompanyRuntime,
    *,
    slug: str,
    root_path: str,
    default_branch: str = "main",
    check_policy_json: str = "{}",
) -> WorkspaceRecord:
    """Attach an existing external Git repository as an `attached_git` workspace."""
    clean_slug = validate_slug(slug, label="workspace_slug")
    if clean_slug == "company":
        raise ConflictError("reserved_workspace_slug", "'company' is reserved for built-in repo.")
    repo_path = pathlib.Path(root_path).resolve()
    if not repo_path.is_dir():
        raise ValidationError("invalid_workspace_path", f"Repository path not found: {repo_path}")
    await resolve_ref_sha(repo_path, f"refs/heads/{default_branch}")
    wid = new_id("workspace")
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        get_company_required(rt, tx=tx)
        tx.execute(
            """
            INSERT INTO workspaces
              (workspace_id, slug, kind, root_path, default_branch, check_policy_json,
               enabled, created_at, updated_at)
            VALUES (?, ?, 'attached_git', ?, ?, ?, 1, ?, ?)
            """,
            (wid, clean_slug, str(repo_path), default_branch, check_policy_json, now, now),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="workspace.attached",
            resource_type="workspace",
            resource_id=wid,
            detail={"slug": clean_slug, "default_branch": default_branch},
        )
        row = tx.fetchone("SELECT * FROM workspaces WHERE workspace_id = ?", (wid,))
    if row is None:
        raise NotFoundError("workspace_not_found", "Attached workspace disappeared.")
    ws = row_to_workspace(dict(row))
    rt.events.publish("workspace.attached", now, {"workspace_id": wid, "slug": clean_slug})
    return ws


def update_workspace(
    rt: CompanyRuntime,
    workspace_id: str,
    *,
    enabled: bool | None = None,
    default_branch: str | None = None,
    check_policy_json: str | None = None,
) -> WorkspaceRecord:
    """Update workspace flags or check policy."""
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        ws = get_workspace_by_id(rt, workspace_id, tx=tx)
        if ws.kind == "company" and enabled is False:
            raise ForbiddenError(
                "cannot_disable_company_workspace", "Built-in company workspace stays enabled."
            )
        new_enabled = ws.enabled if enabled is None else enabled
        new_branch = ws.default_branch if default_branch is None else default_branch
        new_policy = ws.check_policy_json if check_policy_json is None else check_policy_json
        tx.execute(
            """
            UPDATE workspaces
            SET enabled = ?, default_branch = ?, check_policy_json = ?, updated_at = ?
            WHERE workspace_id = ?
            """,
            (1 if new_enabled else 0, new_branch, new_policy, now, workspace_id),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="workspace.updated",
            resource_type="workspace",
            resource_id=workspace_id,
            detail={"enabled": new_enabled, "default_branch": new_branch},
        )
        row = tx.fetchone("SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,))
    if row is None:
        raise NotFoundError("workspace_not_found", f"Workspace {workspace_id!r} not found.")
    return row_to_workspace(dict(row))


async def read_workspace_file(rt: CompanyRuntime, workspace_slug: str, rel_path: str) -> str:
    """Read UTF-8 content of `rel_path` on the workspace's default branch."""
    ws = get_workspace_by_slug(rt, workspace_slug)
    norm = normalize_repo_path(rel_path)
    return await read_file_at_ref(
        pathlib.Path(ws.root_path),
        norm,
        ref=f"refs/heads/{ws.default_branch}",
    )


async def write_protected_file(
    rt: CompanyRuntime,
    *,
    workspace_slug: str,
    rel_path: str,
    content: str,
    reason: str = "Founder protected file update",
) -> str:
    """Founder-only direct CAS commit to `COMPANY.md`, `.sourdough/checks.json`, or meta-skills."""
    ws = get_workspace_by_slug(rt, workspace_slug)
    norm = normalize_repo_path(rel_path)
    if norm.lower() == ".sourdough/checks.json":
        parse_standing_checks_json(content)
    async with rt.workspace_git_lock:
        repo_path = pathlib.Path(ws.root_path)
        head_sha = await resolve_ref_sha(repo_path, f"refs/heads/{ws.default_branch}")
        new_sha = await commit_direct_files_cas(
            repo_path,
            rt.staging_dir,
            branch=ws.default_branch,
            expected_branch_sha=head_sha,
            files={norm: content},
            commit_message=f"Founder update {norm}: {reason}",
        )
    with rt.db.write_tx() as tx:
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="workspace.protected_file_updated",
            resource_type="workspace",
            resource_id=ws.workspace_id,
            detail={"path": norm, "commit_sha": new_sha},
        )
    return new_sha


def parse_standing_checks_json(raw: str) -> tuple[StandingCheckSpec, ...]:
    """Validate and parse `.sourdough/checks.json` into immutable `StandingCheckSpec` tuples."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError("invalid_checks_json", f"Invalid JSON in checks.json: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValidationError("invalid_checks_json", "checks.json root must be an object.")
    raw_checks = parsed.get("checks", [])
    if not isinstance(raw_checks, list):
        raise ValidationError("invalid_checks_json", "checks.json 'checks' must be a list.")
    specs: list[StandingCheckSpec] = []
    for item in raw_checks:
        if not isinstance(item, dict):
            raise ValidationError("invalid_checks_json", "Each check must be an object.")
        name = str(item.get("name", "")).strip()
        cmd = item.get("command")
        timeout = int(item.get("timeout_seconds", 60))
        if (
            not name
            or not isinstance(cmd, list)
            or not cmd
            or not all(isinstance(a, str) and a for a in cmd)
            or timeout <= 0
        ):
            raise ValidationError("invalid_checks_json", f"Invalid standing check spec: {item!r}")
        specs.append(StandingCheckSpec(name=name, command=tuple(cmd), timeout_seconds=timeout))
    return tuple(specs)


async def load_standing_checks(
    workspace: WorkspaceRecord, *, ref: str | None = None
) -> tuple[StandingCheckSpec, ...]:
    """Load `.sourdough/checks.json` from `workspace` at `ref` (returns `()` if absent)."""
    target_ref = ref or f"refs/heads/{workspace.default_branch}"
    try:
        raw = await read_file_at_ref(
            pathlib.Path(workspace.root_path), ".sourdough/checks.json", ref=target_ref
        )
    except NotFoundError:
        return ()
    return parse_standing_checks_json(raw)

"""Workspace management (`company` directory + external `git` / `directory` surfaces)."""

from __future__ import annotations

import hashlib
import pathlib
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal

from sourdough.company.runtime import (
    CompanyRuntime,
    get_company_required,
    row_to_workspace,
    write_audit,
)
from sourdough.domain.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from sourdough.domain.ids import new_id
from sourdough.domain.policy import normalize_repo_path, validate_slug
from sourdough.platform.git_cli import read_file_at_ref, resolve_ref_sha
from sourdough.platform.host_files import (
    assert_safe_external_workspace_root,
    read_relpath_nofollow,
    write_relpath_nofollow,
)

if TYPE_CHECKING:
    from sourdough.domain.types import WorkspaceRecord
    from sourdough.platform.db import WriteTransaction

_CHARTER_PATH_MAP: Final[MappingProxyType[str, str]] = MappingProxyType(
    {
        "company.md": "COMPANY.md",
        "charter/company.md": "COMPANY.md",
        "founder-decisions.md": "founder-decisions.md",
        "charter/founder-decisions.md": "founder-decisions.md",
        "memory/company/founder-decisions.md": "founder-decisions.md",
    }
)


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


async def attach_workspace(
    rt: CompanyRuntime,
    *,
    slug: str,
    root_path: str,
    kind: Literal["git", "directory"] = "git",
    default_branch: str = "main",
) -> WorkspaceRecord:
    """Attach an external Git repository (`kind='git'`) or directory (`kind='directory'`)."""
    clean_slug = validate_slug(slug, label="workspace_slug")
    if clean_slug == "company":
        raise ConflictError("reserved_workspace_slug", "'company' is reserved for built-in space.")
    repo_path = assert_safe_external_workspace_root(rt.company_dir, pathlib.Path(root_path))
    if not repo_path.is_dir():
        raise ValidationError("invalid_workspace_path", f"Workspace path not found: {repo_path}")
    if kind == "git":
        await resolve_ref_sha(repo_path, f"refs/heads/{default_branch}")
    wid = new_id("workspace")
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        get_company_required(rt, tx=tx)
        tx.execute(
            """
            INSERT INTO workspaces
              (workspace_id, slug, kind, root_path, default_branch, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (wid, clean_slug, kind, str(repo_path), default_branch, now, now),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="workspace.attached",
            resource_type="workspace",
            resource_id=wid,
            detail={"slug": clean_slug, "kind": kind, "default_branch": default_branch},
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
) -> WorkspaceRecord:
    """Update workspace flags or default branch."""
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        ws = get_workspace_by_id(rt, workspace_id, tx=tx)
        if ws.kind == "company" and enabled is False:
            raise ForbiddenError(
                "cannot_disable_company_workspace", "Built-in company workspace stays enabled."
            )
        new_enabled = ws.enabled if enabled is None else enabled
        new_branch = ws.default_branch if default_branch is None else default_branch
        tx.execute(
            """
            UPDATE workspaces
            SET enabled = ?, default_branch = ?, updated_at = ?
            WHERE workspace_id = ?
            """,
            (1 if new_enabled else 0, new_branch, now, workspace_id),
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


def _read_dir_file_safe(base_dir: pathlib.Path, rel_path: str) -> str:
    return read_relpath_nofollow(base_dir, rel_path).decode("utf-8")


async def read_workspace_file(rt: CompanyRuntime, workspace_slug: str, rel_path: str) -> str:
    """Read UTF-8 content of `rel_path` in `workspace_slug`."""
    ws = get_workspace_by_slug(rt, workspace_slug)
    norm = normalize_repo_path(rel_path)
    if ws.kind == "company":
        charter_name = _CHARTER_PATH_MAP.get(norm.lower())
        if charter_name is not None:
            return _read_dir_file_safe(rt.charter_dir, charter_name)
        return _read_dir_file_safe(pathlib.Path(ws.root_path), norm)
    if ws.kind == "git":
        return await read_file_at_ref(
            pathlib.Path(ws.root_path),
            norm,
            ref=f"refs/heads/{ws.default_branch}",
        )
    return _read_dir_file_safe(pathlib.Path(ws.root_path), norm)


async def write_protected_file(
    rt: CompanyRuntime,
    *,
    workspace_slug: str,
    rel_path: str,
    content: str,
    reason: str = "Founder protected file update",
) -> str:
    """Founder-only atomic update to `COMPANY.md` or `founder-decisions.md` in `charter/`."""
    ws = get_workspace_by_slug(rt, workspace_slug)
    if ws.kind != "company":
        raise ForbiddenError(
            "protected_file_company_only",
            "Protected founder files live only in the built-in company workspace.",
        )
    norm = normalize_repo_path(rel_path)
    charter_name = _CHARTER_PATH_MAP.get(norm.lower())
    if charter_name is None:
        raise ForbiddenError(
            "unprotected_path",
            f"Path {norm!r} is not a founder-protected charter file.",
        )
    rt.charter_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw_bytes = content.encode("utf-8")
    write_relpath_nofollow(rt.charter_dir, charter_name, raw_bytes, mode=0o600)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    with rt.db.write_tx() as tx:
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="workspace.protected_file_updated",
            resource_type="workspace",
            resource_id=ws.workspace_id,
            detail={"path": charter_name, "sha256": digest, "reason": reason},
        )
    return digest

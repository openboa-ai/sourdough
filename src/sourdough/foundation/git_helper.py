"""Ultra-thin hardened wrapper over host `git` CLI for Desk (and Workspace) version history."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any

from ..errors import DomainRefused

_GIT_BIN = shutil.which("git") or "/usr/bin/git"
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_DESK_GITIGNORE = ".harness/\nworkspace/\n*.tmp.*\n.DS_Store\n"
_DESK_TRACKED_ROOTS = (".gitignore", "AGENTS.md", "MEMORY.md", "memory", "skills")
_CURATED_TREE_PATHS = (
    "MEMORY.md",
    "memory/topics",
    "memory/tasks",
    "memory/procedures",
)
_SAFE_GIT_CONFIG = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.symlinks=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "gc.auto=0",
)


def validate_git_ref(ref: str, *, label: str = "git_ref") -> str:
    """Validate a Git commit SHA, branch, or tag name strictly against option/path injection."""
    if not isinstance(ref, str):
        raise DomainRefused(f"{label} must be a string")
    clean = ref.strip()
    if (
        not clean
        or clean.startswith("-")
        or clean.endswith(("/", ".", ".lock"))
        or ".." in clean
        or "@{" in clean
        or "//" in clean
        or "/." in clean
        or not _GIT_REF_RE.fullmatch(clean)
    ):
        raise DomainRefused(f"Invalid {label}: {ref!r}")
    return clean


def _hardened_git_env(
    *, author_name: str | None = None, author_email: str | None = None
) -> dict[str, str]:
    env = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "",
        "LC_ALL": "C",
    }
    if author_name:
        clean_name = author_name.replace("\n", " ").replace("\r", " ").strip()[:120]
        if clean_name:
            env["GIT_AUTHOR_NAME"] = clean_name
            env["GIT_COMMITTER_NAME"] = clean_name
    if author_email:
        clean_email = author_email.replace("\n", "").replace("\r", "").strip()[:160]
        if clean_email:
            env["GIT_AUTHOR_EMAIL"] = clean_email
            env["GIT_COMMITTER_EMAIL"] = clean_email
    return env


def run_git(
    cwd: Path,
    *args: str,
    author_name: str | None = None,
    author_email: str | None = None,
    timeout: float = 15.0,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute host `git` with hardened config/env and zero external protocol access."""
    root = cwd.absolute()
    if root.is_symlink() or not root.is_dir():
        raise DomainRefused(f"Git working directory is invalid: {root}")
    cmd = [_GIT_BIN, *_SAFE_GIT_CONFIG, *args]
    try:
        res = subprocess.run(
            cmd,
            cwd=str(root),
            env=_hardened_git_env(author_name=author_name, author_email=author_email),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DomainRefused(f"git command failed: {type(exc).__name__}") from exc
    if check and res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()[:240]
        raise DomainRefused(f"git {args[0] if args else ''} failed: {detail}")
    return res


def _is_git_repo(root: Path) -> bool:
    git_dir = root / ".git"
    return git_dir.is_dir() and not git_dir.is_symlink()


def _write_gitignore_if_needed(root: Path) -> None:
    gi = root / ".gitignore"
    if gi.is_symlink():
        raise DomainRefused("Refusing symlink .gitignore inside Desk")
    if gi.is_file():
        try:
            if gi.read_text(encoding="utf-8") == _DESK_GITIGNORE:
                return
        except OSError:
            pass
    gi.write_text(_DESK_GITIGNORE, encoding="utf-8")
    os.chmod(gi, 0o600)


def _has_head_commit(root: Path) -> bool:
    res = run_git(root, "rev-parse", "--verify", "HEAD", check=False)
    return res.returncode == 0


def _read_desk_scope_exclusions(root: Path) -> set[str]:
    """Fail-closed read of .harness/scope_manifest.json so private notes are NEVER committed to Desk Git."""
    manifest_path = root / ".harness" / "scope_manifest.json"
    if not manifest_path.exists():
        return set()
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise DomainRefused(
            "Invalid .harness/scope_manifest.json; refusing Desk Git staging"
        )
    try:
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainRefused(
            "Unreadable .harness/scope_manifest.json; refusing Desk Git staging"
        ) from exc
    if not isinstance(parsed, dict):
        raise DomainRefused(
            "Malformed .harness/scope_manifest.json; refusing Desk Git staging"
        )
    return {
        str(k).strip()
        for k in parsed.keys()
        if isinstance(k, str) and k.strip() and not str(k).strip().startswith("-")
    }


def _stage_desk_paths(
    root: Path,
    paths: Sequence[str] | None = None,
    *,
    excluded_paths: Collection[str] = (),
) -> list[str]:
    candidates = list(paths) if paths is not None else list(_DESK_TRACKED_ROOTS)
    tracked_out = run_git(root, "ls-files", "-z", check=False).stdout
    tracked = {p for p in tracked_out.split("\0") if p}
    all_excluded = _read_desk_scope_exclusions(root) | {
        str(p).strip()
        for p in excluded_paths
        if isinstance(p, str) and p.strip() and not p.strip().startswith("-")
    }
    tracked_excluded = sorted(rel for rel in all_excluded if rel in tracked)
    if tracked_excluded:
        run_git(
            root,
            "rm",
            "--cached",
            "--ignore-unmatch",
            "--",
            *tracked_excluded,
            check=False,
        )
    to_stage: list[str] = []
    for rel in candidates:
        if rel in all_excluded:
            continue
        p = root / rel
        if p.is_symlink():
            continue
        if p.exists() or any(t == rel or t.startswith(f"{rel}/") for t in tracked):
            to_stage.append(rel)
    excludes = [
        f":(exclude){rel}"
        for rel in sorted(all_excluded)
        if any(rel == r or rel.startswith(f"{r}/") for r in to_stage)
    ]
    if to_stage:
        run_git(root, "add", "-A", "--", *to_stage, *excludes)
    return to_stage + excludes


def ensure_desk_git_repo(
    desk_root: Path,
    *,
    author_name: str = "Sourdough",
    author_email: str = "sourdough@company.local",
) -> None:
    """Initialize a private 0o700 Desk Git repo with .gitignore and an initial HEAD commit."""
    root = desk_root.absolute()
    if root.is_symlink() or not root.is_dir():
        raise DomainRefused("Invalid Desk root for Git initialization")
    _write_gitignore_if_needed(root)
    git_dir = root / ".git"
    if git_dir.is_symlink():
        raise DomainRefused("Refusing symlink .git inside Desk")
    if not git_dir.is_dir():
        init_res = run_git(root, "init", "-b", "main", check=False)
        if init_res.returncode != 0:
            run_git(root, "init")
            run_git(root, "symbolic-ref", "HEAD", "refs/heads/main", check=False)
        os.chmod(git_dir, 0o700)
    if not _has_head_commit(root):
        _stage_desk_paths(root)
        run_git(
            root,
            "commit",
            "--no-verify",
            "--allow-empty",
            "-m",
            "desk: initialize",
            author_name=author_name,
            author_email=author_email,
        )


def commit_desk_snapshot(
    desk_root: Path,
    *,
    message: str,
    author_name: str = "Sourdough",
    author_email: str = "sourdough@company.local",
    tag: str | None = None,
    paths: Sequence[str] | None = None,
    excluded_paths: Collection[str] = (),
) -> str | None:
    """Stage Desk files (excluding restricted paths), commit if dirty, optionally tag HEAD."""
    root = desk_root.absolute()
    ensure_desk_git_repo(root, author_name=author_name, author_email=author_email)
    _stage_desk_paths(root, paths=paths, excluded_paths=excluded_paths)
    dirty = run_git(root, "diff", "--cached", "--quiet", check=False).returncode != 0
    committed = False
    if dirty:
        clean_msg = message.replace("\r", " ").strip()[:240] or "desk: update"
        run_git(
            root,
            "commit",
            "--no-verify",
            "-m",
            clean_msg,
            author_name=author_name,
            author_email=author_email,
        )
        committed = True
    head_sha = run_git(root, "rev-parse", "HEAD").stdout.strip()
    if tag is not None:
        clean_tag = validate_git_ref(tag, label="git_tag")
        run_git(root, "tag", "-f", "--", clean_tag, head_sha)
        return head_sha
    return head_sha if committed else None


def resolve_desk_git_ref(desk_root: Path, ref: str) -> str | None:
    """Resolve a snapshot/dream version_id, Git tag, or commit SHA to a 40-char commit SHA."""
    root = desk_root.absolute()
    if not _is_git_repo(root):
        return None
    clean = validate_git_ref(ref, label="version_id")
    candidates: list[str] = []
    if not clean.startswith(("snapshot/", "dream/")):
        candidates.extend((f"refs/tags/snapshot/{clean}", f"refs/tags/dream/{clean}"))
    candidates.extend((f"refs/tags/{clean}", f"{clean}^{{commit}}"))
    for cand in candidates:
        res = run_git(root, "rev-parse", "--verify", "--quiet", cand, check=False)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return None


def list_desk_snapshot_ids(desk_root: Path, *, limit: int = 20) -> list[str]:
    """Return newest-first snapshot/dream version IDs from Desk Git tags."""
    root = desk_root.absolute()
    if not _is_git_repo(root):
        return []
    cap = max(1, min(50, int(limit)))
    res = run_git(
        root,
        "for-each-ref",
        "--sort=-creatordate",
        "--format=%(creatordate:unix)%09%(refname:short)",
        "refs/tags/snapshot",
        "refs/tags/dream",
        check=False,
    )
    if res.returncode != 0:
        return []
    seen: dict[str, int] = {}
    for line in res.stdout.splitlines():
        if "\t" not in line:
            continue
        ts_raw, tag_name = line.split("\t", 1)
        ts_val = int(ts_raw) if ts_raw.isdigit() else 0
        if tag_name.startswith("snapshot/"):
            vid = tag_name[len("snapshot/") :]
        elif tag_name.startswith("dream/"):
            vid = tag_name[len("dream/") :]
        else:
            continue
        if vid and (vid not in seen or ts_val > seen[vid]):
            seen[vid] = ts_val
    ordered = sorted(seen.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    return [vid for vid, _ts in ordered[:cap]]


def list_desk_commits(desk_root: Path, *, limit: int = 30) -> list[dict[str, Any]]:
    """Return newest-first Desk Git commit metadata."""
    root = desk_root.absolute()
    if not _is_git_repo(root) or not _has_head_commit(root):
        return []
    cap = max(1, min(100, int(limit)))
    res = run_git(
        root,
        "log",
        f"-n{cap}",
        "--format=%H%x1f%h%x1f%aI%x1f%an%x1f%ae%x1f%s%x1f%D",
        check=False,
    )
    if res.returncode != 0:
        return []
    commits: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        parts = line.split("\x1f")
        if len(parts) < 7:
            continue
        refs = [r.strip() for r in parts[6].split(",") if r.strip()]
        commits.append(
            {
                "sha": parts[0],
                "short_sha": parts[1],
                "committed_at": parts[2],
                "author_name": parts[3],
                "author_email": parts[4],
                "subject": parts[5],
                "refs": refs,
            }
        )
    return commits


def read_tree_curated_files(
    desk_root: Path,
    target_ref: str,
    *,
    excluded_paths: Collection[str] = (),
) -> tuple[str, dict[str, str]]:
    """Read curated memory files (MEMORY.md, memory/{topics,tasks,procedures}/) from a Git ref."""
    root = desk_root.absolute()
    sha = resolve_desk_git_ref(root, target_ref)
    if sha is None:
        raise DomainRefused(f"Unknown Dream memory snapshot version: {target_ref!r}")
    excluded = frozenset(excluded_paths)
    ls_res = run_git(
        root, "ls-tree", "-r", "--name-only", "-z", sha, "--", *_CURATED_TREE_PATHS
    )
    files: dict[str, str] = {}
    for rel in sorted(p for p in ls_res.stdout.split("\0") if p):
        if rel in excluded:
            continue
        if rel != "MEMORY.md" and not rel.endswith(".md"):
            continue
        files[rel] = run_git(root, "show", f"{sha}:{rel}").stdout
    return sha, files


def show_desk_commit_diff(
    desk_root: Path,
    commit_ref: str,
    *,
    excluded_paths: Collection[str] = (),
    max_bytes: int = 65_536,
    scrub_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Return commit metadata and unified diff strictly excluding restricted/members-scoped paths (scrubbed BEFORE truncation)."""
    root = desk_root.absolute()
    sha = resolve_desk_git_ref(root, commit_ref)
    if sha is None:
        raise DomainRefused(f"Unknown Desk Git commit: {commit_ref!r}")
    meta_res = run_git(
        root, "show", "--no-patch", "--format=%H%x1f%h%x1f%aI%x1f%an%x1f%ae%x1f%s", sha
    )
    parts = meta_res.stdout.strip().split("\x1f")
    names_res = run_git(root, "show", "--no-renames", "--name-only", "--format=", sha)
    excluded = frozenset(excluded_paths)
    changed_files = [
        rel
        for rel in (ln.strip() for ln in names_res.stdout.splitlines())
        if rel
        and rel not in excluded
        and (
            rel in ("MEMORY.md", "AGENTS.md") or rel.startswith(("memory/", "skills/"))
        )
    ]
    diff_text = ""
    truncated = False
    if changed_files:
        patch_res = run_git(
            root,
            "show",
            "--stat",
            "--patch",
            "--no-color",
            "--format=",
            sha,
            "--",
            *changed_files,
        )
        full_patch = (
            scrub_fn(patch_res.stdout) if scrub_fn is not None else patch_res.stdout
        )
        raw = full_patch.encode("utf-8", errors="replace")
        if len(raw) > max_bytes:
            diff_text = (
                raw[:max_bytes].decode("utf-8", errors="ignore")
                + "\n... [diff truncated]\n"
            )
            truncated = True
        else:
            diff_text = full_patch
    raw_subject = parts[5] if len(parts) > 5 else ""
    clean_subject = scrub_fn(raw_subject) if scrub_fn is not None else raw_subject
    return {
        "sha": parts[0] if len(parts) > 0 else sha,
        "short_sha": parts[1] if len(parts) > 1 else sha[:7],
        "committed_at": parts[2] if len(parts) > 2 else "",
        "author_name": parts[3] if len(parts) > 3 else "",
        "author_email": parts[4] if len(parts) > 4 else "",
        "subject": clean_subject,
        "changed_files": changed_files,
        "diff": diff_text,
        "truncated": truncated,
    }


__all__ = [
    "commit_desk_snapshot",
    "ensure_desk_git_repo",
    "list_desk_commits",
    "list_desk_snapshot_ids",
    "read_tree_curated_files",
    "resolve_desk_git_ref",
    "run_git",
    "show_desk_commit_diff",
    "validate_git_ref",
]

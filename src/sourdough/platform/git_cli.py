"""Thin host `git` CLI adapter (`shell=False`, isolated config, explicit timeouts)."""

from __future__ import annotations

import asyncio
import os
import re
import urllib.parse
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, InvariantError, NotFoundError, ValidationError
from sourdough.platform.host_files import rmtree_nofollow_force

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Sequence

DEFAULT_GIT_TIMEOUT_SECONDS: Final[float] = 60.0
_GIT_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}\Z")
_GIT_REF_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/-]{1,200}\Z")
_SAFE_GIT_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "HOME", "LANG", "LC_ALL")


def _clean_git_env(safe_dirs: Sequence[pathlib.Path] = ()) -> dict[str, str]:
    env = {k: os.environ[k] for k in _SAFE_GIT_ENV_KEYS if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    env.update(
        {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    )
    pairs: list[tuple[str, str]] = [("core.hooksPath", "/dev/null")]
    seen: set[str] = set()
    for raw_dir in safe_dirs:
        res = raw_dir.resolve()
        for cand in (res, res / ".git") if (res / ".git").is_dir() else (res,):
            if (rendered := str(cand)) not in seen:
                seen.add(rendered)
                pairs.append(("safe.directory", rendered))
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for idx, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{idx}"], env[f"GIT_CONFIG_VALUE_{idx}"] = k, v
    return env


def _validate_sha(sha: str) -> str:
    if _GIT_SHA_RE.fullmatch(sha) is None:
        raise ValidationError("invalid_git_sha", f"Invalid Git SHA: {sha!r}")
    return sha


def _validate_ref(ref: str) -> str:
    if _GIT_REF_RE.fullmatch(ref) is None or ".." in ref or ref.startswith(("/", "-")):
        raise ValidationError("invalid_git_ref", f"Invalid Git ref: {ref!r}")
    return ref


def _repo_flag(repo_path: pathlib.Path) -> tuple[str, str]:
    if (repo_path / "HEAD").is_file() and not (repo_path / ".git").exists():
        return ("--git-dir", str(repo_path))
    return ("-C", str(repo_path))


async def run_git(
    args: Sequence[str],
    *,
    cwd: pathlib.Path | None = None,
    timeout: float = DEFAULT_GIT_TIMEOUT_SECONDS,
    check: bool = True,
    safe_dirs: Sequence[pathlib.Path] = (),
) -> tuple[int, str, str]:
    """Run host `git` with `shell=False`, isolated config, and explicit timeout."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd) if cwd is not None else None,
        env=_clean_git_env(safe_dirs),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise InvariantError("git_timeout", f"git {' '.join(args[:2])} timed out.") from exc
    code = proc.returncode if proc.returncode is not None else -1
    out = out_b.decode("utf-8", errors="replace")
    err = err_b.decode("utf-8", errors="replace")
    if check and code != 0:
        sub = next((a for a in args if not a.startswith("-") and "/" not in a), "cmd")
        raise InvariantError(
            "git_command_failed",
            f"git {sub} failed (rc={code}): {err.strip() or out.strip()}",
        )
    return code, out, err


async def resolve_ref_sha(repo_path: pathlib.Path, ref: str = "HEAD") -> str:
    """Resolve `ref` inside `repo_path` to its 40-hex commit SHA."""
    safe_ref = _validate_ref(ref)
    code, out, _ = await run_git(
        (*_repo_flag(repo_path), "rev-parse", "--verify", f"{safe_ref}^{{commit}}"),
        check=False,
        safe_dirs=(repo_path,),
    )
    if code != 0:
        raise NotFoundError("git_ref_not_found", f"Git ref {ref!r} not found.")
    return _validate_sha(out.strip())


async def read_file_at_ref(
    repo_path: pathlib.Path, rel_path: str, *, ref: str = "refs/heads/main"
) -> str:
    """Read UTF-8 file text at `ref:rel_path` without checking out a working tree."""
    safe_ref = _validate_ref(ref)
    code, out, _ = await run_git(
        (*_repo_flag(repo_path), "show", f"{safe_ref}:{rel_path}"),
        check=False,
        safe_dirs=(repo_path,),
    )
    if code != 0:
        raise NotFoundError("workspace_file_not_found", f"File {rel_path!r} not found at {ref!r}.")
    return out


async def get_safe_origin_url(repo_path: pathlib.Path) -> str | None:
    """Return `origin` URL if configured, rejecting URLs carrying embedded credentials."""
    rc, raw_url, _ = await run_git(
        (*_repo_flag(repo_path), "remote", "get-url", "origin"), check=False, safe_dirs=(repo_path,)
    )
    url = raw_url.strip() if rc == 0 else ""
    if not url:
        return None
    has_creds = (
        (
            (p := urllib.parse.urlsplit(url)).username is not None
            or p.password is not None
            or "@" in p.netloc
            or bool(p.query)
            or bool(p.fragment)
        )
        if "://" in url
        else ("@" in url.split("/", 1)[0] and ":" in url.split("@", 1)[0])
        or "?" in url
        or "#" in url
    )
    if has_creds:
        raise ForbiddenError(
            "credential_bearing_git_origin", "Git origin URL must not embed credentials/userinfo."
        )
    return url


async def clone_work_repo(
    repo_path: pathlib.Path,
    dest_dir: pathlib.Path,
    *,
    default_branch: str = "main",
    author_name: str = "Sourdough Agent",
    author_email: str = "agent@sourdough.local",
) -> str:
    """Create a standalone work-scoped Git clone preserving a credential-free `origin`."""
    branch = _validate_ref(default_branch)
    head_sha = await resolve_ref_sha(repo_path, f"refs/heads/{branch}")
    origin_url = await get_safe_origin_url(repo_path)
    rmtree_nofollow_force(dest_dir)
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    await run_git(
        ("clone", "--no-hardlinks", "--branch", branch, str(repo_path), str(dest_dir)),
        safe_dirs=(repo_path, dest_dir),
    )
    if origin_url is not None:
        await run_git(("remote", "set-url", "origin", origin_url), cwd=dest_dir)
    await run_git(("config", "user.name", author_name), cwd=dest_dir)
    await run_git(("config", "user.email", author_email), cwd=dest_dir)
    return head_sha

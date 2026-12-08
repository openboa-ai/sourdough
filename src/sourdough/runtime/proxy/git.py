"""Single-Repo Git Smart HTTP Proxy (/v1/git/repo.git/*) backed by git http-backend."""

from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import Response

from sourdough.foundation.contracts.proxy import PauseGuard, ShiftPrincipal
from sourdough.foundation.errors import PolicyDeniedError, PreconditionFailedError, SourdoughError
from sourdough.runtime.proxy.actions import authenticate_shift, error_response
from sourdough.runtime.proxy.body import MAX_GIT_BODY_BYTES, read_bounded_body
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry

_GIT_SUBPROCESS_TIMEOUT_SECONDS = 60.0


class GitPushTracker:
    """Thread-safe per-shift tracker of branches pushed via Plane 1 Git Smart HTTP proxy."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._branches: dict[str, list[str]] = {}

    def record(self, shift_id: str, branches: Sequence[str]) -> None:
        if not shift_id or not branches:
            return
        with self._lock:
            existing = self._branches.setdefault(shift_id, [])
            for br in branches:
                if br not in existing:
                    existing.append(br)

    def get_shift_branches(self, shift_id: str) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._branches.get(shift_id, ()))

    def clear_shift(self, shift_id: str) -> None:
        with self._lock:
            self._branches.pop(shift_id, None)


def _snapshot_heads(bare_repo_path: pathlib.Path) -> dict[str, str]:
    proc = subprocess.run(
        [
            "git",
            "--git-dir",
            str(bare_repo_path),
            "for-each-ref",
            "--format=%(refname:short) %(objectname)",
            "refs/heads",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=_GIT_SUBPROCESS_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        return {}
    heads: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) == 2:
            heads[parts[0]] = parts[1]
    return heads


def _parse_cgi_response(raw: bytes) -> tuple[int, dict[str, str], bytes]:
    sep = b"\r\n\r\n" if b"\r\n\r\n" in raw else b"\n\n"
    head_bytes, _, body = raw.partition(sep)
    status = 200
    headers: dict[str, str] = {}
    for line in head_bytes.decode("latin-1").splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key_clean = key.strip()
        val_clean = val.strip()
        if key_clean.lower() == "status":
            code_str = val_clean.split(" ", 1)[0]
            if code_str.isdigit():
                status = int(code_str)
        else:
            headers[key_clean] = val_clean
    return status, headers, body


@dataclass(frozen=True, slots=True)
class _GitCgiCall:
    bare_repo_path: pathlib.Path
    method: str
    path_info: str
    query_string: str
    content_type: str
    body: bytes
    principal: ShiftPrincipal
    default_branch: str


def _resolve_verified_hooks_dir(bare_repo_path: pathlib.Path) -> pathlib.Path | None:
    """Resolve and verify executable pre-receive hook path; fail closed on missing/noexec."""
    override = os.environ.get("SOURDOUGH_HOOKS_PATH", "").strip()
    hooks_dir = pathlib.Path(override) if override else bare_repo_path / "hooks"
    hook = hooks_dir / "pre-receive"
    if not hook.is_file() or not os.access(hook, os.X_OK):
        raise PreconditionFailedError(
            f"Git pre-receive policy hook missing or non-executable at '{hook}'.",
            hint="Refusing push (fail-closed) until pre-receive hook is executable.",
        )
    st_noexec = getattr(os, "ST_NOEXEC", 0)
    if st_noexec and hasattr(os, "statvfs") and (os.statvfs(hook).f_flag & st_noexec):
        raise PreconditionFailedError(
            f"Git pre-receive hook '{hook}' resides on a noexec mount.",
            hint="Use an executable hooks filesystem or configure SOURDOUGH_HOOKS_PATH.",
        )
    return hooks_dir if override else None


def _run_git_http_backend(call: _GitCgiCall) -> tuple[int, dict[str, str], bytes]:
    hooks_override = _resolve_verified_hooks_dir(call.bare_repo_path)
    env = {
        **os.environ,
        "GIT_PROJECT_ROOT": str(call.bare_repo_path.parent),
        "GIT_HTTP_EXPORT_ALL": "1",
        "PATH_INFO": f"/{call.bare_repo_path.name}/{call.path_info.lstrip('/')}",
        "REQUEST_METHOD": call.method,
        "QUERY_STRING": call.query_string,
        "CONTENT_TYPE": call.content_type,
        "CONTENT_LENGTH": str(len(call.body)),
        "REMOTE_USER": call.principal.agent_id,
        "SOURDOUGH_PUSH_AGENT_ID": call.principal.agent_id,
        "SOURDOUGH_PUSH_AGENT_DIR": call.principal.agent_dir or f"agents/{call.principal.agent_id}",
        "SOURDOUGH_PUSH_ACCESS": call.principal.repo_access,
        "SOURDOUGH_PUSH_CONSOLIDATION": "1" if call.principal.is_consolidation else "0",
        "SOURDOUGH_PUSH_SHIFT_ID": call.principal.shift_id,
        "SOURDOUGH_DEFAULT_BRANCH": call.default_branch,
    }
    if hooks_override is not None:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "core.hooksPath"
        env["GIT_CONFIG_VALUE_0"] = str(hooks_override)
    proc = subprocess.run(
        ["git", "http-backend"],
        input=call.body,
        env=env,
        capture_output=True,
        check=False,
        timeout=_GIT_SUBPROCESS_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0 and not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise PreconditionFailedError(f"git http-backend failed: {err}")
    return _parse_cgi_response(proc.stdout)


@dataclass(frozen=True, slots=True)
class GitProxyDeps:
    """Bundled dependencies for handle_git_proxy."""

    bare_repo_path: pathlib.Path
    repo_write_lock: threading.Lock | threading.RLock
    tokens: ShiftTokenRegistry
    pause_guard: PauseGuard | None = None
    default_branch: str = "main"
    push_tracker: GitPushTracker | None = None


async def handle_git_proxy(request: Request, *, deps: GitProxyDeps) -> Response:
    """Serve Git Smart HTTP with ShiftToken auth, concurrent reads, and serialized writes."""
    try:
        principal = authenticate_shift(request, deps.tokens, deps.pause_guard)
        subpath = str(request.path_params.get("path", "")).lstrip("/")
        query = request.url.query
        is_write = subpath.endswith("git-receive-pack") or "service=git-receive-pack" in query
        if is_write and principal.repo_access != "rw":
            raise PolicyDeniedError(
                "Repository mount is read-only for this shift.",
                hint="Read-only shifts cannot push to /v1/git/repo.git.",
            )
        call = _GitCgiCall(
            bare_repo_path=deps.bare_repo_path,
            method=request.method,
            path_info=subpath,
            query_string=query,
            content_type=request.headers.get("content-type", ""),
            body=await read_bounded_body(
                request, max_bytes=MAX_GIT_BODY_BYTES, label="Git HTTP body"
            ),
            principal=principal,
            default_branch=deps.default_branch,
        )

        def _invoke() -> tuple[int, dict[str, str], bytes]:
            if is_write:
                with deps.repo_write_lock:
                    tracker = deps.push_tracker
                    should_track = tracker is not None and subpath.endswith("git-receive-pack")
                    before = _snapshot_heads(deps.bare_repo_path) if should_track else {}
                    result = _run_git_http_backend(call)
                    if should_track and tracker is not None:
                        after = _snapshot_heads(deps.bare_repo_path)
                        pushed = [br for br, sha in after.items() if before.get(br) != sha]
                        tracker.record(principal.shift_id, pushed)
                    return result
            return _run_git_http_backend(call)

        status, headers, payload = await asyncio.to_thread(_invoke)
        return Response(content=payload, status_code=status, headers=headers)
    except SourdoughError as exc:
        return error_response(exc)

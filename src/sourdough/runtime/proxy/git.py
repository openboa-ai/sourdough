"""Single-Repo Git Smart HTTP Proxy (/v1/git/repo.git/*) backed by git http-backend."""

from __future__ import annotations

import asyncio
import hashlib
import os
import pathlib
import re
import subprocess
import threading
import zlib
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import Response

from sourdough.foundation.contracts.proxy import PauseGuard, ShiftPrincipal
from sourdough.foundation.errors import (
    PolicyDeniedError,
    PreconditionFailedError,
    SourdoughError,
    ValidationFailedError,
)
from sourdough.foundation.protected_paths import is_oracle_path
from sourdough.runtime.proxy.actions import authenticate_shift, error_response
from sourdough.runtime.proxy.body import MAX_GIT_BODY_BYTES, read_bounded_body
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry

_GIT_SUBPROCESS_TIMEOUT_SECONDS = 60.0
_WANT_OID_RE = re.compile(rb"want ([0-9a-f]{40})")
_ORACLE_OID_CACHE_MAX = 32
_ORACLE_OID_CACHE: OrderedDict[tuple[str, str], frozenset[str]] = OrderedDict()
_ORACLE_OID_CACHE_LOCK = threading.Lock()
_GIT_READ_SEMAPHORE = threading.BoundedSemaphore(8)


def _decode_git_request_body(raw_body: bytes, content_encoding: str) -> bytes:
    """Decode optional gzip-compressed Git Smart HTTP bodies with strict output cap."""
    if not content_encoding or content_encoding == "identity":
        return raw_body
    if content_encoding != "gzip":
        raise ValidationFailedError(f"Unsupported Git HTTP Content-Encoding '{content_encoding}'.")
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = dec.decompress(raw_body, MAX_GIT_BODY_BYTES + 1)
    except zlib.error as exc:
        raise ValidationFailedError(f"Invalid gzip Git HTTP body: {exc}") from None
    if len(out) > MAX_GIT_BODY_BYTES or dec.unconsumed_tail:
        raise ValidationFailedError(
            f"Decompressed Git HTTP body exceeds limit ({MAX_GIT_BODY_BYTES} bytes)."
        )
    return out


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
    git_protocol: str = ""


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


def _repo_refs_fingerprint(bare_repo_path: pathlib.Path) -> str:
    """Fast O(refs) SHA-256 fingerprint of all refs in bare_repo_path for oracle-OID caching."""
    proc = subprocess.run(
        [
            "git",
            "--git-dir",
            str(bare_repo_path),
            "for-each-ref",
            "--format=%(refname) %(objectname)",
        ],
        capture_output=True,
        check=False,
        timeout=10.0,
    )
    if proc.returncode != 0:
        return ""
    return hashlib.sha256(proc.stdout).hexdigest()


def _scan_oracle_only_object_oids(bare_repo_path: pathlib.Path) -> frozenset[str]:
    ora_proc = subprocess.run(
        [
            "git",
            "--git-dir",
            str(bare_repo_path),
            "rev-list",
            "--objects",
            "--all",
            "--",
            ".sourdough/oracles",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15.0,
    )
    if ora_proc.returncode != 0 or not ora_proc.stdout.strip():
        return frozenset()
    oracle_oids = {
        parts[0]
        for line in ora_proc.stdout.splitlines()
        if len(parts := line.strip().split(" ", 1)) == 2 and is_oracle_path(parts[1])
    }
    if not oracle_oids:
        return frozenset()
    all_proc = subprocess.run(
        ["git", "--git-dir", str(bare_repo_path), "rev-list", "--objects", "--all"],
        capture_output=True,
        text=True,
        check=False,
        timeout=15.0,
    )
    if all_proc.returncode == 0:
        for line in all_proc.stdout.splitlines():
            parts = line.strip().split(" ", 1)
            if len(parts) == 2 and not is_oracle_path(parts[1]):
                oracle_oids.discard(parts[0])
    return frozenset(oracle_oids)


def _oracle_only_object_oids(bare_repo_path: pathlib.Path) -> frozenset[str]:
    """Return cached Git object OIDs reachable exclusively under .sourdough/oracles/**."""
    refs_fp = _repo_refs_fingerprint(bare_repo_path)
    cache_key = (str(bare_repo_path.resolve()), refs_fp)
    if refs_fp:
        with _ORACLE_OID_CACHE_LOCK:
            cached = _ORACLE_OID_CACHE.get(cache_key)
            if cached is not None:
                _ORACLE_OID_CACHE.move_to_end(cache_key)
                return cached
    result = _scan_oracle_only_object_oids(bare_repo_path)
    if refs_fp:
        with _ORACLE_OID_CACHE_LOCK:
            _ORACLE_OID_CACHE[cache_key] = result
            _ORACLE_OID_CACHE.move_to_end(cache_key)
            while len(_ORACLE_OID_CACHE) > _ORACLE_OID_CACHE_MAX:
                _ORACLE_OID_CACHE.popitem(last=False)
    return result


def _wants_commit_or_tag(bare_repo_path: pathlib.Path, wanted_oids: Sequence[str]) -> bool:
    if not wanted_oids:
        return False
    proc = subprocess.run(
        [
            "git",
            "--git-dir",
            str(bare_repo_path),
            "cat-file",
            "--batch-check=%(objecttype)",
        ],
        input=("\n".join(wanted_oids) + "\n").encode("ascii"),
        capture_output=True,
        check=False,
        timeout=15.0,
    )
    if proc.returncode != 0:
        return True
    return any(t in {b"commit", b"tag"} for t in proc.stdout.splitlines())


_SMART_HTTP_SERVICES = frozenset({"git-upload-pack", "git-receive-pack"})


def _assert_smart_http_endpoint(method: str, subpath: str, query: str) -> None:
    """Block dumb-HTTP object/pack/HEAD reads before ever invoking git http-backend."""
    if "\x00" in subpath or "\\" in subpath or ".." in subpath.split("/"):
        raise PolicyDeniedError(
            "Invalid Git HTTP path.",
            hint="Only Git Smart HTTP endpoints are permitted.",
        )
    clean = subpath.strip("/")
    method_u = method.upper()
    if method_u == "GET" and clean == "info/refs":
        services = parse_qs(query).get("service", [])
        if len(services) == 1 and services[0] in _SMART_HTTP_SERVICES:
            return
    if method_u == "POST" and clean in _SMART_HTTP_SERVICES:
        return
    raise PolicyDeniedError(
        f"Dumb-HTTP or unsupported Git endpoint '{method_u} /{clean}' is blocked.",
        hint="Use Git Smart HTTP (info/refs?service=git-upload-pack|git-receive-pack, "
        "git-upload-pack, or git-receive-pack).",
    )


def _enforce_oracle_upload_pack_wall(call: _GitCgiCall) -> None:
    """Block non-Board upload-pack fetches of held-out oracle blobs or unfiltered clones."""
    if not call.path_info.endswith("git-upload-pack"):
        return
    if call.principal.allow_oracle_access:
        return
    raw_body = call.body
    wanted = list(dict.fromkeys(m.decode("ascii") for m in _WANT_OID_RE.findall(raw_body)))
    if not wanted:
        return
    oracle_oids = _oracle_only_object_oids(call.bare_repo_path)
    if not oracle_oids:
        return
    if any(oid in oracle_oids for oid in wanted):
        raise PolicyDeniedError(
            "Held-out oracle objects under '.sourdough/oracles/**' cannot be fetched "
            "by non-Board actors.",
            hint="Oracles execute exclusively inside Plane 1 verification.",
        )
    if b"filter blob:none" not in raw_body and _wants_commit_or_tag(call.bare_repo_path, wanted):
        raise PolicyDeniedError(
            "Repository contains held-out oracles; non-Board fetch requires '--filter=blob:none'.",
            hint="Use Plane 1 synced partial checkout without accessing '.sourdough/oracles/**'.",
        )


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
    if call.git_protocol:
        env["HTTP_GIT_PROTOCOL"] = call.git_protocol
    git_cfg: list[tuple[str, str]] = [("http.getanyfile", "false")]
    if hooks_override is not None:
        git_cfg.append(("core.hooksPath", str(hooks_override)))
    env["GIT_CONFIG_COUNT"] = str(len(git_cfg))
    for idx, (k, v) in enumerate(git_cfg):
        env[f"GIT_CONFIG_KEY_{idx}"] = k
        env[f"GIT_CONFIG_VALUE_{idx}"] = v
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
        _assert_smart_http_endpoint(request.method, subpath, query)
        is_write = subpath.endswith("git-receive-pack") or "service=git-receive-pack" in query
        if is_write and principal.repo_access != "rw":
            raise PolicyDeniedError(
                "Repository mount is read-only for this shift.",
                hint="Read-only shifts cannot push to /v1/git/repo.git.",
            )
        content_encoding = request.headers.get("content-encoding", "").strip().lower()
        raw_body = await read_bounded_body(
            request, max_bytes=MAX_GIT_BODY_BYTES, label="Git HTTP body"
        )
        decoded_body = _decode_git_request_body(raw_body, content_encoding)
        call = _GitCgiCall(
            bare_repo_path=deps.bare_repo_path,
            method=request.method,
            path_info=subpath,
            query_string=query,
            content_type=request.headers.get("content-type", ""),
            body=decoded_body,
            principal=principal,
            default_branch=deps.default_branch,
            git_protocol=request.headers.get("git-protocol", "").strip(),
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
            with _GIT_READ_SEMAPHORE:
                _enforce_oracle_upload_pack_wall(call)
                return _run_git_http_backend(call)

        status, headers, payload = await asyncio.to_thread(_invoke)
        return Response(content=payload, status_code=status, headers=headers)
    except SourdoughError as exc:
        return error_response(exc)

"""Hardened air-gapped OCI `SandboxProvider` adapter (`--network=none`, zero secrets, CBSE)."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError

from sourdough.adapters.sandbox_fs import (
    _assert_path_confined_no_symlinks,
    _drain_process_bounded,
    capture_workspace_diff_from_dir,
    compute_profile_billing_factor,
    export_files_from_sandbox_roots,
    sync_workspace_tree_files,
)
from sourdough.foundation.errors import (
    ConflictError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ids import generate_uuidv7_str
from sourdough.foundation.ports import (
    BlobMount,
    ExecResult,
    ExportedFile,
    SandboxHandle,
    SandboxSpec,
    WorkspaceDiff,
)
from sourdough.foundation.types import CancellationToken, validate_sandbox_image_ref

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

_DEFAULT_MAX_DISK_SCAN_ENTRIES: Final[int] = 50_000


@dataclass(slots=True)
class _OciSandboxRecord:
    handle: SandboxHandle
    root_dir: pathlib.Path
    workspace_dir: pathlib.Path
    blobs_dir: pathlib.Path
    tmp_dir: pathlib.Path
    created_monotonic: float = field(default_factory=time.monotonic)
    active_container_names: set[str] = field(default_factory=set)
    synced_modes: dict[str, int] = field(default_factory=dict)


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONTAINER_SAFE_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


def _make_container_name(sandbox_id: str) -> str:
    safe_sbx = _CONTAINER_SAFE_RE.sub("", sandbox_id)[-16:] or "sbx"
    suffix = generate_uuidv7_str().replace("-", "")
    return f"sd-{safe_sbx}-{suffix}"


_META_FILENAME: Final[str] = ".sourdough-sandbox-meta.json"


class _PersistedSandboxMeta(BaseModel):
    """Durable on-disk ownership & container metadata for crash-safe restart recovery."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sandbox_id: str
    company_id: str
    session_id: str
    created_at_epoch: float
    containers: tuple[str, ...] = ()


def _write_atomic_text(target: pathlib.Path, content: str) -> None:
    tmp_path = target.parent / f"{target.name}.{generate_uuidv7_str()}.tmp"
    try:
        tmp_path.write_text(content, encoding="utf-8")
        tmp_path.replace(target)
    except OSError:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _write_sandbox_meta(root: pathlib.Path, meta: _PersistedSandboxMeta) -> None:
    _write_atomic_text(root / _META_FILENAME, meta.model_dump_json())


def _read_sandbox_meta(root: pathlib.Path) -> _PersistedSandboxMeta | None:
    meta_path = root / _META_FILENAME
    if not meta_path.is_file():
        return None
    try:
        return _PersistedSandboxMeta.model_validate_json(meta_path.read_text(encoding="utf-8"))
    except OSError, PydanticValidationError:
        return None


_FALLBACK_CONTAINER_UID: Final[int] = 65534
_FALLBACK_CONTAINER_GID: Final[int] = 65534
_DEFAULT_FALLBACK_CONTAINER_USER: Final[str] = (
    f"{_FALLBACK_CONTAINER_UID}:{_FALLBACK_CONTAINER_GID}"
)


def _resolve_container_user() -> str:
    """Return non-root `uid:gid` matching host ownership, falling back to `65534:65534`."""
    uid, gid = os.geteuid(), os.getegid()
    return f"{uid}:{gid}" if uid > 0 else _DEFAULT_FALLBACK_CONTAINER_USER


def _build_oci_run_command(
    *,
    runtime_bin: str,
    oci_runtime_flag: str | None,
    container_name: str,
    rec: _OciSandboxRecord,
    handle: SandboxHandle,
    argv: Sequence[str],
    cwd: str,
    env_non_secret: Mapping[str, str] | None,
    require_digest_pinned_image: bool,
    container_user: str | None = None,
) -> list[str]:
    try:
        image = validate_sandbox_image_ref(
            handle.spec.image,
            require_digest=require_digest_pinned_image,
        )
    except ValueError as exc:
        raise ValidationError("invalid_sandbox_image", str(exc)) from exc
    if not cwd.startswith("/") or any(ch in cwd for ch in ("\x00", "\r", "\n")):
        raise ValidationError("invalid_sandbox_cwd", f"Invalid sandbox cwd: {cwd!r}")
    if ".." in pathlib.PurePosixPath(cwd).parts:
        raise ValidationError("invalid_sandbox_cwd", f"Traversal not allowed in cwd: {cwd!r}")

    effective_user = container_user if container_user is not None else _resolve_container_user()
    cmd = [
        runtime_bin,
        "run",
        "--rm",
        f"--name={container_name}",
        "--log-driver=none",
        *([f"--runtime={oci_runtime_flag}"] if oci_runtime_flag is not None else []),
        f"--user={effective_user}",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        f"--cpus={handle.spec.max_vcpu}",
        f"--memory={handle.spec.max_memory_bytes}",
        f"--pids-limit={handle.spec.max_pids}",
        "--ulimit",
        f"fsize={handle.spec.max_disk_bytes}:{handle.spec.max_disk_bytes}",
        f"--workdir={cwd}",
        "-v",
        f"{rec.workspace_dir}:/workspace:rw",
        "-v",
        f"{rec.blobs_dir}:/blobs:ro",
        "-v",
        f"{rec.tmp_dir}:/tmp:rw",
    ]
    if not argv or not argv[0] or any("\x00" in arg for arg in argv):
        raise ValidationError("invalid_sandbox_argv", "Sandbox command argv must be non-empty.")
    for k, v in (env_non_secret or {}).items():
        if _ENV_KEY_RE.fullmatch(k) is None or "\x00" in v:
            raise ValidationError("invalid_sandbox_env", f"Invalid sandbox env var: {k!r}")
        cmd.extend(["-e", f"{k}={v}"])
    cmd.append(f"--entrypoint={argv[0]}")
    cmd.extend(["--", image, *argv[1:]])
    return cmd


class DiskQuotaEnforcer(Protocol):
    """Host filesystem disk-quota enforcer covering a sandbox's writable mounts."""

    def verify_available(self, work_root: pathlib.Path) -> tuple[bool, str]:
        """Return `(True, 'ok')` iff hard per-directory disk quotas are active on `work_root`."""

    def apply_quota(self, sandbox_root: pathlib.Path, max_disk_bytes: int) -> None:
        """Apply a hard kernel disk limit over `sandbox_root` (`/workspace` + `/tmp`)."""


_SANDBOX_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_XFS_UNSAFE_PATH_CHARS = frozenset({" ", "\t", "\n", "\r", "'", '"', ";", "\x00"})


def _chmod_tree_owner_writable(root: pathlib.Path) -> None:
    stack = [root]
    while stack:
        cur = stack.pop()
        if cur.is_symlink():
            continue
        with contextlib.suppress(OSError):
            cur.chmod(0o700)
        try:
            scandir_ctx = os.scandir(cur)
        except OSError:
            continue
        with scandir_ctx as entries:
            for entry in entries:
                with contextlib.suppress(OSError):
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(pathlib.Path(entry.path))
                    elif not entry.is_symlink():
                        pathlib.Path(entry.path).chmod(0o600)


def _rmtree_force_writable(root: pathlib.Path) -> None:
    """Recursively remove `root`, restoring owner RWX on unwritable non-symlink directories."""
    if not root.is_symlink() and root.exists():
        _chmod_tree_owner_writable(root)
        with contextlib.suppress(OSError):
            shutil.rmtree(root)


def _grant_fallback_access(path: pathlib.Path, *, owned_mode: int, fallback_mode: int) -> None:
    if path.is_symlink():
        return
    try:
        os.chown(path, _FALLBACK_CONTAINER_UID, _FALLBACK_CONTAINER_GID, follow_symlinks=False)
        path.chmod(owned_mode)
    except OSError:
        path.chmod(fallback_mode)


def _make_workspace_tree_sandbox_writable(
    workspace_dir: pathlib.Path,
    files: Mapping[str, bytes],
    synced_modes: Mapping[str, int],
) -> None:
    """Grant fallback sandbox UID ownership (or writable fallback mode) over `/workspace`."""
    _grant_fallback_access(workspace_dir, owned_mode=0o700, fallback_mode=0o777)
    seen_dirs: set[pathlib.Path] = {workspace_dir}
    for rel in files:
        cur = workspace_dir
        for parent_part in rel.split("/")[:-1]:
            cur = cur / parent_part
            if cur in seen_dirs or cur.is_symlink() or not cur.is_dir():
                continue
            _grant_fallback_access(cur, owned_mode=0o700, fallback_mode=0o777)
            seen_dirs.add(cur)
        target = workspace_dir / rel
        if not target.is_symlink() and target.is_file():
            is_exec = bool(synced_modes.get(rel, 0o644) & 0o111)
            _grant_fallback_access(
                target,
                owned_mode=0o755 if is_exec else 0o644,
                fallback_mode=0o777 if is_exec else 0o666,
            )


def _remove_sandbox_dir(root: pathlib.Path) -> None:
    if root.is_symlink():
        root.unlink(missing_ok=True)
        return
    _rmtree_force_writable(root)


def _validate_sandbox_id(sandbox_id: str, work_root: pathlib.Path) -> pathlib.Path:
    if not _SANDBOX_ID_RE.fullmatch(sandbox_id) or ".." in sandbox_id:
        raise ValidationError("invalid_sandbox_id", f"Invalid sandbox_id: {sandbox_id!r}")
    if (work_root / sandbox_id).resolve().parent != work_root.resolve():
        raise ValidationError(
            "invalid_sandbox_id", f"Sandbox path escapes work_root: {sandbox_id!r}"
        )
    return work_root / sandbox_id


def _unescape_proc_mount_path(raw: str) -> str:
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _find_xfs_project_quota_mount(work_root: pathlib.Path) -> str | None:
    mounts_file = pathlib.Path("/proc/mounts")
    if not mounts_file.is_file():
        return None
    resolved = str(work_root.resolve())
    best_mp, best_fs, best_opts = "", "", set[str]()
    try:
        text = mounts_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        mp = _unescape_proc_mount_path(parts[1])
        if (resolved == mp or resolved.startswith(mp.rstrip("/") + "/")) and len(mp) > len(best_mp):
            best_mp, best_fs, best_opts = mp, parts[2], set(parts[3].split(","))
    return best_mp if best_fs == "xfs" and bool(best_opts & {"prjquota", "pquota"}) else None


_XFS_PROJ_ID_BASE: Final[int] = 10_000
_XFS_PROJ_ID_SPAN: Final[int] = 1_000_000
_XFS_REGISTRY_FILENAME: Final[str] = ".sourdough-xfs-projects.json"
_XFS_REGISTRY_LOCK: Final[str] = ".sourdough-xfs-projects.lock"


def _query_xfs_used_project_ids(mp: str) -> set[int]:
    """Query active numeric XFS project IDs on mount `mp` via `xfs_quota report`."""
    res = subprocess.run(
        ["xfs_quota", "-x", "-c", "report -p -n -N", mp],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if res.returncode != 0:
        raise ServiceUnavailableError(
            "sandbox_disk_quota_report_failed",
            f"Failed to query active XFS project IDs on {mp}: {res.stderr.strip()[:200]}",
        )
    return {
        int(tok)
        for line in res.stdout.splitlines()
        if (parts := line.split()) and (tok := parts[0].lstrip("#")).isdigit()
    }


def _load_xfs_registry(registry_path: pathlib.Path) -> dict[str, int]:
    if not registry_path.is_file():
        return {}
    try:
        raw = json.loads(registry_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        k: v
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, int) and pathlib.Path(k).exists()
    }


def _select_collision_free_xfs_proj_id(root_str: str, used_ids: set[int]) -> int:
    start = (
        int.from_bytes(hashlib.sha256(root_str.encode("utf-8")).digest()[:4], "big")
        % _XFS_PROJ_ID_SPAN
    )
    for offset in range(_XFS_PROJ_ID_SPAN):
        candidate = _XFS_PROJ_ID_BASE + ((start + offset) % _XFS_PROJ_ID_SPAN)
        if candidate not in used_ids:
            return candidate
    raise ServiceUnavailableError("sandbox_disk_quota_exhausted", "No free XFS project IDs remain.")


class XfsProjectQuotaEnforcer:
    """Kernel-enforced XFS project quota covering both `/workspace` and `/tmp` bind mounts."""

    def verify_available(self, work_root: pathlib.Path) -> tuple[bool, str]:
        """Verify `xfs_quota` CLI and XFS `prjquota`/`pquota` mount option on `work_root`."""
        if shutil.which("xfs_quota") is None:
            return False, "sandbox_disk_quota_unavailable:xfs_quota_missing"
        if _find_xfs_project_quota_mount(work_root) is None:
            return False, "sandbox_disk_quota_unavailable:xfs_pquota_not_mounted"
        return True, "ok"

    def apply_quota(self, sandbox_root: pathlib.Path, max_disk_bytes: int) -> None:
        """Assign collision-free project ID and hard byte ceiling (`bhard`) to `sandbox_root`."""
        resolved = sandbox_root.resolve()
        root_str = str(resolved)
        if any(ch in root_str for ch in _XFS_UNSAFE_PATH_CHARS):
            raise ValidationError(
                "invalid_sandbox_root",
                "Sandbox root path contains unsafe whitespace or quoting characters for xfs_quota.",
            )
        mp = _find_xfs_project_quota_mount(sandbox_root)
        if mp is None:
            raise ServiceUnavailableError(
                "sandbox_disk_quota_unavailable",
                "Work root is not backed by an XFS prjquota/pquota mount.",
            )
        reg_path = resolved.parent / _XFS_REGISTRY_FILENAME
        with (resolved.parent / _XFS_REGISTRY_LOCK).open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            registry = _load_xfs_registry(reg_path)
            proj_id = registry.get(root_str)
            if proj_id is None:
                used_ids = _query_xfs_used_project_ids(mp) | set(registry.values())
                proj_id = _select_collision_free_xfs_proj_id(root_str, used_ids)
            cmd = [
                "xfs_quota",
                "-x",
                "-c",
                f"project -s -p {root_str} {proj_id}",
                "-c",
                f"limit -p bhard={max(1024, max_disk_bytes)} {proj_id}",
                mp,
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15.0, check=False)
            if res.returncode != 0:
                raise ServiceUnavailableError(
                    "sandbox_disk_quota_apply_failed",
                    f"Failed to apply hard disk quota on sandbox root: {res.stderr.strip()[:200]}",
                )
            registry[root_str] = proj_id
            _write_atomic_text(reg_path, json.dumps(registry, sort_keys=True))


def _step_scandir_entry(
    entry: os.DirEntry[str],
    stack: list[pathlib.Path],
    seen_inodes: set[tuple[int, int]],
) -> int:
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return 0
    if stat.S_ISDIR(st.st_mode):
        stack.append(pathlib.Path(entry.path))
        return 0
    if stat.S_ISREG(st.st_mode):
        inode_key = (st.st_dev, st.st_ino)
        if inode_key not in seen_inodes:
            seen_inodes.add(inode_key)
            return st.st_size
    return 0


def _scan_sandbox_disk_usage(
    dirs: Sequence[pathlib.Path],
    max_disk_bytes: int,
    *,
    max_entries: int = _DEFAULT_MAX_DISK_SCAN_ENTRIES,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[int, int, bool]:
    """Scan writable sandbox roots incrementally via `os.scandir`, aborting on byte/entry cap."""
    total_bytes = 0
    entry_count = 0
    seen_inodes: set[tuple[int, int]] = set()
    stack: list[pathlib.Path] = [d for d in reversed(dirs) if d.exists() and not d.is_symlink()]
    is_cancelled = cancel_check or (lambda: False)
    while stack and not is_cancelled():
        try:
            scandir_ctx = os.scandir(stack.pop())
        except OSError:
            continue
        with scandir_ctx as entries:
            for entry in entries:
                if is_cancelled():
                    return total_bytes, entry_count, False
                entry_count += 1
                if entry_count > max_entries:
                    return total_bytes, entry_count, True
                total_bytes += _step_scandir_entry(entry, stack, seen_inodes)
                if total_bytes > max_disk_bytes:
                    return total_bytes, entry_count, True
    return total_bytes, entry_count, False


async def _watch_sandbox_disk_ceiling(
    *,
    dirs: Sequence[pathlib.Path],
    max_disk_bytes: int,
    token: CancellationToken,
    poll_interval_seconds: float = 0.2,
    max_entries: int = _DEFAULT_MAX_DISK_SCAN_ENTRIES,
) -> None:
    """Secondary active watchdog aborting execution off-loop if writable dirs exceed cap."""
    while not token.is_cancelled:
        _used, _entries, exceeded = await asyncio.to_thread(
            _scan_sandbox_disk_usage,
            dirs,
            max_disk_bytes,
            max_entries=max_entries,
            cancel_check=lambda: token.is_cancelled,
        )
        if exceeded:
            token.cancel("sandbox_disk_quota_exceeded")
            return
        try:
            await asyncio.wait_for(token.wait(), timeout=poll_interval_seconds)
        except TimeoutError:
            continue
        else:
            return


async def _forward_cancel_token(source: CancellationToken, target: CancellationToken) -> None:
    reason = await source.wait()
    target.cancel(reason)


def _is_container_absent_stderr(rc: int | None, stderr_lower: str) -> bool:
    if rc in (None, 0, 127):
        return False
    return any(
        m in stderr_lower
        for m in ("no such container", "no such object", "no container with name or id")
    ) or ("container" in stderr_lower and "not found" in stderr_lower)


class LocalOciSandboxProvider:
    """Hardened local OCI (`docker`/`podman`) or gVisor (`runsc`) `SandboxProvider`."""

    def __init__(
        self,
        *,
        work_root: pathlib.Path,
        runtime_bin: str = "docker",
        isolation_mode: Literal["local_oci", "gvisor"] = "local_oci",
        oci_runtime_flag: str | None = None,
        require_hard_disk_quota: bool | None = None,
        disk_quota_enforcer: DiskQuotaEnforcer | None = None,
        require_digest_pinned_image: bool = False,
    ) -> None:
        """Initialize OCI sandbox driver rooted at `work_root`."""
        self._work_root = work_root
        self._runtime_bin = runtime_bin
        self._isolation_mode: Literal["local_oci", "gvisor"] = isolation_mode
        default_rt = "runsc" if isolation_mode == "gvisor" else None
        self._oci_runtime_flag: str | None = (
            oci_runtime_flag if oci_runtime_flag is not None else default_rt
        )
        self._require_hard_disk_quota = (
            require_hard_disk_quota
            if require_hard_disk_quota is not None
            else isolation_mode == "gvisor"
        )
        self._require_digest_pinned_image = require_digest_pinned_image
        self._disk_quota_enforcer: DiskQuotaEnforcer = (
            disk_quota_enforcer or XfsProjectQuotaEnforcer()
        )
        self._sandboxes: dict[str, _OciSandboxRecord] = {}

    @property
    def isolation_mode(self) -> Literal["local_oci", "gvisor"]:
        """Return active container isolation mode (`local_oci` or `gvisor`)."""
        return self._isolation_mode

    @property
    def oci_runtime_flag(self) -> str | None:
        """Return OCI `--runtime=<flag>` passed to container invocations (`runsc` for gVisor)."""
        return self._oci_runtime_flag

    def verify_backend_ready(self) -> tuple[bool, str]:
        """Fail-closed check verifying container CLI, gVisor runtime, and host disk quotas."""
        if shutil.which(self._runtime_bin) is None:
            return False, f"runtime_binary_missing:{self._runtime_bin}"
        if self._isolation_mode == "gvisor":
            rt_flag = self._oci_runtime_flag or "runsc"
            if shutil.which(rt_flag) is None:
                return False, f"gvisor_runtime_missing:{rt_flag}"
        if self._require_hard_disk_quota:
            self._work_root.mkdir(parents=True, exist_ok=True)
            q_ok, q_detail = self._disk_quota_enforcer.verify_available(self._work_root)
            if not q_ok:
                return False, q_detail
        return True, "ok"

    def profile_billing_factor(self, spec: SandboxSpec) -> Decimal:
        """Return deterministic `>= 1` billing multiplier matching settlement."""
        return compute_profile_billing_factor(spec)

    async def create(
        self,
        sandbox_id: str,
        company_id: str,
        session_id: str,
        spec: SandboxSpec,
    ) -> SandboxHandle:
        """Provision air-gapped OCI workspace dirs with enforced per-sandbox disk quota."""
        try:
            validate_sandbox_image_ref(
                spec.image,
                require_digest=self._require_digest_pinned_image,
            )
        except ValueError as exc:
            raise ValidationError("invalid_sandbox_image", str(exc)) from exc
        ready, detail = self.verify_backend_ready()
        if not ready:
            raise ServiceUnavailableError(
                "sandbox_runtime_unavailable",
                f"Configured sandbox backend ({self._isolation_mode}) is unavailable: {detail}.",
                remediation="Install/start the configured runtime, runsc, and XFS project quotas.",
            )
        root = _validate_sandbox_id(sandbox_id, self._work_root)
        if sandbox_id in self._sandboxes or root.exists() or root.is_symlink():
            await self.destroy(sandbox_id)
            if root.exists() or root.is_symlink():
                raise ConflictError(
                    "sandbox_already_exists",
                    f"Existing sandbox '{sandbox_id}' could not be cleaned up before re-creation.",
                )
        ws = root / "workspace"
        blobs = root / "blobs"
        tmp = root / "tmp"
        root_owned_host = os.geteuid() == 0
        try:
            root.mkdir(parents=True, exist_ok=False)
            root.chmod(0o700)
            for d in (ws, blobs, tmp):
                d.mkdir(parents=False, exist_ok=False)
            if root_owned_host:
                _grant_fallback_access(ws, owned_mode=0o700, fallback_mode=0o777)
                _grant_fallback_access(tmp, owned_mode=0o700, fallback_mode=0o777)
                blobs.chmod(0o755)
            else:
                for d in (ws, blobs, tmp):
                    d.chmod(0o700)
            if self._require_hard_disk_quota:
                await asyncio.to_thread(
                    self._disk_quota_enforcer.apply_quota, root, spec.max_disk_bytes
                )
            _write_sandbox_meta(
                root,
                _PersistedSandboxMeta(
                    sandbox_id=sandbox_id,
                    company_id=company_id,
                    session_id=session_id,
                    created_at_epoch=time.time(),
                    containers=(),
                ),
            )
        except Exception:
            _rmtree_force_writable(root)
            raise
        handle = SandboxHandle(
            sandbox_id=sandbox_id,
            company_id=company_id,
            session_id=session_id,
            spec=spec,
        )
        rec = _OciSandboxRecord(handle, root, ws, blobs, tmp)
        self._sandboxes[sandbox_id] = rec
        return handle

    async def sync_in(
        self,
        handle: SandboxHandle,
        files: Mapping[str, bytes],
        deleted_paths: Sequence[str],
        *,
        target_head_sha: str,
        readonly_blobs: Sequence[BlobMount] = (),
        file_modes: Mapping[str, int] | None = None,
    ) -> None:
        """Sync `.git`-free regular files (preserving executable bits) and `/blobs/<id>` mounts."""
        _ = target_head_sha
        rec = self._sandboxes[handle.sandbox_id]
        sync_workspace_tree_files(
            rec.workspace_dir,
            rec.synced_modes,
            files=files,
            deleted_paths=deleted_paths,
            file_modes=file_modes,
        )
        if os.geteuid() == 0:
            _make_workspace_tree_sandbox_writable(rec.workspace_dir, files, rec.synced_modes)
        for mount in readonly_blobs:
            bpath = _assert_path_confined_no_symlinks(rec.blobs_dir, mount.blob_id)
            if bpath.exists():
                bpath.chmod(0o644)
            bpath.write_bytes(mount.data)
            bpath.chmod(0o444)

    async def _run_cleanup_cmd(self, subcmd: Sequence[str]) -> tuple[int | None, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *subcmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _out, err = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(OSError, TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                return None, "timeout"
            return proc.returncode, err.decode("utf-8", errors="replace").lower()
        except OSError as exc:
            return None, str(exc).lower()

    async def _terminate_container(self, container_name: str) -> bool:
        """Kill, force-remove, and verify container absence; return False if unconfirmed."""
        await self._run_cleanup_cmd([self._runtime_bin, "kill", container_name])
        rm_rc, rm_err = await self._run_cleanup_cmd([self._runtime_bin, "rm", "-f", container_name])
        if rm_rc == 0 or _is_container_absent_stderr(rm_rc, rm_err):
            return True
        insp_rc, insp_err = await self._run_cleanup_cmd(
            [self._runtime_bin, "inspect", container_name]
        )
        return _is_container_absent_stderr(insp_rc, insp_err)

    def _sync_persisted_containers(self, rec: _OciSandboxRecord, *, required: bool = False) -> None:
        meta = _read_sandbox_meta(rec.root_dir)
        created_epoch = meta.created_at_epoch if meta is not None else time.time()
        payload = _PersistedSandboxMeta(
            sandbox_id=rec.handle.sandbox_id,
            company_id=rec.handle.company_id,
            session_id=rec.handle.session_id,
            created_at_epoch=created_epoch,
            containers=tuple(sorted(rec.active_container_names)),
        )
        try:
            _write_sandbox_meta(rec.root_dir, payload)
        except OSError as exc:
            if required:
                raise ServiceUnavailableError(
                    "sandbox_metadata_persist_failed",
                    f"Failed to persist container metadata for '{rec.handle.sandbox_id}': {exc}",
                ) from exc

    async def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        cwd: str = "/workspace",
        env_non_secret: Mapping[str, str] | None = None,
        timeout_seconds: int = 120,
        max_output_bytes: int = 1024 * 1024,
        cancel_token: CancellationToken | None = None,
    ) -> ExecResult:
        """Execute `argv` inside hardened air-gapped `--network=none` OCI container."""
        rec = self._sandboxes[handle.sandbox_id]
        container_name = _make_container_name(handle.sandbox_id)
        cmd = _build_oci_run_command(
            runtime_bin=self._runtime_bin,
            oci_runtime_flag=self._oci_runtime_flag,
            container_name=container_name,
            rec=rec,
            handle=handle,
            argv=argv,
            cwd=cwd,
            env_non_secret=env_non_secret,
            require_digest_pinned_image=self._require_digest_pinned_image,
        )

        if cancel_token is not None and cancel_token.is_cancelled:
            return ExecResult(
                exit_code=-1,
                stdout="",
                stderr="",
                timed_out=False,
                cancelled=True,
                billed_compute_seconds=Decimal("0.000"),
            )
        rec.active_container_names.add(container_name)
        try:
            self._sync_persisted_containers(rec, required=True)
        except ServiceUnavailableError:
            rec.active_container_names.discard(container_name)
            raise
        completed_normally = False
        exec_token = CancellationToken()
        proc: asyncio.subprocess.Process | None = None
        bridge_task: asyncio.Task[None] | None = None
        quota_task: asyncio.Task[None] | None = None
        exec_started = time.monotonic()
        raw_elapsed = 0.01
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            exec_started = time.monotonic()
            bridge_task = (
                asyncio.create_task(_forward_cancel_token(cancel_token, exec_token))
                if cancel_token is not None
                else None
            )
            quota_task = asyncio.create_task(
                _watch_sandbox_disk_ceiling(
                    dirs=(rec.workspace_dir, rec.tmp_dir),
                    max_disk_bytes=handle.spec.max_disk_bytes,
                    token=exec_token,
                )
            )
            out_b, err_b, timed_out, cancelled = await _drain_process_bounded(
                proc,
                timeout_seconds=timeout_seconds,
                max_output_bytes=max_output_bytes,
                cancel_token=exec_token,
            )
            raw_elapsed = min(float(timeout_seconds), max(0.01, time.monotonic() - exec_started))
            completed_normally = (
                not timed_out
                and not cancelled
                and proc.returncode is not None
                and proc.returncode >= 0
            )
        finally:
            if not exec_token.is_cancelled:
                exec_token.cancel("exec_finished")
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(
                    TimeoutError, asyncio.CancelledError, OSError, ProcessLookupError
                ):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
            for bg in (quota_task, bridge_task):
                if bg is not None:
                    bg.cancel()
                    with contextlib.suppress(asyncio.CancelledError, OSError, RuntimeError):
                        await bg
            confirmed_gone = True
            if proc is not None and not completed_normally:
                confirmed_gone = await self._terminate_container(container_name)
            if confirmed_gone:
                rec.active_container_names.discard(container_name)
            self._sync_persisted_containers(rec)
        elapsed = min(Decimal(timeout_seconds), Decimal(f"{raw_elapsed:.6f}"))
        billed = (elapsed * self.profile_billing_factor(handle.spec)).quantize(Decimal("0.001"))
        stderr_text = err_b.decode("utf-8", errors="replace")
        if exec_token.reason == "sandbox_disk_quota_exceeded":
            stderr_text = f"{stderr_text}\nsandbox_disk_quota_exceeded".strip()
        exit_code = -1 if proc is None or proc.returncode is None else int(proc.returncode)
        return ExecResult(
            exit_code=exit_code,
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=stderr_text,
            timed_out=timed_out,
            cancelled=cancelled,
            billed_compute_seconds=billed,
        )

    async def capture_diff(
        self,
        handle: SandboxHandle,
        baseline_files: Mapping[str, str],
        *,
        baseline_modes: Mapping[str, int] | None = None,
        ignore_patterns: Sequence[str] = (),
        max_file_bytes: int = 16 * 1024 * 1024,
        max_commit_diff_bytes: int = 32 * 1024 * 1024,
        max_diff_entries: int = 2048,
        max_scan_entries: int = 10_000,
    ) -> WorkspaceDiff:
        """Capture CBSE-hardened diff from `/workspace`."""
        rec = self._sandboxes[handle.sandbox_id]
        eff_modes = baseline_modes if baseline_modes is not None else rec.synced_modes
        return capture_workspace_diff_from_dir(
            rec.workspace_dir,
            baseline_files,
            baseline_modes=eff_modes,
            ignore_patterns=ignore_patterns,
            max_file_bytes=max_file_bytes,
            max_commit_diff_bytes=max_commit_diff_bytes,
            max_diff_entries=max_diff_entries,
            max_scan_entries=max_scan_entries,
        )

    async def export_blobs(
        self,
        handle: SandboxHandle,
        paths: Sequence[str],
        *,
        max_blob_bytes: int = 128 * 1024 * 1024,
    ) -> tuple[ExportedFile, ...]:
        """Stream declared regular-file outputs from `/workspace` or `/tmp`."""
        rec = self._sandboxes[handle.sandbox_id]
        return export_files_from_sandbox_roots(
            workspace_dir=rec.workspace_dir,
            tmp_dir=rec.tmp_dir,
            paths=paths,
            max_blob_bytes=max_blob_bytes,
        )

    def _persist_unresolved_containers(
        self,
        *,
        root: pathlib.Path,
        rec: _OciSandboxRecord | None,
        meta: _PersistedSandboxMeta | None,
        unresolved: Sequence[str],
    ) -> None:
        if rec is not None:
            self._sync_persisted_containers(rec)
        elif meta is not None and root.exists():
            with contextlib.suppress(OSError):
                _write_sandbox_meta(
                    root,
                    _PersistedSandboxMeta(
                        sandbox_id=meta.sandbox_id,
                        company_id=meta.company_id,
                        session_id=meta.session_id,
                        created_at_epoch=meta.created_at_epoch,
                        containers=tuple(unresolved),
                    ),
                )

    def _collect_orphan_candidates(self) -> dict[str, tuple[str | None, float]]:
        now_mono, now_wall = time.monotonic(), time.time()
        candidates: dict[str, tuple[str | None, float]] = {
            sid: (rec.handle.company_id, now_mono - rec.created_monotonic)
            for sid, rec in list(self._sandboxes.items())
        }
        if not self._work_root.is_dir():
            return candidates
        for entry in sorted(self._work_root.iterdir(), key=lambda p: p.name):
            if (
                entry.is_symlink()
                or not entry.is_dir()
                or entry.name in candidates
                or not _SANDBOX_ID_RE.fullmatch(entry.name)
            ):
                continue
            meta = _read_sandbox_meta(entry)
            if meta is not None:
                candidates[entry.name] = (
                    meta.company_id,
                    max(0.0, now_wall - meta.created_at_epoch),
                )
            else:
                with contextlib.suppress(OSError):
                    candidates[entry.name] = (None, max(0.0, now_wall - entry.stat().st_mtime))
        return candidates

    async def destroy(self, sandbox_id: str) -> None:
        """Confirm termination of daemon containers (incl. persisted post-restart) & delete dir."""
        root = _validate_sandbox_id(sandbox_id, self._work_root)
        rec = self._sandboxes.get(sandbox_id)
        meta = _read_sandbox_meta(root)
        containers: set[str] = set()
        if rec is not None:
            containers.update(rec.active_container_names)
        if meta is not None:
            containers.update(meta.containers)

        unresolved: list[str] = []
        for cname in sorted(containers):
            if await self._terminate_container(cname):
                if rec is not None:
                    rec.active_container_names.discard(cname)
            else:
                unresolved.append(cname)

        if unresolved:
            self._persist_unresolved_containers(
                root=root, rec=rec, meta=meta, unresolved=unresolved
            )
            raise ServiceUnavailableError(
                "sandbox_teardown_unconfirmed",
                f"Failed to confirm removal of container(s) {unresolved} for '{sandbox_id}'.",
            )

        self._sandboxes.pop(sandbox_id, None)
        _remove_sandbox_dir(root)

    async def reap_orphans(
        self,
        *,
        batch_limit: int = 100,
        min_age_seconds: int = 60,
        is_active_fn: Callable[[str], bool],
        company_id: str | None = None,
    ) -> int:
        """Reap orphaned in-memory AND persisted on-disk sandboxes across provider restarts."""
        reaped = 0
        for sbx_id, (owner_cid, age_s) in self._collect_orphan_candidates().items():
            if reaped >= batch_limit:
                break
            if (company_id is not None and owner_cid != company_id) or age_s < min_age_seconds:
                continue
            if not is_active_fn(sbx_id):
                try:
                    await self.destroy(sbx_id)
                except ServiceUnavailableError:
                    continue
                reaped += 1
        return reaped

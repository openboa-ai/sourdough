"""Standard `git` CLI workspace manager with zero-trust host-staged mirroring and CAS merges."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import uuid
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ConflictError, InvariantError, NotFoundError, ValidationError
from sourdough.domain.policy import normalize_repo_path, parse_checks_config

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from sourdough.domain.types import TaskMode

_GIT_TIMEOUT_SECONDS: Final[int] = 60
_MAX_STAGE_FILES: Final[int] = 5_000
_MAX_STAGE_DIRS: Final[int] = 1_000
_MAX_STAGE_DEPTH: Final[int] = 64
_MAX_STAGE_FILE_BYTES: Final[int] = 10 * 1024 * 1024
_MAX_STAGE_TOTAL_BYTES: Final[int] = 50 * 1024 * 1024
_REF_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_HFS_IGNORABLE_RE: Final[re.Pattern[str]] = re.compile(
    r"[\u200c-\u200f\u202a-\u202e\u206a-\u206f\ufeff]"
)
_GIT_ENV_BASE: Final[Mapping[str, str]] = MappingProxyType(
    {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_AUTHOR_NAME": "Sourdough",
        "GIT_AUTHOR_EMAIL": "sourdough@local",
        "GIT_COMMITTER_NAME": "Sourdough",
        "GIT_COMMITTER_EMAIL": "sourdough@local",
    }
)


@dataclass(frozen=True, slots=True)
class StagedSnapshot:
    """Immutable host-verified commit snapshot pushed to `refs/tasks/<task_id>`."""

    commit_sha: str
    changed_paths: tuple[str, ...]
    has_changes: bool


def _git_env() -> dict[str, str]:
    env = dict(_GIT_ENV_BASE)
    env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    return env


def _run_git_bytes(
    args: Sequence[str],
    *,
    cwd: pathlib.Path,
    timeout_seconds: int = _GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=_git_env(),
            capture_output=True,
            text=False,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise InvariantError("git_timeout", f"git {' '.join(args[:2])} timed out.") from exc


def _run_git(
    args: Sequence[str],
    *,
    cwd: pathlib.Path,
    timeout_seconds: int = _GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    proc = _run_git_bytes(args, cwd=cwd, timeout_seconds=timeout_seconds)
    return subprocess.CompletedProcess(
        proc.args,
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def _run_git_ok(args: Sequence[str], *, cwd: pathlib.Path) -> str:
    proc = _run_git(args, cwd=cwd)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:400]
        raise InvariantError("git_failed", f"git {' '.join(args[:2])} failed: {detail}")
    return proc.stdout.strip()


def _validate_sha(value: str, label: str) -> str:
    clean = value.strip().lower()
    if len(clean) != 40 or any(ch not in "0123456789abcdef" for ch in clean):
        raise ValidationError("invalid_git_sha", f"Invalid {label}: {value!r}")
    return clean


def _validate_ref_token(value: str, label: str) -> str:
    if (
        not value
        or _REF_TOKEN_RE.fullmatch(value) is None
        or ".." in value
        or value.endswith((".", ".lock"))
    ):
        raise ValidationError("invalid_git_ref", f"Invalid {label}: {value!r}")
    return value


def _validate_commit_message(message: str, label: str = "message") -> str:
    if "\x00" in message or not message.strip():
        raise ValidationError("invalid_commit_message", f"Invalid {label}.")
    return message.strip()


def _sanitize_summary(summary: str) -> str:
    lines: list[str] = []
    for raw in summary.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cleaned = "".join(ch for ch in raw if ch >= " " or ch == "\t").strip()
        low = cleaned.lower()
        if low.startswith("sourdough-") and ":" in low:
            continue
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines) or "Merge task"


def _normalize_dotgit_name(name: str) -> str:
    stripped = _HFS_IGNORABLE_RE.sub("", name).rstrip(" .")
    return stripped.lower()


def _is_forbidden_git_segment(name: str) -> bool:
    return _normalize_dotgit_name(name) in {".git", ".gitmodules"}


def _assert_safe_repo_path(raw_path: str) -> str:
    norm = normalize_repo_path(raw_path)
    if any(_is_forbidden_git_segment(part) for part in norm.split("/")):
        raise ValidationError("unsafe_clone_entry", f"Forbidden git metadata path: {norm}")
    return norm


def _clear_staging_worktree(staging_dir: pathlib.Path) -> None:
    """Clear all non-`.git` top-level entries in `staging_dir` before streaming files in."""
    for entry in list(staging_dir.iterdir()):
        if entry.name == ".git":
            continue
        if entry.is_symlink() or not entry.is_dir():
            entry.unlink()
        else:
            shutil.rmtree(entry)


def _stream_regular_file_nofollow(
    parent_fd: int,
    name: str,
    rel_path: str,
    dest_path: pathlib.Path,
    *,
    root_dev: int,
    counters: list[int],
) -> None:
    """Copy one verified regular file in 64 KiB chunks directly into `dest_path` (O(1) RAM)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        raise ValidationError("unsafe_clone_entry", f"Unsafe file entry: {rel_path}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_dev != root_dev:
            raise ValidationError("unsafe_clone_entry", f"Non-regular/hardlinked file: {rel_path}")
        if st.st_size > _MAX_STAGE_FILE_BYTES:
            raise ValidationError("stage_file_too_large", f"File exceeds byte cap: {rel_path}")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        mode = 0o755 if (st.st_mode & 0o111) else 0o644
        out_fd = os.open(str(dest_path), wflags, mode)
        try:
            file_total = 0
            while chunk := os.read(fd, 65536):
                file_total += len(chunk)
                if file_total > _MAX_STAGE_FILE_BYTES:
                    raise ValidationError("stage_file_too_large", f"File grew past cap: {rel_path}")
                counters[0] += len(chunk)
                if counters[0] > _MAX_STAGE_TOTAL_BYTES:
                    raise ValidationError("stage_byte_limit", "Submission exceeds max total size.")
                view = memoryview(chunk)
                while view:
                    written = os.write(out_fd, view)
                    if written <= 0:
                        raise OSError("Short write (0 bytes) while staging worker file.")
                    view = view[written:]
            os.fchmod(out_fd, mode)
        finally:
            os.close(out_fd)
    except OSError as exc:
        raise ValidationError("unsafe_clone_entry", f"Failed reading entry: {rel_path}") from exc
    finally:
        os.close(fd)


def _walk_worker_subdir(
    dir_fd: int,
    name: str,
    rel: str,
    *,
    staging_dir: pathlib.Path,
    root_dev: int,
    depth: int,
    seen: set[str],
    counters: list[int],
) -> None:
    counters[1] += 1
    if counters[1] > _MAX_STAGE_DIRS:
        raise ValidationError("stage_dir_limit", "Submission exceeds max directory count.")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        child_fd = os.open(name, dir_flags, dir_fd=dir_fd)
    except OSError as exc:
        raise ValidationError("unsafe_clone_entry", f"Unsafe directory: {rel}") from exc
    try:
        if os.fstat(child_fd).st_dev != root_dev:
            raise ValidationError("unsafe_clone_entry", f"Mount crossing rejected: {rel}")
        _walk_worker_dir(
            child_fd,
            rel,
            staging_dir=staging_dir,
            root_dev=root_dev,
            depth=depth + 1,
            seen=seen,
            counters=counters,
        )
    finally:
        os.close(child_fd)


def _collect_worker_file(
    dir_fd: int,
    name: str,
    rel: str,
    *,
    staging_dir: pathlib.Path,
    root_dev: int,
    seen: set[str],
    counters: list[int],
) -> None:
    if len(seen) >= _MAX_STAGE_FILES:
        raise ValidationError("stage_file_limit", "Submission exceeds maximum file count.")
    norm = _assert_safe_repo_path(rel)
    if norm != rel or norm in seen:
        raise ValidationError(
            "unsafe_clone_entry", f"Noncanonical or colliding filename rejected: {rel!r}"
        )
    seen.add(norm)
    _stream_regular_file_nofollow(
        dir_fd, name, rel, staging_dir / norm, root_dev=root_dev, counters=counters
    )


def _validate_entry_name(name: str, prefix: str) -> str:
    if "\\" in name or name != name.strip() or "\x00" in name:
        raise ValidationError("unsafe_clone_entry", f"Noncanonical filename rejected: {name!r}")
    rel = f"{prefix}/{name}" if prefix else name
    if _is_forbidden_git_segment(name):
        raise ValidationError("unsafe_clone_entry", f"Forbidden git metadata path: {rel}")
    return rel


def _walk_worker_dir(
    dir_fd: int,
    prefix: str,
    *,
    staging_dir: pathlib.Path,
    root_dev: int,
    depth: int,
    seen: set[str],
    counters: list[int],
) -> None:
    """Recursively validate and stream regular files (`counters=[total_bytes, dir_count]`)."""
    if depth > _MAX_STAGE_DEPTH:
        raise ValidationError("stage_depth_limit", "Submission exceeds maximum directory depth.")
    for name in sorted(os.listdir(dir_fd)):
        if not prefix and name == ".git":
            continue
        rel = _validate_entry_name(name, prefix)
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except OSError as exc:
            raise ValidationError("unsafe_clone_entry", f"Unreadable entry: {rel}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValidationError("symlink_rejected", f"Symlink rejected in submission: {rel}")
        if stat.S_ISDIR(st.st_mode):
            if st.st_dev != root_dev:
                raise ValidationError("unsafe_clone_entry", f"Mount crossing rejected: {rel}")
            _walk_worker_subdir(
                dir_fd,
                name,
                rel,
                staging_dir=staging_dir,
                root_dev=root_dev,
                depth=depth,
                seen=seen,
                counters=counters,
            )
            continue
        if not stat.S_ISREG(st.st_mode):
            raise ValidationError("unsafe_clone_entry", f"Special file rejected: {rel}")
        _collect_worker_file(
            dir_fd,
            name,
            rel,
            staging_dir=staging_dir,
            root_dev=root_dev,
            seen=seen,
            counters=counters,
        )


class GitWorkspace:
    """Host-owned bare Git workspace with zero-trust standalone clone staging and CAS merges."""

    def __init__(self, company_dir: pathlib.Path) -> None:
        """Bind workspace paths under `<company_dir>`."""
        self._company_dir = company_dir.resolve()
        self._bare_dir = self._company_dir / "workspace.git"
        self._staging_root = self._company_dir / "staging"
        self._clones_root = self._company_dir / "clones"

    @property
    def bare_dir(self) -> pathlib.Path:
        """Return canonical bare repository path (`workspace.git`)."""
        return self._bare_dir

    @property
    def clones_root(self) -> pathlib.Path:
        """Return untrusted per-session clones directory."""
        return self._clones_root

    @property
    def staging_root(self) -> pathlib.Path:
        """Return host-only ephemeral staging/merge/check directory."""
        return self._staging_root

    def _new_staging_dir(self, prefix: str) -> pathlib.Path:
        self._staging_root.mkdir(parents=True, exist_ok=True)
        target = self._staging_root / f"{prefix}-{uuid.uuid4().hex[:12]}"
        target.mkdir(mode=0o700, parents=True, exist_ok=False)
        target.chmod(0o700)
        return target

    def _clone_bare_at(self, dest: pathlib.Path, sha: str) -> None:
        _run_git_ok(["clone", "--quiet", str(self._bare_dir), str(dest)], cwd=self._staging_root)
        _run_git_ok(["checkout", "--quiet", "--detach", sha], cwd=dest)

    def _materialize_isolated_commit(self, dest: pathlib.Path, target_sha: str) -> None:
        """Fetch strictly reachable objects for `target_sha` with zero hardlinks or `origin`."""
        dest.mkdir(parents=True, exist_ok=True)
        _run_git_ok(["init", "--quiet", "--initial-branch=work"], cwd=dest)
        _run_git_ok(
            [
                "fetch",
                "--quiet",
                "--no-tags",
                "--upload-pack=git -c uploadpack.allowAnySHA1InWant=true upload-pack",
                str(self._bare_dir),
                target_sha,
            ],
            cwd=dest,
        )
        _run_git_ok(["checkout", "--quiet", "-B", "work", "FETCH_HEAD"], cwd=dest)
        shutil.rmtree(dest / ".git" / "hooks", ignore_errors=True)

    def init_workspace(self, *, charter_md: str, checks_json: str | None = None) -> str:
        """Atomically initialize bare `workspace.git` with initial `COMPANY.md` commit on `main`."""
        if self._bare_dir.exists():
            if (
                _run_git(
                    ["rev-parse", "--verify", "refs/heads/main"], cwd=self._bare_dir
                ).returncode
                == 0
            ):
                raise ConflictError("workspace_exists", "workspace.git is already initialized.")
            obj_dir = self._bare_dir / "objects"
            has_objects = obj_dir.is_dir() and any(
                p.is_file() for p in obj_dir.rglob("*") if p.name not in {".gitkeep"}
            )
            if has_objects:
                raise InvariantError(
                    "corrupt_workspace",
                    "workspace.git contains git objects without refs/heads/main; refusing wipe.",
                )
            shutil.rmtree(self._bare_dir, ignore_errors=True)
        tmp_bare = self._company_dir / f".workspace.git.init.{uuid.uuid4().hex[:12]}"
        staging = self._new_staging_dir("init")
        try:
            tmp_bare.mkdir(parents=True, exist_ok=True)
            _run_git_ok(
                ["init", "--bare", "--initial-branch=main", str(tmp_bare)], cwd=self._company_dir
            )
            _run_git_ok(["init", "--initial-branch=main"], cwd=staging)
            (staging / "COMPANY.md").write_text(charter_md, encoding="utf-8")
            if checks_json is not None:
                (staging / ".sourdough").mkdir(parents=True, exist_ok=True)
                (staging / ".sourdough" / "checks.json").write_text(checks_json, encoding="utf-8")
            _run_git_ok(["add", "-A"], cwd=staging)
            _run_git_ok(
                ["commit", "--quiet", "-m", "chore: initialize company charter"], cwd=staging
            )
            _run_git_ok(["remote", "add", "origin", str(tmp_bare)], cwd=staging)
            _run_git_ok(["push", "--quiet", "origin", "HEAD:refs/heads/main"], cwd=staging)
            tmp_bare.rename(self._bare_dir)
            return self.main_sha()
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            if tmp_bare.exists():
                shutil.rmtree(tmp_bare, ignore_errors=True)

    def main_sha(self) -> str:
        """Return exact 40-char commit SHA of `refs/heads/main`."""
        return _validate_sha(
            _run_git_ok(["rev-parse", "refs/heads/main"], cwd=self._bare_dir), "main_sha"
        )

    def read_blob_at_ref(self, ref: str, rel_path: str) -> bytes:
        """Read raw binary blob bytes at `ref:rel_path` (blocks option injection & directories)."""
        if (
            not ref
            or ref.startswith("-")
            or any(tok in ref for tok in (":", "..", "@{", "\x00"))
            or any(ch.isspace() for ch in ref)
        ):
            raise ValidationError("invalid_git_ref", f"Invalid ref: {ref!r}")
        norm = _assert_safe_repo_path(rel_path)
        rev = _run_git(
            ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], cwd=self._bare_dir
        )
        if rev.returncode != 0:
            raise NotFoundError("ref_not_found", f"Commit ref not found: {ref!r}")
        commit_sha = _validate_sha(rev.stdout, "commit_sha")
        proc = _run_git_bytes(["cat-file", "blob", f"{commit_sha}:{norm}"], cwd=self._bare_dir)
        if proc.returncode != 0:
            raise NotFoundError("file_not_found", f"Blob {norm!r} not found at {ref!r}.")
        return proc.stdout

    def read_file_at_ref(self, ref: str, rel_path: str) -> str:
        """Read UTF-8 blob contents at `ref:rel_path` (raises ValidationError on binary data)."""
        raw = self.read_blob_at_ref(ref, rel_path)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError(
                "non_utf8_blob", f"File {rel_path!r} is not valid UTF-8."
            ) from exc

    def list_changed_paths(self, base_sha: str, head_sha: str) -> tuple[str, ...]:
        """Return sorted changed paths on `head_sha` vs merge-base with `base_sha` (no renames)."""
        b_sha, h_sha = _validate_sha(base_sha, "base_sha"), _validate_sha(head_sha, "head_sha")
        proc = _run_git(
            [
                "diff",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--name-only",
                "-z",
                f"{b_sha}...{h_sha}",
            ],
            cwd=self._bare_dir,
        )
        if proc.returncode != 0:
            raise InvariantError("git_failed", f"git diff failed: {proc.stderr.strip()[:300]}")
        if not proc.stdout:
            return ()
        return tuple(sorted({normalize_repo_path(p) for p in proc.stdout.split("\x00") if p}))

    def _publish_staged_main_cas(self, staging: pathlib.Path, old_main: str, *, label: str) -> str:
        """Fetch `HEAD` from `staging` into `workspace.git` and atomically CAS `refs/heads/main`."""
        new_sha = _validate_sha(_run_git_ok(["rev-parse", "HEAD"], cwd=staging), label)
        _run_git_ok(["fetch", "--quiet", str(staging), new_sha], cwd=self._bare_dir)
        upd = _run_git(["update-ref", "refs/heads/main", new_sha, old_main], cwd=self._bare_dir)
        if upd.returncode != 0:
            raise ConflictError("main_moved", "refs/heads/main advanced concurrently.")
        return new_sha

    def _find_commit_by_trailer(
        self, trailer_key: str, expected_value: str, *, merges_only: bool, label: str
    ) -> str | None:
        args = ["log", "refs/heads/main", "--first-parent"]
        if merges_only:
            args.append("--merges")
        args.append(f"--format=%H%x00%(trailers:key={trailer_key},valueonly,separator=%x1f)%x00")
        proc = _run_git(args, cwd=self._bare_dir)
        if proc.returncode != 0:
            raise InvariantError("git_failed", f"git log failed: {proc.stderr.strip()[:300]}")
        parts = proc.stdout.split("\x00")
        for idx in range(0, len(parts) - 1, 2):
            sha_raw = parts[idx].strip()
            vals = [v.strip() for v in parts[idx + 1].split("\x1f") if v.strip()]
            if sha_raw and expected_value in vals:
                return _validate_sha(sha_raw, label)
        return None

    def write_protected_file(
        self,
        *,
        rel_path: str,
        content: str,
        message: str,
        expected_main_sha: str | None = None,
    ) -> str:
        """Commit a founder-authorized file edit onto `main` via atomic CAS `update-ref`."""
        norm = _assert_safe_repo_path(rel_path)
        clean_msg = _validate_commit_message(message)
        old_main = self.main_sha()
        if (
            expected_main_sha is not None
            and _validate_sha(expected_main_sha, "expected_main_sha") != old_main
        ):
            raise ConflictError("main_moved", "refs/heads/main moved since read.")
        staging = self._new_staging_dir("founder")
        try:
            self._clone_bare_at(staging, old_main)
            dest = staging / norm
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            _run_git_ok(["add", "--", norm], cwd=staging)
            if not _run_git_ok(["status", "--porcelain"], cwd=staging):
                return old_main
            _run_git_ok(["commit", "--quiet", "-m", clean_msg], cwd=staging)
            return self._publish_staged_main_cas(staging, old_main, label="new_sha")
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def prepare_worker_clone(
        self, session_id: str, *, mode: TaskMode, ref_sha: str | None = None
    ) -> pathlib.Path:
        """Materialize an isolated worker clone containing only reachable objects of `ref_sha`."""
        if mode not in {"standard", "review", "blind_research"}:
            raise ValidationError("invalid_task_mode", f"Unsupported clone mode: {mode!r}")
        safe_sid = _validate_ref_token(session_id, "session_id")
        self._clones_root.mkdir(parents=True, exist_ok=True)
        clone_dir = self._clones_root / safe_sid
        if clone_dir.exists():
            shutil.rmtree(clone_dir)
        if mode == "blind_research":
            clone_dir.mkdir(parents=True, exist_ok=False)
            return clone_dir
        target_sha = _validate_sha(ref_sha or self.main_sha(), "ref_sha")
        self._materialize_isolated_commit(clone_dir, target_sha)
        return clone_dir

    def stage_worker_snapshot(
        self,
        clone_dir: pathlib.Path,
        *,
        task_id: str,
        base_sha: str,
        message: str,
    ) -> StagedSnapshot:
        """Zero-trust stream `clone_dir` (excluding `.git/`) into host staging and push task ref."""
        safe_tid = _validate_ref_token(task_id, "task_id")
        b_sha = _validate_sha(base_sha, "base_sha")
        clean_msg = _validate_commit_message(message)
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        staging = self._new_staging_dir("stage")
        try:
            try:
                root_fd = os.open(str(clone_dir), dir_flags)
            except OSError as exc:
                raise ValidationError(
                    "unsafe_clone_entry", "Invalid worker clone directory."
                ) from exc
            try:
                self._clone_bare_at(staging, b_sha)
                _clear_staging_worktree(staging)
                root_dev = os.fstat(root_fd).st_dev
                _walk_worker_dir(
                    root_fd,
                    "",
                    staging_dir=staging,
                    root_dev=root_dev,
                    depth=0,
                    seen=set(),
                    counters=[0, 0],
                )
            finally:
                os.close(root_fd)
            _run_git_ok(["add", "-A", "--", "."], cwd=staging)
            if not _run_git_ok(["status", "--porcelain"], cwd=staging):
                changed_vs_main = self.list_changed_paths(self.main_sha(), b_sha)
                return StagedSnapshot(
                    commit_sha=b_sha, changed_paths=changed_vs_main, has_changes=False
                )
            _run_git_ok(["commit", "--quiet", "-m", clean_msg], cwd=staging)
            checked_sha = _validate_sha(
                _run_git_ok(["rev-parse", "HEAD"], cwd=staging), "checked_sha"
            )
            for line in _run_git_ok(["ls-tree", "-r", checked_sha], cwd=staging).splitlines():
                if line.split(" ", 1)[0] in {"120000", "160000"}:
                    raise ValidationError("unsafe_tree_mode", "Forbidden symlink/gitlink mode.")
            _run_git_ok(
                ["push", "--quiet", "--force", "origin", f"{checked_sha}:refs/tasks/{safe_tid}"],
                cwd=staging,
            )
            changed_vs_main = self.list_changed_paths(self.main_sha(), checked_sha)
            return StagedSnapshot(
                commit_sha=checked_sha, changed_paths=changed_vs_main, has_changes=True
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _merge_check_into(self, check_dir: pathlib.Path, c_sha: str, m_sha: str) -> None:
        self._materialize_isolated_commit(check_dir, m_sha)
        _run_git_ok(
            [
                "fetch",
                "--quiet",
                "--no-tags",
                "--upload-pack=git -c uploadpack.allowAnySHA1InWant=true upload-pack",
                str(self._bare_dir),
                c_sha,
            ],
            cwd=check_dir,
        )
        proc = _run_git(["merge", "--no-commit", "--no-ff", "FETCH_HEAD"], cwd=check_dir)
        if proc.returncode != 0:
            raise ConflictError("merge_conflict", f"Merge conflict checking {c_sha} on {m_sha}.")
        # Pin `.sourdough/**` strictly to trusted `main` so candidates cannot poison check scripts.
        sourdough_dir = check_dir / ".sourdough"
        if sourdough_dir.exists() or sourdough_dir.is_symlink():
            if sourdough_dir.is_dir() and not sourdough_dir.is_symlink():
                shutil.rmtree(sourdough_dir)
            else:
                sourdough_dir.unlink()
        has_pinned = _run_git(["ls-tree", m_sha, ".sourdough"], cwd=check_dir)
        if has_pinned.returncode == 0 and has_pinned.stdout.strip():
            _run_git_ok(["checkout", m_sha, "--", ".sourdough"], cwd=check_dir)
        shutil.rmtree(check_dir / ".git" / "hooks", ignore_errors=True)

    def prepare_check_worktree(self, *, checked_sha: str, main_sha: str) -> pathlib.Path:
        """Create an isolated check worktree (no hardlinks, no `origin`) for air-gapped checks."""
        c_sha = _validate_sha(checked_sha, "checked_sha")
        m_sha = _validate_sha(main_sha, "main_sha")
        check_dir = self._new_staging_dir("check")
        try:
            self._merge_check_into(check_dir, c_sha, m_sha)
        except BaseException:
            shutil.rmtree(check_dir, ignore_errors=True)
            raise
        return check_dir

    def _format_merge_trailers(
        self,
        *,
        merge_id: str,
        task_id: str,
        agent_id: str | None,
        session_id: str | None,
        reviewed_by: Sequence[str],
    ) -> list[str]:
        trailers = [
            f"Sourdough-Merge-Id: {_validate_ref_token(merge_id, 'merge_id')}",
            f"Sourdough-Task-Id: {_validate_ref_token(task_id, 'task_id')}",
        ]
        if agent_id is not None:
            trailers.append(f"Sourdough-Agent-Id: {_validate_ref_token(agent_id, 'agent_id')}")
        if session_id is not None:
            trailers.append(
                f"Sourdough-Session-Id: {_validate_ref_token(session_id, 'session_id')}"
            )
        for entry in sorted(set(reviewed_by)):
            parts = entry.split(":")
            if len(parts) != 2:
                raise ValidationError(
                    "invalid_trailer",
                    f"reviewed_by entry must be '<agent_id>:<finding_id>': {entry!r}",
                )
            rev_aid = _validate_ref_token(parts[0], "reviewer_agent_id")
            rev_fid = _validate_ref_token(parts[1], "reviewer_finding_id")
            trailers.append(f"Sourdough-Reviewed-By: {rev_aid}:{rev_fid}")
        return trailers

    def merge_into_main(
        self,
        *,
        checked_sha: str,
        expected_main_sha: str,
        merge_id: str,
        task_id: str,
        summary: str,
        agent_id: str | None = None,
        session_id: str | None = None,
        reviewed_by: Sequence[str] = (),
    ) -> str:
        """Merge `checked_sha` onto `expected_main_sha` via `--no-ff` + atomic CAS `update-ref`."""
        c_sha = _validate_sha(checked_sha, "checked_sha")
        old_main = _validate_sha(expected_main_sha, "expected_main_sha")
        trailers = self._format_merge_trailers(
            merge_id=merge_id,
            task_id=task_id,
            agent_id=agent_id,
            session_id=session_id,
            reviewed_by=reviewed_by,
        )
        if c_sha == old_main:
            raise ValidationError("empty_submission", "Cannot merge an unchanged commit onto main.")
        staging = self._new_staging_dir("merge")
        try:
            self._clone_bare_at(staging, old_main)
            msg = f"{_sanitize_summary(summary)}\n\n" + "\n".join(trailers)
            proc = _run_git(["merge", "--no-ff", "-m", msg, c_sha], cwd=staging)
            if proc.returncode != 0:
                raise ConflictError("merge_conflict", f"Merge conflict landing {c_sha}.")
            new_sha = _validate_sha(_run_git_ok(["rev-parse", "HEAD"], cwd=staging), "merge_sha")
            if new_sha == old_main:
                raise ValidationError("empty_submission", "Submitted commit is already on main.")
            checks_file = staging / ".sourdough" / "checks.json"
            if checks_file.is_symlink():
                raise ValidationError("invalid_checks_config", "checks.json cannot be symlink.")
            if checks_file.exists():
                try:
                    parse_checks_config(checks_file.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, ValidationError) as exc:
                    raise ValidationError("invalid_checks_config", str(exc)) from exc
            return self._publish_staged_main_cas(staging, old_main, label="merge_sha")
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def find_merge_commit_by_id(self, merge_id: str) -> str | None:
        """Locate a first-parent merge commit on `main` carrying trailer `Sourdough-Merge-Id`."""
        return self._find_commit_by_trailer(
            "Sourdough-Merge-Id",
            _validate_ref_token(merge_id, "merge_id"),
            merges_only=True,
            label="merge_sha",
        )

    def read_merge_provenance_trailers(
        self, commit_sha: str
    ) -> tuple[str | None, str | None, tuple[str, ...]]:
        """Read `Sourdough-Agent-Id`, `Sourdough-Session-Id`, and `Sourdough-Reviewed-By`."""
        sha = _validate_sha(commit_sha, "commit_sha")
        proc = _run_git(["log", "-1", "--format=%B", sha], cwd=self._bare_dir)
        if proc.returncode != 0:
            return None, None, ()
        paragraphs = [p for p in proc.stdout.strip().split("\n\n") if p.strip()]
        if not paragraphs:
            return None, None, ()
        agent_id: str | None = None
        session_id: str | None = None
        reviewed_by: list[str] = []
        for raw_line in paragraphs[-1].splitlines():
            line = raw_line.strip()
            if line.startswith("Sourdough-Agent-Id:"):
                val = line.split(":", 1)[1].strip()
                if val:
                    agent_id = val
            elif line.startswith("Sourdough-Session-Id:"):
                val = line.split(":", 1)[1].strip()
                if val:
                    session_id = val
            elif line.startswith("Sourdough-Reviewed-By:"):
                val = line.split(":", 1)[1].strip()
                if val:
                    reviewed_by.append(val)
        return agent_id, session_id, tuple(sorted(set(reviewed_by)))

    def revert_merge_commit(self, *, merge_sha: str, expected_main_sha: str, reason: str) -> str:
        """Revert a `--no-ff` merge commit (`-m 1 --no-commit`) via host staging and CAS ref."""
        m_sha = _validate_sha(merge_sha, "merge_sha")
        old_main = _validate_sha(expected_main_sha, "expected_main_sha")
        parents_proc = _run_git(["rev-list", "--parents", "-n", "1", m_sha], cwd=self._bare_dir)
        if parents_proc.returncode != 0 or not parents_proc.stdout.strip():
            raise NotFoundError("commit_not_found", f"Merge commit not found: {m_sha}")
        if len(parents_proc.stdout.strip().split()) < 3:
            raise ValidationError("not_a_merge_commit", f"Commit {m_sha} is not a merge commit.")
        anc = _run_git(["merge-base", "--is-ancestor", m_sha, old_main], cwd=self._bare_dir)
        if anc.returncode != 0:
            raise ConflictError("commit_not_on_main", f"Commit {m_sha} is not an ancestor of main.")
        staging = self._new_staging_dir("revert")
        try:
            self._clone_bare_at(staging, old_main)
            proc = _run_git(["revert", "-m", "1", "--no-commit", m_sha], cwd=staging)
            if proc.returncode != 0:
                raise ConflictError("revert_conflict", f"Revert conflict on {m_sha}.")
            if _run_git(["diff", "--cached", "--quiet"], cwd=staging).returncode == 0:
                raise ConflictError("revert_noop", f"Reverting {m_sha} produced no changes.")
            clean_reason = _sanitize_summary(reason) if reason.strip() else "Founder undo"
            msg = (
                f"revert: undo {m_sha[:12]}\n\nReason: {clean_reason}\n\n"
                f"Sourdough-Revert-Of: {m_sha}"
            )
            _run_git_ok(["commit", "--quiet", "-m", msg], cwd=staging)
            return self._publish_staged_main_cas(staging, old_main, label="revert_sha")
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def find_revert_commit_for_merge(self, merge_sha: str) -> str | None:
        """Locate a first-parent revert commit on `main` carrying `Sourdough-Revert-Of`."""
        return self._find_commit_by_trailer(
            "Sourdough-Revert-Of",
            _validate_sha(merge_sha, "merge_sha"),
            merges_only=False,
            label="revert_sha",
        )

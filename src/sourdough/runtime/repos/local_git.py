"""Port 2 default LocalGitRepoStore backed by Plane 1 bare /data/repo.git + pre-receive gate."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Mapping, Sequence

from sourdough.foundation.contracts.repos import (
    PublishRequest,
    PublishResult,
    RepoBranch,
    RepoCommit,
    RepoFileEntry,
    RepoWriteRequest,
    RepoWriteResult,
    UpstreamAuth,
)
from sourdough.foundation.errors import (
    ExternalTransportError,
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.scrubbing import scrub_text
from sourdough.runtime.repos.branches import branch_changed_files_and_sha, list_git_branches
from sourdough.runtime.repos.direct_write import (
    LocalCommitRequest,
    LocalRepoWriteCtx,
    RepoRollbackRequest,
    get_local_blob_sha,
    rollback_local_repo_path,
    write_local_repo_file,
)
from sourdough.runtime.repos.pre_receive import install_pre_receive_hook
from sourdough.runtime.repos.protected_paths import (
    PROTECTED_PATHS_CONFIG_FILE,
    check_local_merge_guards,
)


class LocalGitRepoStore:
    """Zero-friction Plane 1 bare Git repository store (zero host mounts in Plane 2)."""

    backend_name = "local"

    def __init__(self, bare_repo_path: pathlib.Path, *, default_branch: str = "main") -> None:
        self.bare_repo_path = bare_repo_path
        self.default_branch = default_branch
        self.repo_write_lock = threading.RLock()

    def _git(
        self,
        args: Sequence[str],
        *,
        cwd: pathlib.Path | None = None,
        env_extra: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env_extra or {})}
        try:
            return subprocess.run(
                ["git", *args],
                cwd=self.bare_repo_path if cwd is None else cwd,
                env=env,
                capture_output=True,
                check=check,
                timeout=60.0,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"Git operation timed out: {scrub_text(str(exc))[:300]}") from exc
        except subprocess.CalledProcessError as exc:
            raw_err = exc.stderr.decode("utf-8", errors="replace").strip() if exc.stderr else ""
            detail = scrub_text(raw_err or str(exc))[:300]
            raise ExternalTransportError(
                f"Git operation failed (exit {exc.returncode}): {detail}"
            ) from exc

    def _commit_and_push(self, wt: pathlib.Path, spec: LocalCommitRequest) -> str:
        cmd = [
            "-c",
            f"user.name={spec.author_name}",
            "-c",
            f"user.email={spec.author_email}",
            "commit",
        ]
        if spec.allow_empty:
            cmd.append("--allow-empty")
        cmd.extend(["-m", spec.message])
        self._git(cmd, cwd=wt)
        self._git(
            ["push", "origin", spec.branch or self.default_branch],
            cwd=wt,
            env_extra={"SOURDOUGH_BYPASS_HOOK": "1"},
        )
        return self._git(["rev-parse", "HEAD"], cwd=wt).stdout.decode("utf-8").strip()

    def _write_ctx(self) -> LocalRepoWriteCtx:
        return LocalRepoWriteCtx(
            self.bare_repo_path,
            self.repo_write_lock,
            self.default_branch,
            self._git,
            self._commit_and_push,
        )

    def is_available(self) -> tuple[bool, str | None]:
        if shutil.which("git") is None:
            return False, "git binary not found in PATH."
        return True, None

    def resolve_upstream_auth(self) -> UpstreamAuth | None:
        return None

    def ensure_repo(
        self,
        *,
        initial_files: Mapping[str, bytes] | None = None,
        author_name: str = "Sourdough Control Plane",
        author_email: str = "system@sourdough.local",
    ) -> str:
        with self.repo_write_lock:
            if not (self.bare_repo_path / "HEAD").exists():
                self.bare_repo_path.mkdir(parents=True, exist_ok=True, mode=0o700)
                self._git(["init", "--bare", f"--initial-branch={self.default_branch}"])
                self._git(["config", "http.receivepack", "true"])
            self._git(["config", "uploadpack.allowFilter", "true"])
            self._git(["config", "uploadpack.allowAnySHA1InWant", "true"])
            install_pre_receive_hook(self.bare_repo_path)

            head = self._git(["rev-parse", "--verify", self.default_branch], check=False)
            is_empty = head.returncode != 0
            files = dict(
                initial_files or ({"CHARTER.md": b"# Company Charter\n"} if is_empty else {})
            )
            if not is_empty:
                files = {
                    p: b
                    for p, b in files.items()
                    if self._git(
                        ["cat-file", "-e", f"{self.default_branch}:{p.lstrip('/')}"], check=False
                    ).returncode
                    != 0
                }
                if not files:
                    return head.stdout.decode("utf-8").strip()
            with tempfile.TemporaryDirectory() as tmp:
                wt = pathlib.Path(tmp) / "init"
                self._git(["clone", str(self.bare_repo_path), str(wt)], cwd=pathlib.Path(tmp))
                branch_cmd = ["-b", self.default_branch] if is_empty else [self.default_branch]
                self._git(["checkout", *branch_cmd], cwd=wt)
                for rel_path, content in sorted(files.items()):
                    dest = wt / rel_path
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(content)
                self._git(["add", "."], cwd=wt)
                msg = (
                    "chore(repo): initialize company repository"
                    if is_empty
                    else "chore(repo): seed missing files"
                )
                return self._commit_and_push(
                    wt,
                    LocalCommitRequest(
                        author_name=author_name, author_email=author_email, message=msg
                    ),
                )

    def list_files(self, *, ref: str = "main", prefix: str = "") -> Sequence[RepoFileEntry]:
        args = ["ls-tree", "-r", "-l", ref, *([prefix.strip("/")] if prefix else ())]
        res = self._git(args, check=False)
        if res.returncode != 0:
            return ()
        entries: list[RepoFileEntry] = []
        for line in res.stdout.decode("utf-8").splitlines():
            meta, _, path = line.partition("\t")
            parts = meta.split()
            if len(parts) >= 4 and path:
                size = int(parts[3]) if parts[3].isdigit() else 0
                entries.append(RepoFileEntry(path=path, kind="file", size_bytes=size))
        return entries

    def read_file(self, path: str, *, ref: str = "main") -> bytes:
        clean = path.lstrip("/")
        res = self._git(["show", f"{ref}:{clean}"], check=False)
        if res.returncode != 0:
            raise NotFoundError(f"File '{clean}' not found at ref '{ref}'.")
        return res.stdout

    def get_blob_sha(self, path: str, *, ref: str = "main") -> str | None:
        return get_local_blob_sha(path, ref=ref, run_git=self._git)

    def write_file(self, request: RepoWriteRequest) -> RepoWriteResult:
        return write_local_repo_file(self._write_ctx(), request)

    def log(self, *, ref: str = "main", path: str = "", limit: int = 20) -> Sequence[RepoCommit]:
        fmt = "%H%x1f%an%x1f%ae%x1f%at%x1f%s"
        args = ["log", f"-n{max(1, min(limit, 100))}", f"--format={fmt}", ref]
        if path:
            args.extend(["--", path.lstrip("/")])
        res = self._git(args, check=False)
        if res.returncode != 0:
            return ()
        return [
            RepoCommit(p[0], p[1], p[2], int(p[3]) * 1_000_000_000, p[4])
            for line in res.stdout.decode("utf-8").splitlines()
            if len(p := line.split("\x1f")) == 5
        ]

    def diff(self, base_ref: str, head_ref: str, *, path: str = "") -> str:
        args = ["diff", f"{base_ref}..{head_ref}", *(["--", path.lstrip("/")] if path else ())]
        res = self._git(args, check=False)
        if res.returncode != 0:
            raise NotFoundError(f"Could not compute diff for '{base_ref}..{head_ref}'.")
        return res.stdout.decode("utf-8", errors="replace")

    def rollback(
        self,
        *,
        path_prefix: str,
        target_sha: str,
        actor_name: str,
        actor_email: str,
        reason: str = "",
    ) -> str:
        return rollback_local_repo_path(
            self._write_ctx(),
            RepoRollbackRequest(
                path_prefix=path_prefix,
                target_sha=target_sha,
                actor_name=actor_name,
                actor_email=actor_email,
                reason=reason,
            ),
        )

    def _branch_changed_files(self, branch: str) -> tuple[tuple[str, ...], str]:
        return branch_changed_files_and_sha(
            branch, default_branch=self.default_branch, run_git=self._git
        )

    def _check_merge_guards(
        self, request: PublishRequest, changed_files: tuple[str, ...], head_sha: str
    ) -> None:
        prot = self._git(
            ["show", f"{self.default_branch}:{PROTECTED_PATHS_CONFIG_FILE}"], check=False
        )
        check_local_merge_guards(
            request,
            changed_files,
            prot.stdout if prot.returncode == 0 else None,
            actual_head_sha=head_sha,
        )

    def publish_change(self, request: PublishRequest) -> PublishResult:
        if not request.branch.startswith("work/"):
            raise ValidationFailedError(f"Branch '{request.branch}' must start with 'work/<id>/'.")
        if request.dry_run or request.mode == "propose":
            changed_files, head_sha = self._branch_changed_files(request.branch)
            if request.mode == "merge":
                self._check_merge_guards(request, changed_files, head_sha)
            return PublishResult(
                status="dry_run" if request.dry_run else "proposed",
                branch=request.branch,
                base_branch=self.default_branch,
                commit_sha=head_sha,
                changed_files=changed_files,
            )

        with self.repo_write_lock, tempfile.TemporaryDirectory() as tmp:
            changed_files, head_sha = self._branch_changed_files(request.branch)
            self._check_merge_guards(request, changed_files, head_sha)
            wt = pathlib.Path(tmp) / "merge"
            self._git(
                ["clone", "--branch", self.default_branch, str(self.bare_repo_path), str(wt)],
                cwd=pathlib.Path(tmp),
            )
            merge_target = request.expected_head_sha or f"origin/{request.branch}"
            merge_cmd = [
                "-c",
                f"user.name={request.actor_id}",
                "-c",
                "user.email=reviewer@sourdough.local",
                "merge",
                "--no-ff",
                merge_target,
                "-m",
                request.title or f"merge: {request.branch}",
            ]
            if self._git(merge_cmd, cwd=wt, check=False).returncode != 0:
                raise PreconditionFailedError(
                    f"Merge conflict merging '{request.branch}' into '{self.default_branch}'.",
                    hint="Rebase the feature branch onto main before retrying company.publish.",
                )
            self._git(
                ["push", "origin", self.default_branch],
                cwd=wt,
                env_extra={"SOURDOUGH_BYPASS_HOOK": "1"},
            )
            sha = self._git(["rev-parse", "HEAD"], cwd=wt).stdout.decode("utf-8").strip()
            return PublishResult(
                "merged", request.branch, self.default_branch, sha, None, changed_files
            )

    def list_branches(self, *, prefix: str = "") -> Sequence[RepoBranch]:
        return list_git_branches(
            self.bare_repo_path, default_branch=self.default_branch, prefix=prefix
        )

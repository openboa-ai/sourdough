"""Port 2 httpx-backed GitHubRepoStore sharing Plane 1 bare cache, pre-receive gate & secrets."""

from __future__ import annotations

import base64
import os
import pathlib
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import TypedDict, Unpack

import httpx

from sourdough.foundation.config import GitHubRepoConfig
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
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.errors import NotFoundError, PreconditionFailedError
from sourdough.foundation.scrubbing import scrub_text
from sourdough.runtime.repos.local_git import LocalGitRepoStore

_DEFAULT_API_BASE_URL = "https://api.github.com"


class GitHubRepoStoreOptions(TypedDict, total=False):
    """Optional default branch, HTTP client, and API base URL overrides for GitHubRepoStore."""

    default_branch: str
    http_client: httpx.Client | None
    api_base_url: str


class GitHubRepoStore:
    """Remote GitHub RepoStore reusing Plane 1 bare mirror, pre-receive gate & core httpx."""

    backend_name = "github"

    def __init__(
        self,
        *,
        bare_mirror_path: pathlib.Path,
        config: GitHubRepoConfig,
        secret_store: SecretStore,
        **options: Unpack[GitHubRepoStoreOptions],
    ) -> None:
        default_branch = options.get("default_branch", "main")
        http_client = options.get("http_client")
        api_base_url = options.get("api_base_url", _DEFAULT_API_BASE_URL)
        self._mirror = LocalGitRepoStore(bare_mirror_path, default_branch=default_branch)
        self._org = config.org
        self._repo = config.repo
        self._remote_url = config.remote_url or f"https://github.com/{config.org}/{config.repo}.git"
        self._auth_secret_ref = config.auth_secret_ref
        self._secrets = secret_store
        self._default_branch = default_branch
        self._http_client = http_client
        self._api_base_url = api_base_url.rstrip("/")
        self._sync_lock = threading.Lock()

    @property
    def bare_repo_path(self) -> pathlib.Path:
        return self._mirror.bare_repo_path

    @property
    def repo_write_lock(self) -> threading.RLock:
        return self._mirror.repo_write_lock

    def is_available(self) -> tuple[bool, str | None]:
        ok, err = self._mirror.is_available()
        if not ok:
            return ok, err
        if not self._org or not self._repo:
            return False, "repo.github.org and repo.github.repo must be configured."
        if not self._auth_secret_ref or not self._secrets.has_secret(self._auth_secret_ref):
            return False, f"GitHub credential '{self._auth_secret_ref}' is missing in SecretStore."
        return True, None

    def _resolve_token(self) -> str:
        if not self._auth_secret_ref:
            raise PreconditionFailedError(
                "GitHub RepoStore auth_secret_ref is not configured.",
                hint="Configure repo.github.auth_secret_ref in config.json.",
            )
        try:
            token = self._secrets.resolve_secret(self._auth_secret_ref).reveal().strip()
        except NotFoundError as exc:
            raise PreconditionFailedError(
                f"GitHub RepoStore credential '{self._auth_secret_ref}' is missing in SecretStore.",
                hint="Store the GitHub token in SecretStore before writing or merging.",
            ) from exc
        if not token:
            raise PreconditionFailedError(
                f"GitHub RepoStore credential '{self._auth_secret_ref}' is empty."
            )
        return token

    def resolve_upstream_auth(self) -> UpstreamAuth:
        token = self._resolve_token()
        encoded = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        return UpstreamAuth(
            remote_url=self._remote_url,
            headers={"Authorization": f"Basic {encoded}"},
        )

    def _run_git(
        self, args: list[str], *, extra_env: Mapping[str, str] | None = None, timeout: float = 30.0
    ) -> subprocess.CompletedProcess[bytes]:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(extra_env or {})}
        return subprocess.run(
            ["git", *args],
            cwd=self.bare_repo_path,
            env=env,
            capture_output=True,
            check=False,
            timeout=timeout,
        )

    def _rev_parse_branch(self, branch: str) -> str | None:
        if not self.bare_repo_path.is_dir():
            return None
        res = self._run_git(["rev-parse", "--verify", f"refs/heads/{branch}"])
        return res.stdout.decode("utf-8").strip() if res.returncode == 0 else None

    def _restore_mirror_ref(
        self, branch: str, prev_sha: str | None, expected_sha: str | None = None
    ) -> None:
        args = (
            ["update-ref", f"refs/heads/{branch}", prev_sha]
            if prev_sha is not None
            else ["update-ref", "-d", f"refs/heads/{branch}"]
        )
        if expected_sha is not None:
            args.append(expected_sha)
        with self._mirror.repo_write_lock:
            self._run_git(args)

    def _push_branch_upstream(
        self,
        branch: str,
        auth: UpstreamAuth,
        *,
        rollback_sha: str | None = None,
        expected_sha: str | None = None,
        rollback_on_fail: bool = True,
    ) -> None:
        extra_env: dict[str, str] = {}
        if auth.remote_url.startswith(("http://", "https://")) and auth.headers:
            items = list(auth.headers.items())
            extra_env["GIT_CONFIG_COUNT"] = str(len(items))
            for idx, (k, v) in enumerate(items):
                extra_env[f"GIT_CONFIG_KEY_{idx}"] = "http.extraHeader"
                extra_env[f"GIT_CONFIG_VALUE_{idx}"] = f"{k}: {v}"
        detail: str | None = None
        try:
            res = self._run_git(
                ["push", auth.remote_url, f"refs/heads/{branch}:refs/heads/{branch}"],
                extra_env=extra_env,
                timeout=60.0,
            )
            if res.returncode != 0:
                detail = scrub_text(res.stderr.decode("utf-8", errors="replace").strip()[:300])
        except (subprocess.TimeoutExpired, OSError) as exc:
            detail = scrub_text(str(exc)[:300])
        if detail is not None:
            if rollback_on_fail:
                self._restore_mirror_ref(branch, rollback_sha, expected_sha)
            raise PreconditionFailedError(
                f"GitHub RepoStore upstream push failed for branch '{branch}': {detail}",
                hint="Verify upstream connectivity, branch protection, and GitHub token scopes.",
            ) from None

    def _create_pull_request(self, request: PublishRequest, *, token: str) -> str:
        url = f"{self._api_base_url}/repos/{self._org}/{self._repo}/pulls"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        payload = {
            "title": request.title or f"chore: publish {request.branch}",
            "body": request.body,
            "head": request.branch,
            "base": self._default_branch,
        }
        try:
            if self._http_client is not None:
                resp = self._http_client.post(url, headers=headers, json=payload)
            else:
                with httpx.Client(timeout=30.0) as client:
                    resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError, OSError, TimeoutError, RuntimeError) as exc:
            raise PreconditionFailedError(
                f"Failed to create GitHub PR: {scrub_text(str(exc))}"
            ) from None
        pr_url = data.get("html_url") if isinstance(data, dict) else None
        if not isinstance(pr_url, str) or not pr_url:
            raise PreconditionFailedError("GitHub PR API response missing 'html_url'.")
        return pr_url

    def ensure_repo(
        self,
        *,
        initial_files: Mapping[str, bytes] | None = None,
        author_name: str = "Sourdough Control Plane",
        author_email: str = "system@sourdough.local",
    ) -> str:
        return self._mirror.ensure_repo(
            initial_files=initial_files,
            author_name=author_name,
            author_email=author_email,
        )

    def list_files(self, *, ref: str = "main", prefix: str = "") -> Sequence[RepoFileEntry]:
        return self._mirror.list_files(ref=ref, prefix=prefix)

    def read_file(self, path: str, *, ref: str = "main") -> bytes:
        return self._mirror.read_file(path, ref=ref)

    def get_blob_sha(self, path: str, *, ref: str = "main") -> str | None:
        return self._mirror.get_blob_sha(path, ref=ref)

    def _mutate_and_push[T](self, branch: str, fn: Callable[[], T]) -> T:
        auth = self.resolve_upstream_auth()
        with self._sync_lock:
            with self._mirror.repo_write_lock:
                prev_sha = self._rev_parse_branch(branch)
                result = fn()
                new_sha = self._rev_parse_branch(branch)
            if new_sha is not None and new_sha != prev_sha:
                self._push_branch_upstream(
                    branch, auth, rollback_sha=prev_sha, expected_sha=new_sha
                )
            return result

    def write_file(self, request: RepoWriteRequest) -> RepoWriteResult:
        branch = (request.branch or self._default_branch).strip() or self._default_branch
        return self._mutate_and_push(branch, lambda: self._mirror.write_file(request))

    def log(self, *, ref: str = "main", path: str = "", limit: int = 20) -> Sequence[RepoCommit]:
        return self._mirror.log(ref=ref, path=path, limit=limit)

    def diff(self, base_ref: str, head_ref: str, *, path: str = "") -> str:
        return self._mirror.diff(base_ref, head_ref, path=path)

    def rollback(
        self,
        *,
        path_prefix: str,
        target_sha: str,
        actor_name: str,
        actor_email: str,
        reason: str = "",
    ) -> str:
        return self._mutate_and_push(
            self._default_branch,
            lambda: self._mirror.rollback(
                path_prefix=path_prefix,
                target_sha=target_sha,
                actor_name=actor_name,
                actor_email=actor_email,
                reason=reason,
            ),
        )

    def publish_change(self, request: PublishRequest) -> PublishResult:
        if request.mode == "merge":
            if request.dry_run:
                return self._mirror.publish_change(request)
            return self._mutate_and_push(
                self._default_branch, lambda: self._mirror.publish_change(request)
            )
        preview = self._mirror.publish_change(replace(request, mode="propose", dry_run=True))
        if request.dry_run:
            return preview
        token, auth = self._resolve_token(), self.resolve_upstream_auth()
        self._push_branch_upstream(request.branch, auth, rollback_on_fail=False)
        pr_url = self._create_pull_request(request, token=token)
        return PublishResult(
            status="proposed",
            branch=request.branch,
            base_branch=self._default_branch,
            pr_url=pr_url,
            changed_files=preview.changed_files,
        )

    def list_branches(self, *, prefix: str = "") -> Sequence[RepoBranch]:
        return self._mirror.list_branches(prefix=prefix)

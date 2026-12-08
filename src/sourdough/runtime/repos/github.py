"""Port 2 GitHubRepoStore sharing Plane 1 bare cache, native pre-receive gate, and SecretStore."""

from __future__ import annotations

import base64
import importlib
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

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
from sourdough.foundation.errors import DomainRefused, PreconditionFailedError
from sourdough.runtime.repos.local_git import LocalGitRepoStore


class GitHubRepoStore:
    """Remote GitHub RepoStore reusing Plane 1 bare mirror + identical pre-receive gate (ADR-22)."""

    backend_name = "github"

    def __init__(
        self,
        *,
        bare_mirror_path: pathlib.Path,
        config: GitHubRepoConfig,
        secret_store: SecretStore,
        default_branch: str = "main",
        github_client: Any | None = None,
    ) -> None:
        self._mirror = LocalGitRepoStore(bare_mirror_path, default_branch=default_branch)
        self._org = config.org
        self._repo = config.repo
        self._remote_url = config.remote_url or f"https://github.com/{config.org}/{config.repo}.git"
        self._auth_secret_ref = config.auth_secret_ref
        self._secrets = secret_store
        self._default_branch = default_branch
        self._injected_client = github_client

    @property
    def bare_repo_path(self) -> pathlib.Path:
        return self._mirror.bare_repo_path

    @property
    def repo_write_lock(self) -> Any:
        return self._mirror.repo_write_lock

    def _github(self) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        try:
            gh_mod = importlib.import_module("githubkit")
        except ModuleNotFoundError as exc:
            raise DomainRefused(
                "GitHub extra is not installed.",
                hint="Install optional extra: pip install 'sourdough[github]'.",
            ) from exc
        token = self._secrets.resolve_secret(self._auth_secret_ref).reveal()
        return gh_mod.GitHub(token)

    def is_available(self) -> tuple[bool, str | None]:
        ok, err = self._mirror.is_available()
        if not ok:
            return ok, err
        if not self._org or not self._repo:
            return False, "repo.github.org and repo.github.repo must be configured."
        if not self._auth_secret_ref or not self._secrets.has_secret(self._auth_secret_ref):
            return False, f"GitHub credential '{self._auth_secret_ref}' is missing in SecretStore."
        return True, None

    def resolve_upstream_auth(self) -> UpstreamAuth:
        token = self._secrets.resolve_secret(self._auth_secret_ref).reveal()
        encoded = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        return UpstreamAuth(
            remote_url=self._remote_url,
            headers={"Authorization": f"Basic {encoded}"},
        )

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

    def write_file(self, request: RepoWriteRequest) -> RepoWriteResult:
        if self._org and self._repo:
            raise PreconditionFailedError(
                "Direct Board file writes are not supported on remote GitHub RepoStore.",
                hint="Edit repository files via a GitHub PR or use LocalGitRepoStore.",
            )
        return self._mirror.write_file(request)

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
        return self._mirror.rollback(
            path_prefix=path_prefix,
            target_sha=target_sha,
            actor_name=actor_name,
            actor_email=actor_email,
            reason=reason,
        )

    def publish_change(self, request: PublishRequest) -> PublishResult:
        if request.mode == "merge":
            return self._mirror.publish_change(request)
        preview = self._mirror.publish_change(
            PublishRequest(
                mode="propose",
                branch=request.branch,
                actor_id=request.actor_id,
                title=request.title,
                body=request.body,
                work_id=request.work_id,
                dry_run=True,
            )
        )
        if request.dry_run:
            return preview
        gh = self._github()
        try:
            resp = gh.rest.pulls.create(
                owner=self._org,
                repo=self._repo,
                title=request.title or f"chore: publish {request.branch}",
                body=request.body,
                head=request.branch,
                base=self._default_branch,
            )
            pr_url = str(resp.parsed_data.html_url)
        except Exception as exc:
            raise PreconditionFailedError(f"Failed to create GitHub PR: {exc}") from None
        return PublishResult(
            status="proposed",
            branch=request.branch,
            base_branch=self._default_branch,
            pr_url=pr_url,
            changed_files=preview.changed_files,
        )

    def list_branches(self, *, prefix: str = "") -> Sequence[RepoBranch]:
        return self._mirror.list_branches(prefix=prefix)

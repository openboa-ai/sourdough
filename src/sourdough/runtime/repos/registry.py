"""Fail-closed factory resolving Port 2 single-repo RepoStore backend."""

from __future__ import annotations

import pathlib

from sourdough.foundation.config import RepoConfig
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.errors import DomainRefused
from sourdough.runtime.repos.github import GitHubRepoStore
from sourdough.runtime.repos.local_git import LocalGitRepoStore


def create_repo_store(
    config: RepoConfig,
    *,
    data_dir: pathlib.Path,
    secret_store: SecretStore,
) -> RepoStore:
    """Instantiate the configured single-repo RepoStore fail-closed (ADR-22)."""
    bare_path = data_dir / "repo.git"
    if config.backend == "local":
        return LocalGitRepoStore(bare_path, default_branch=config.default_branch)
    if config.backend == "github":
        return GitHubRepoStore(
            bare_mirror_path=bare_path,
            config=config.github,
            secret_store=secret_store,
            default_branch=config.default_branch,
        )
    raise DomainRefused(
        f"Unsupported repo backend '{config.backend}'.",
        hint="Configure repo.backend to 'local' or 'github'.",
    )

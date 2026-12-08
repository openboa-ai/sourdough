"""Port 2 single-repo RepoStore adapters, native pre-receive gate, and standard git_sync."""

from sourdough.runtime.repos.git_reconcile import GitSyncContext
from sourdough.runtime.repos.git_sync import (
    SyncResult,
    build_git_auth_env,
    commit_and_push_safety_net,
    sync_repo_in_sandbox,
)
from sourdough.runtime.repos.github import GitHubRepoStore
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.runtime.repos.pre_receive import (
    MAX_CONSOLIDATION_DROP_RATIO,
    MAX_PERSONAL_DOC_BYTES,
    MAX_PERSONAL_DOC_LINES,
    PushEvaluationInput,
    evaluate_push_policy,
    touches_tier3_paths,
)
from sourdough.runtime.repos.registry import create_repo_store
from sourdough.runtime.repos.verify_branch import BranchVerifierDeps, SandboxBranchVerifier

__all__ = [
    "MAX_CONSOLIDATION_DROP_RATIO",
    "MAX_PERSONAL_DOC_BYTES",
    "MAX_PERSONAL_DOC_LINES",
    "BranchVerifierDeps",
    "GitHubRepoStore",
    "GitSyncContext",
    "LocalGitRepoStore",
    "PushEvaluationInput",
    "SandboxBranchVerifier",
    "SyncResult",
    "build_git_auth_env",
    "commit_and_push_safety_net",
    "create_repo_store",
    "evaluate_push_policy",
    "sync_repo_in_sandbox",
    "touches_tier3_paths",
]

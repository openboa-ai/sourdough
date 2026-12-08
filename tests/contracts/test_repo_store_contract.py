"""Port 2 Single-Repo RepoStore Contract Suite, pre-receive policy gate & git_sync tests."""

from __future__ import annotations

import os
import pathlib
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.foundation.config import GitHubRepoConfig
from sourdough.foundation.contracts.repos import PublishRequest, RepoWriteRequest
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxPolicy, SandboxSpec
from sourdough.foundation.errors import (
    PolicyDeniedError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.runtime.repos import (
    MAX_PERSONAL_DOC_BYTES,
    MAX_PERSONAL_DOC_LINES,
    GitHubRepoStore,
    GitSyncContext,
    LocalGitRepoStore,
    PushEvaluationInput,
    build_git_auth_env,
    commit_and_push_safety_net,
    evaluate_push_policy,
    sync_repo_in_sandbox,
)
from sourdough.runtime.secrets import EnvSecretStore


def test_pre_receive_policy_enforces_paths_sizes_anti_wipeout_and_no_force() -> None:
    # Own personal file on main -> allowed.
    ok = evaluate_push_policy(
        PushEvaluationInput(
            agent_id="ceo",
            agent_dir="agents/ceo",
            ref_name="refs/heads/main",
            access="rw",
            is_fast_forward=True,
            changed_files=("agents/ceo/MEMORY.md",),
            new_file_contents={"agents/ceo/MEMORY.md": b"# Memory\nLine 2\n"},
        )
    )
    assert ok.allowed is True

    # Shared path directly on main -> 403 with work/<id>/<slug> hint.
    shared = evaluate_push_policy(
        PushEvaluationInput(
            agent_id="ceo",
            agent_dir="agents/ceo",
            ref_name="refs/heads/main",
            access="rw",
            is_fast_forward=True,
            changed_files=("company/report.md",),
        )
    )
    assert shared.allowed is False
    assert "work/ceo/<slug>" in shared.hint

    # Sibling agent directory on feature branch -> ALWAYS 403.
    sibling = evaluate_push_policy(
        PushEvaluationInput(
            agent_id="ceo",
            agent_dir="agents/ceo",
            ref_name="refs/heads/work/ceo/sneaky",
            access="rw",
            is_fast_forward=True,
            changed_files=("agents/finance/MEMORY.md",),
        )
    )
    assert sibling.allowed is False
    assert "Cross-employee" in sibling.reason

    # Non-fast-forward force push -> 403.
    force = evaluate_push_policy(
        PushEvaluationInput(
            agent_id="ceo",
            agent_dir="agents/ceo",
            ref_name="refs/heads/main",
            access="rw",
            is_fast_forward=False,
            changed_files=("agents/ceo/MEMORY.md",),
        )
    )
    assert force.allowed is False

    # Oversized MEMORY.md -> 403.
    too_many_lines = b"x\n" * (MAX_PERSONAL_DOC_LINES + 1)
    assert (
        evaluate_push_policy(
            PushEvaluationInput(
                agent_id="ceo",
                agent_dir="agents/ceo",
                ref_name="refs/heads/main",
                access="rw",
                is_fast_forward=True,
                changed_files=("agents/ceo/MEMORY.md",),
                new_file_contents={"agents/ceo/MEMORY.md": too_many_lines},
            )
        ).allowed
        is False
    )
    assert (
        evaluate_push_policy(
            PushEvaluationInput(
                agent_id="ceo",
                agent_dir="agents/ceo",
                ref_name="refs/heads/main",
                access="rw",
                is_fast_forward=True,
                changed_files=("agents/ceo/AGENTS.md",),
                new_file_contents={"agents/ceo/AGENTS.md": b"a" * (MAX_PERSONAL_DOC_BYTES + 1)},
            )
        ).allowed
        is False
    )

    # Consolidation > 50% drop -> divert to consolidation-review/<id>/<shift>.
    wipeout = evaluate_push_policy(
        PushEvaluationInput(
            agent_id="ceo",
            agent_dir="agents/ceo",
            ref_name="refs/heads/main",
            access="rw",
            is_fast_forward=True,
            changed_files=("agents/ceo/MEMORY.md",),
            new_file_contents={"agents/ceo/MEMORY.md": b"line1\nline2\n"},
            old_memory_lines=20,
            is_consolidation=True,
            shift_id="sh-9",
        )
    )
    assert wipeout.allowed is False
    assert wipeout.divert_branch == "consolidation-review/ceo/sh-9"


def _git_run(
    cwd: pathlib.Path, *args: str, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)


def test_local_git_store_bootstrap_native_hook_publish_and_rollback(tmp_path: pathlib.Path) -> None:
    store = LocalGitRepoStore(tmp_path / "repo.git")
    assert store.is_available() == (True, None)
    initial_sha = store.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            "AGENTS.md": b"# Company Rules\n",
            "agents/ceo/MEMORY.md": b"# CEO Memory\n",
            "agents/finance/MEMORY.md": b"# Finance Memory\n",
        }
    )
    assert len(initial_sha) == 40
    # Idempotent second ensure_repo preserves HEAD.
    assert store.ensure_repo() == initial_sha
    assert store.read_file("CHARTER.md") == b"# Charter\n"
    assert len(store.list_files()) == 4
    assert len(store.log()) == 1

    # Native pre-receive hook blocks sibling write and allows own dir push.
    clone_dir = tmp_path / "clone"
    assert _git_run(tmp_path, "clone", str(store.bare_repo_path), str(clone_dir)).returncode == 0
    (clone_dir / "agents/finance/MEMORY.md").write_text("tampered\n", encoding="utf-8")
    _git_run(clone_dir, "add", ".")
    _git_run(clone_dir, "-c", "user.name=CEO", "-c", "user.email=ceo@sd", "commit", "-m", "bad")
    push_env = {
        "SOURDOUGH_PUSH_AGENT_ID": "ceo",
        "SOURDOUGH_PUSH_AGENT_DIR": "agents/ceo",
        "SOURDOUGH_PUSH_ACCESS": "rw",
    }
    bad_push = _git_run(clone_dir, "push", "origin", "main", env_extra=push_env)
    assert bad_push.returncode != 0
    assert "403" in bad_push.stderr

    # Reset and push own file on main -> succeeds.
    _git_run(clone_dir, "reset", "--hard", "HEAD~1")
    (clone_dir / "agents/ceo/MEMORY.md").write_text("# CEO Memory\nUpdated\n", encoding="utf-8")
    _git_run(clone_dir, "add", ".")
    _git_run(clone_dir, "-c", "user.name=CEO", "-c", "user.email=ceo@sd", "commit", "-m", "own")
    ok_push = _git_run(clone_dir, "push", "origin", "main", env_extra=push_env)
    assert ok_push.returncode == 0
    assert b"Updated" in store.read_file("agents/ceo/MEMORY.md")

    # Feature branch editing Tier 3 CHARTER.md: self-merge rejected, independent reviewer succeeds.
    _git_run(clone_dir, "checkout", "-b", "work/ceo/charter-v2")
    (clone_dir / "CHARTER.md").write_text("# Charter v2\n", encoding="utf-8")
    _git_run(clone_dir, "add", ".")
    _git_run(clone_dir, "-c", "user.name=CEO", "-c", "user.email=ceo@sd", "commit", "-m", "charter")
    assert (
        _git_run(clone_dir, "push", "origin", "work/ceo/charter-v2", env_extra=push_env).returncode
        == 0
    )

    proposed = store.publish_change(
        PublishRequest(mode="propose", branch="work/ceo/charter-v2", actor_id="agent:ceo")
    )
    assert proposed.status == "proposed"
    assert "CHARTER.md" in proposed.changed_files

    with pytest.raises(PolicyDeniedError, match="Self-merge is prohibited"):
        store.publish_change(
            PublishRequest(mode="merge", branch="work/ceo/charter-v2", actor_id="agent:ceo")
        )

    merged = store.publish_change(
        PublishRequest(mode="merge", branch="work/ceo/charter-v2", actor_id="board:owner")
    )
    assert merged.status == "merged"
    assert store.read_file("CHARTER.md") == b"# Charter v2\n"

    # Rollback agents/ceo/ back to initial_sha.
    rb_sha = store.rollback(
        path_prefix="agents/ceo",
        target_sha=initial_sha,
        actor_name="Board",
        actor_email="board@sd",
        reason="audit revert",
    )
    assert rb_sha != initial_sha
    assert store.read_file("agents/ceo/MEMORY.md") == b"# CEO Memory\n"


def test_local_git_store_direct_file_write_and_blob_cas(tmp_path: pathlib.Path) -> None:
    """REQ-CW2-03: get_blob_sha & write_file optimistic CAS + path traversal rejection."""
    store = LocalGitRepoStore(tmp_path / "repo.git")
    store.ensure_repo(initial_files={"CHARTER.md": b"# Charter\n"})
    blob0 = store.get_blob_sha("CHARTER.md")
    assert blob0 is not None and len(blob0) == 40
    assert store.get_blob_sha("does-not-exist.md") is None
    wr = store.write_file(
        RepoWriteRequest(
            path="CHARTER.md",
            content=b"# Charter v3\n",
            expected_blob_sha=blob0,
            message="direct board edit",
            author_name="board:owner",
            author_email="board@sd",
        )
    )
    assert wr.blob_sha != blob0 and len(wr.commit_sha) == 40
    assert store.read_file("CHARTER.md") == b"# Charter v3\n"
    with pytest.raises(VersionConflictError):
        store.write_file(
            RepoWriteRequest(path="CHARTER.md", content=b"# Stale\n", expected_blob_sha=blob0)
        )
    with pytest.raises(ValidationFailedError):
        store.write_file(RepoWriteRequest(path="../escape.md", content=b"bad"))


def test_git_sync_clean_noop_and_non_destructive_conflict_diversion(
    tmp_path: pathlib.Path,
) -> None:
    store = LocalGitRepoStore(tmp_path / "repo.git")
    store.ensure_repo(initial_files={"agents/ceo/MEMORY.md": b"line-a\n"})
    # Allow FakeSandboxRuntime direct push to local bare repo path in this unit test.
    (store.bare_repo_path / "hooks" / "pre-receive").unlink()

    env = build_git_auth_env("http://control-plane:8000/v1/git/repo.git", "tok-123")
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "Bearer tok-123" in env["GIT_CONFIG_VALUE_0"]

    rt = FakeSandboxRuntime(tmp_path / "sbx")
    handle = rt.acquire(
        SandboxSpec("inst-a", "ceo", "sourdough-agent:dev", SandboxPolicy(), "sha-1")
    )
    mount = RepoMountSpec(
        mount_path="/repo",
        agent_dir="agents/ceo",
        proxy_url=store.bare_repo_path.as_uri(),
        branch="main",
    )
    sha0 = sync_repo_in_sandbox(rt, handle, mount, shift_token="tok-123")
    assert len(sha0) == 40

    # Clean NO_OP skips commit.
    noop = commit_and_push_safety_net(
        rt, handle, mount, shift_token="tok-123", agent_id="ceo", shift_id="sh-1"
    )
    assert noop.status == "clean"
    assert noop.commit_sha == sha0

    # Create conflicting upstream commit on agents/ceo/MEMORY.md.
    other = tmp_path / "other"
    _git_run(tmp_path, "clone", str(store.bare_repo_path), str(other))
    (other / "agents/ceo/MEMORY.md").write_text("upstream-change\n", encoding="utf-8")
    _git_run(other, "add", ".")
    _git_run(other, "-c", "user.name=Other", "-c", "user.email=o@sd", "commit", "-m", "upstream")
    assert _git_run(other, "push", "origin", "main").returncode == 0

    # Local conflicting edit inside sandbox -> must divert to conflict/ceo/sh-2 without --force.
    rt.write_file(handle, "/repo/agents/ceo/MEMORY.md", b"local-conflict\n")
    res = commit_and_push_safety_net(
        rt, handle, mount, shift_token="tok-123", agent_id="ceo", shift_id="sh-2"
    )
    assert res.status == "conflict"
    assert res.conflict_branch == "conflict/ceo/sh-2"
    assert b"upstream-change" in store.read_file("agents/ceo/MEMORY.md", ref="main")
    assert b"local-conflict" in store.read_file("agents/ceo/MEMORY.md", ref="conflict/ceo/sh-2")


def test_git_sync_reconciles_stale_branch_and_preserves_dirty_agent_edits(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-03: stale/diverged clones realign cleanly and preserve unsaved agents/<id>/ edits."""
    store = LocalGitRepoStore(tmp_path / "repo.git")
    store.ensure_repo(
        initial_files={
            "agents/ceo/MEMORY.md": b"base-memory\n",
            "company/plan.md": b"v1\n",
        }
    )
    (store.bare_repo_path / "hooks" / "pre-receive").unlink()

    rt = FakeSandboxRuntime(tmp_path / "sbx")
    handle = rt.acquire(
        SandboxSpec("inst-a", "ceo", "sourdough-agent:dev", SandboxPolicy(), "sha-rec")
    )
    mount = RepoMountSpec(
        mount_path="/repo",
        agent_dir="agents/ceo",
        proxy_url=store.bare_repo_path.as_uri(),
        branch="main",
    )
    sync_repo_in_sandbox(rt, handle, mount, shift_token="tok-1")

    # Advance origin/main from another clone.
    other = tmp_path / "other"
    _git_run(tmp_path, "clone", str(store.bare_repo_path), str(other))
    (other / "company/plan.md").write_text("v2-upstream\n", encoding="utf-8")
    _git_run(other, "add", ".")
    _git_run(other, "-c", "user.name=Other", "-c", "user.email=o@sd", "commit", "-m", "v2")
    assert _git_run(other, "push", "origin", "main").returncode == 0
    upstream_sha = _git_run(other, "rev-parse", "HEAD").stdout.strip()

    # Case 1: Stale feature branch with dirty stray shared edit (clean agents/ceo/) -> realigns
    # cleanly to origin/main without creating a conflict branch or force-pushing.
    sbx_repo = tmp_path / "sbx" / handle.sandbox_id / "repo"
    assert _git_run(sbx_repo, "checkout", "-b", "work/ceo/stale").returncode == 0
    (sbx_repo / "company/plan.md").write_text("stray-aborted-edit\n", encoding="utf-8")
    conflicts_clean: list[str] = []
    sha_clean = sync_repo_in_sandbox(
        rt,
        handle,
        mount,
        shift_token="tok-2",
        ctx=GitSyncContext(agent_id="ceo", shift_id="sh-clean", on_conflict=conflicts_clean.append),
    )
    assert sha_clean == upstream_sha
    assert conflicts_clean == []
    assert (sbx_repo / "company/plan.md").read_text(encoding="utf-8") == "v2-upstream\n"

    # Case 2: Diverged local history + dirty unsaved agents/ceo/MEMORY.md -> preserves own edits
    # to conflict/ceo/sh-dirty, invokes callback, and realigns clone cleanly to origin/main.
    (sbx_repo / "agents/ceo/MEMORY.md").write_text("diverged-local-commit\n", encoding="utf-8")
    _git_run(sbx_repo, "add", "agents/ceo/MEMORY.md")
    _git_run(sbx_repo, "-c", "user.name=CEO", "-c", "user.email=c@sd", "commit", "-m", "local")
    (sbx_repo / "agents/ceo/MEMORY.md").write_text("unsaved-dirty-note\n", encoding="utf-8")

    (other / "agents/ceo/MEMORY.md").write_text("upstream-note\n", encoding="utf-8")
    _git_run(other, "add", ".")
    _git_run(other, "-c", "user.name=Other", "-c", "user.email=o@sd", "commit", "-m", "up2")
    assert _git_run(other, "push", "origin", "main").returncode == 0
    upstream_sha2 = _git_run(other, "rev-parse", "HEAD").stdout.strip()

    conflicts_dirty: list[str] = []
    sha_dirty = sync_repo_in_sandbox(
        rt,
        handle,
        mount,
        shift_token="tok-3",
        ctx=GitSyncContext(agent_id="ceo", shift_id="sh-dirty", on_conflict=conflicts_dirty.append),
    )
    assert sha_dirty == upstream_sha2
    assert conflicts_dirty == ["conflict/ceo/sh-dirty"]
    assert b"upstream-note" in store.read_file("agents/ceo/MEMORY.md", ref="main")
    assert b"unsaved-dirty-note" in store.read_file(
        "agents/ceo/MEMORY.md", ref="conflict/ceo/sh-dirty"
    )


def test_github_repo_store_auth_and_pr_creation(tmp_path: pathlib.Path) -> None:
    secrets = EnvSecretStore(prefix="GH_TEST_", environ={})
    ref = secrets.put_secret("gh_token", "fake-token-value")

    class _FakePulls:
        def create(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                parsed_data=SimpleNamespace(html_url="https://github.com/openboa-ai/co/pull/7")
            )

    fake_gh = SimpleNamespace(rest=SimpleNamespace(pulls=_FakePulls()))
    store = GitHubRepoStore(
        bare_mirror_path=tmp_path / "mirror.git",
        config=GitHubRepoConfig(org="openboa-ai", repo="co", auth_secret_ref=ref),
        secret_store=secrets,
        github_client=fake_gh,
    )
    assert store.is_available() == (True, None)
    auth = store.resolve_upstream_auth()
    assert auth.remote_url == "https://github.com/openboa-ai/co.git"
    assert auth.headers["Authorization"].startswith("Basic ")

    store.ensure_repo(initial_files={"CHARTER.md": b"# Init\n"})
    clone = tmp_path / "cl"
    _git_run(tmp_path, "clone", str(store.bare_repo_path), str(clone))
    _git_run(clone, "checkout", "-b", "work/ceo/update")
    (clone / "company").mkdir()
    (clone / "company/note.md").write_text("hi\n", encoding="utf-8")
    _git_run(clone, "add", ".")
    _git_run(clone, "-c", "user.name=CEO", "-c", "user.email=ceo@sd", "commit", "-m", "note")
    _git_run(
        clone,
        "push",
        "origin",
        "work/ceo/update",
        env_extra={"SOURDOUGH_BYPASS_HOOK": "1"},
    )
    res = store.publish_change(
        PublishRequest(mode="propose", branch="work/ceo/update", actor_id="agent:ceo")
    )
    assert res.status == "proposed"
    assert res.pr_url == "https://github.com/openboa-ai/co/pull/7"

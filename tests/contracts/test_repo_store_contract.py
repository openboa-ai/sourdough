"""Port 2 Single-Repo RepoStore Contract Suite, pre-receive policy gate & git_sync tests."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess

import httpx
import pytest
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.foundation.config import GitHubRepoConfig
from sourdough.foundation.contracts.repos import PublishRequest, RepoWriteRequest
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxPolicy, SandboxSpec
from sourdough.foundation.errors import (
    PolicyDeniedError,
    PreconditionFailedError,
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
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, check=False, text=True
    )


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


def _setup_github_store_with_upstream(
    tmp_path: pathlib.Path,
    *,
    http_client: httpx.Client | None = None,
) -> tuple[GitHubRepoStore, pathlib.Path, EnvSecretStore, str]:
    secrets = EnvSecretStore(prefix="GH_TEST_", environ={})
    ref = secrets.put_secret("gh_token", "fake-token-value")
    upstream_bare = tmp_path / "upstream.git"
    upstream_bare.mkdir()
    assert _git_run(upstream_bare, "init", "--bare", "--initial-branch=main").returncode == 0
    store = GitHubRepoStore(
        bare_mirror_path=tmp_path / "mirror.git",
        config=GitHubRepoConfig(
            org="openboa-ai",
            repo="co",
            remote_url=str(upstream_bare),
            auth_secret_ref=ref,
        ),
        secret_store=secrets,
        http_client=http_client,
    )
    store.ensure_repo(initial_files={"CHARTER.md": b"# Init\n"})
    assert (
        _git_run(
            store.bare_repo_path, "push", str(upstream_bare), "refs/heads/main:refs/heads/main"
        ).returncode
        == 0
    )
    return store, upstream_bare, secrets, ref


def _push_feature_branch(
    tmp_path: pathlib.Path, bare_repo: pathlib.Path, branch: str, rel_path: str, content: str
) -> None:
    clone = tmp_path / f"cl_{branch.replace('/', '_')}"
    _git_run(tmp_path, "clone", str(bare_repo), str(clone))
    _git_run(clone, "checkout", "-b", branch)
    dest = clone / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    _git_run(clone, "add", ".")
    _git_run(clone, "-c", "user.name=CEO", "-c", "user.email=ceo@sd", "commit", "-m", "note")
    assert (
        _git_run(
            clone, "push", "origin", branch, env_extra={"SOURDOUGH_BYPASS_HOOK": "1"}
        ).returncode
        == 0
    )


def test_github_repo_store_write_and_merge_upstream_sync(tmp_path: pathlib.Path) -> None:
    """GitHubRepoStore write_file() and publish_change(mode='merge') push commits upstream."""
    store, upstream_bare, _, _ = _setup_github_store_with_upstream(tmp_path)
    assert store.is_available() == (True, None)
    auth = store.resolve_upstream_auth()
    assert auth.remote_url == str(upstream_bare)
    assert auth.headers["Authorization"].startswith("Basic ")

    blob0 = store.get_blob_sha("CHARTER.md")
    assert blob0 is not None
    wr = store.write_file(
        RepoWriteRequest(
            path="CHARTER.md",
            content=b"# Charter v2\n",
            expected_blob_sha=blob0,
            message="board update",
            author_name="board:owner",
            author_email="board@sd",
        )
    )
    assert wr.blob_sha != blob0
    assert _git_run(upstream_bare, "show", "main:CHARTER.md").stdout == "# Charter v2\n"
    assert _git_run(upstream_bare, "rev-parse", "refs/heads/main").stdout.strip() == wr.commit_sha

    _push_feature_branch(
        tmp_path, store.bare_repo_path, "work/ceo/update", "company/note.md", "hi\n"
    )
    merged = store.publish_change(
        PublishRequest(mode="merge", branch="work/ceo/update", actor_id="board:owner")
    )
    assert merged.status == "merged"
    assert _git_run(upstream_bare, "show", "main:company/note.md").stdout == "hi\n"
    assert (
        _git_run(upstream_bare, "rev-parse", "refs/heads/main").stdout.strip() == merged.commit_sha
    )


def test_github_repo_store_httpx_pr_and_conflict(tmp_path: pathlib.Path) -> None:
    """Port 2 parity: propose pushes head branch upstream, httpx PR API & CAS conflicts."""
    pr_requests: list[tuple[str, str, str, dict[str, object]]] = []
    pr_status = 201

    def _mock_github_api(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        pr_requests.append(
            (request.method, str(request.url), request.headers.get("authorization", ""), body)
        )
        if pr_status != 201:
            return httpx.Response(pr_status, json={"message": "PR already exists"})
        return httpx.Response(201, json={"html_url": "https://github.com/openboa-ai/co/pull/7"})

    http_client = httpx.Client(transport=httpx.MockTransport(_mock_github_api))
    try:
        store, upstream_bare, _, _ = _setup_github_store_with_upstream(
            tmp_path, http_client=http_client
        )
        _push_feature_branch(
            tmp_path, store.bare_repo_path, "work/ceo/pr", "company/pr.md", "draft\n"
        )
        res = store.publish_change(
            PublishRequest(
                mode="propose",
                branch="work/ceo/pr",
                actor_id="agent:ceo",
                title="Add pr",
                body="Summary",
            )
        )
        assert res.status == "proposed"
        assert res.pr_url == "https://github.com/openboa-ai/co/pull/7"
        assert _git_run(upstream_bare, "show", "refs/heads/work/ceo/pr:company/pr.md").stdout == (
            "draft\n"
        )
        assert pr_requests == [
            (
                "POST",
                "https://api.github.com/repos/openboa-ai/co/pulls",
                "Bearer fake-token-value",
                {"title": "Add pr", "body": "Summary", "head": "work/ceo/pr", "base": "main"},
            )
        ]
        pr_status = 422
        with pytest.raises(PreconditionFailedError, match="Failed to create GitHub PR"):
            store.publish_change(
                PublishRequest(mode="propose", branch="work/ceo/pr", actor_id="agent:ceo")
            )
        with pytest.raises(VersionConflictError):
            store.write_file(
                RepoWriteRequest(
                    path="CHARTER.md", content=b"# Conflict\n", expected_blob_sha="0" * 40
                )
            )
        assert _git_run(upstream_bare, "show", "main:CHARTER.md").stdout == "# Init\n"
    finally:
        http_client.close()


def test_github_repo_store_rollback_on_push_failure(tmp_path: pathlib.Path) -> None:
    """Upstream push failures roll back mirror refs & skip PR API; rollback() syncs upstream."""
    pr_calls = 0

    def _mock_github_api(_request: httpx.Request) -> httpx.Response:
        nonlocal pr_calls
        pr_calls += 1
        return httpx.Response(201, json={"html_url": "https://github.com/openboa-ai/co/pull/8"})

    http_client = httpx.Client(transport=httpx.MockTransport(_mock_github_api))
    try:
        store, upstream_bare, secrets, ref = _setup_github_store_with_upstream(
            tmp_path, http_client=http_client
        )
        _push_feature_branch(
            tmp_path, store.bare_repo_path, "work/ceo/pr", "company/pr.md", "draft\n"
        )
        bad_store = GitHubRepoStore(
            bare_mirror_path=store.bare_repo_path,
            config=GitHubRepoConfig(
                org="openboa-ai",
                repo="co",
                remote_url=str(tmp_path / "missing-upstream.git"),
                auth_secret_ref=ref,
            ),
            secret_store=secrets,
            http_client=http_client,
        )
        with pytest.raises(PreconditionFailedError, match="upstream push failed"):
            bad_store.publish_change(
                PublishRequest(mode="propose", branch="work/ceo/pr", actor_id="agent:ceo")
            )
        assert pr_calls == 0
        assert _git_run(
            store.bare_repo_path, "rev-parse", "--verify", "refs/heads/work/ceo/pr"
        ).stdout.strip()

        before_sha = _git_run(store.bare_repo_path, "rev-parse", "refs/heads/main").stdout.strip()
        with pytest.raises(PreconditionFailedError, match="upstream push failed"):
            bad_store.write_file(RepoWriteRequest(path="CHARTER.md", content=b"# Diverged\n"))
        assert (
            _git_run(store.bare_repo_path, "rev-parse", "refs/heads/main").stdout.strip()
            == before_sha
        )
        assert store.read_file("CHARTER.md") == b"# Init\n"

        with pytest.raises(PreconditionFailedError, match="upstream push failed"):
            bad_store.publish_change(
                PublishRequest(mode="merge", branch="work/ceo/pr", actor_id="board:owner")
            )
        assert (
            _git_run(store.bare_repo_path, "rev-parse", "refs/heads/main").stdout.strip()
            == before_sha
        )
        # Successful rollback pushes reverted tree upstream as well.
        v2 = store.write_file(RepoWriteRequest(path="CHARTER.md", content=b"# v2\n"))
        assert _git_run(upstream_bare, "show", "main:CHARTER.md").stdout == "# v2\n"
        rb_sha = store.rollback(
            path_prefix="CHARTER.md",
            target_sha=before_sha,
            actor_name="board",
            actor_email="board@sd",
            reason="revert",
        )
        assert rb_sha != v2.commit_sha
        assert _git_run(upstream_bare, "show", "main:CHARTER.md").stdout == "# Init\n"
        assert _git_run(upstream_bare, "rev-parse", "refs/heads/main").stdout.strip() == rb_sha
    finally:
        http_client.close()


def test_github_repo_store_push_timeout_rolls_back_mirror_for_retry(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TimeoutExpired during git push rolls back local mirror ref so retry still pushes upstream."""
    store, upstream_bare, _secrets, _ref = _setup_github_store_with_upstream(tmp_path)
    before_sha = _git_run(store.bare_repo_path, "rev-parse", "refs/heads/main").stdout.strip()
    real_run = subprocess.run
    timed_out_once = {"done": False}

    def _timeout_first_push(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        cmd = args[0] if args else kwargs.get("args")
        if (
            not timed_out_once["done"]
            and isinstance(cmd, list)
            and len(cmd) >= 3
            and cmd[0] == "git"
            and cmd[1] == "push"
            and cmd[2] == str(upstream_bare)
        ):
            timed_out_once["done"] = True
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=60.0)
        return real_run(*args, **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr("sourdough.runtime.repos.github.subprocess.run", _timeout_first_push)
    with pytest.raises(PreconditionFailedError, match="upstream push failed"):
        store.write_file(RepoWriteRequest(path="CHARTER.md", content=b"# Retried\n"))

    # Local mirror MUST be rolled back to before_sha so a retry does not silently no-op.
    assert (
        _git_run(store.bare_repo_path, "rev-parse", "refs/heads/main").stdout.strip() == before_sha
    )
    assert _git_run(upstream_bare, "show", "main:CHARTER.md").stdout == "# Init\n"

    # Retrying the identical write_file now commits and pushes cleanly to upstream.
    retried = store.write_file(RepoWriteRequest(path="CHARTER.md", content=b"# Retried\n"))
    assert retried.commit_sha != before_sha
    assert _git_run(upstream_bare, "show", "main:CHARTER.md").stdout == "# Retried\n"


def test_github_repo_store_cas_rollback_preserves_concurrent_commit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CAS git update-ref rollback never clobbers a concurrent commit that advanced the branch."""
    store, upstream_bare, _secrets, _ref = _setup_github_store_with_upstream(tmp_path)
    real_run = subprocess.run
    concurrent_sha: dict[str, str] = {}

    def _advance_during_push(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        cmd = args[0] if args else kwargs.get("args")
        if (
            not concurrent_sha
            and isinstance(cmd, list)
            and len(cmd) >= 3
            and cmd[0] == "git"
            and cmd[1] == "push"
            and cmd[2] == str(upstream_bare)
        ):
            # Simulate a concurrent mirror push advancing main before upstream push fails.
            res_conc = store._mirror.write_file(
                RepoWriteRequest(path="CONCURRENT.md", content=b"concurrent\n")
            )
            concurrent_sha["sha"] = res_conc.commit_sha
            return subprocess.CompletedProcess(cmd, 1, b"", b"simulated upstream rejection")
        return real_run(*args, **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr("sourdough.runtime.repos.github.subprocess.run", _advance_during_push)
    with pytest.raises(PreconditionFailedError, match="upstream push failed"):
        store.write_file(RepoWriteRequest(path="CHARTER.md", content=b"# Board Write\n"))

    assert concurrent_sha["sha"]
    assert (
        _git_run(store.bare_repo_path, "rev-parse", "refs/heads/main").stdout.strip()
        == concurrent_sha["sha"]
    )
    assert store.read_file("CONCURRENT.md") == b"concurrent\n"

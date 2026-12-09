"""Plane 1 ephemeral ro-sandbox branch verifier for unforgeable merge gates."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

from sourdough.foundation.checks_config import (
    RepoCheckSpec,
    cluster_oracle_diagnostics,
    matches_check_paths,
    parse_checks_manifest,
)
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.repos import BranchCheckOutcome, BranchVerificationReport
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    NetworkEndpointRule,
    RepoMountSpec,
    SandboxHandle,
    SandboxPolicy,
    SandboxResourceLimits,
    SandboxRuntime,
    SandboxSpec,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry
from sourdough.runtime.repos.git_sync import build_git_auth_env, sync_repo_in_sandbox

_MAX_OUTPUT_TAIL_CHARS = 1500
_VERIFY_TOKEN_TTL_NS = 300 * 1_000_000_000


def _policy_sha(policy: SandboxPolicy) -> str:
    payload = {
        "read_only_root": policy.read_only_root,
        "writable_paths": list(policy.writable_paths),
        "allow_network": policy.allow_network,
        "allowed_endpoints": [
            {"name": ep.name, "host": ep.host, "port": ep.port, "protocol": ep.protocol}
            for ep in policy.allowed_endpoints
        ],
        "memory_mb": policy.limits.memory_mb,
        "cpu_cores": policy.limits.cpu_cores,
        "pids_limit": policy.limits.pids_limit,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _build_ro_verify_policy(
    cfg: RuntimeConfig, *, repo_proxy_url: str | None = None
) -> SandboxPolicy:
    target_url = repo_proxy_url or cfg.sandbox_proxy.advertised_url
    parsed = urlparse(target_url)
    host = parsed.hostname or "control-plane"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    proto: Literal["http", "https"] = "https" if parsed.scheme == "https" else "http"
    proxy_rule = NetworkEndpointRule(name="sandbox_proxy", host=host, port=port, protocol=proto)
    p = cfg.sandbox.policy
    return SandboxPolicy(
        read_only_root=True,
        allow_network=False,
        allowed_endpoints=(proxy_rule,),
        limits=SandboxResourceLimits(
            memory_mb=p.memory_mb,
            cpu_cores=p.cpu_cores,
            pids_limit=p.pids_limit,
            disk_mb=p.disk_mb,
            idle_timeout_seconds=p.idle_timeout_seconds,
        ),
        frozen=True,
    )


@dataclass(frozen=True, slots=True)
class BranchVerifierDeps:
    """Bounded dependencies for Plane 1 isolated ephemeral branch verification."""

    sandbox: SandboxRuntime
    tokens: ShiftTokenRegistry
    config_provider: Callable[[], RuntimeConfig]
    repo_proxy_url: str | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class SandboxBranchVerifier:
    """Executes default_branch:.sourdough/checks.json strictly inside an ephemeral ro sandbox."""

    def __init__(self, deps: BranchVerifierDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._ids: IdGenerator = deps.ids or UuidIdGenerator()

    def _overlay_trusted_oracles(
        self,
        handle: SandboxHandle,
        *,
        default_branch: str,
        proxy_url: str,
        token: str,
    ) -> None:
        """Overlay trusted default_branch:.sourdough/oracles/** into the ro-sandbox."""
        env = build_git_auth_env(proxy_url, token)
        self._deps.sandbox.start_exec(
            handle,
            ExecRequest(
                argv=("git", "-C", "/repo", "fetch", "origin", default_branch),
                cwd="/repo",
                env=env,
                timeout_seconds=30.0,
            ),
        ).wait(timeout_seconds=35.0)
        self._deps.sandbox.start_exec(
            handle,
            ExecRequest(
                argv=("rm", "-rf", "/repo/.sourdough/oracles"),
                cwd="/repo",
                timeout_seconds=10.0,
            ),
        ).wait(timeout_seconds=15.0)
        ls_res = self._deps.sandbox.start_exec(
            handle,
            ExecRequest(
                argv=(
                    "git",
                    "-C",
                    "/repo",
                    "ls-tree",
                    "-d",
                    f"origin/{default_branch}",
                    ".sourdough/oracles",
                ),
                cwd="/repo",
                env=env,
                timeout_seconds=15.0,
            ),
        ).wait(timeout_seconds=20.0)
        if ls_res.exit_code == 0 and ls_res.stdout.strip():
            self._deps.sandbox.start_exec(
                handle,
                ExecRequest(
                    argv=(
                        "git",
                        "-C",
                        "/repo",
                        "checkout",
                        f"origin/{default_branch}",
                        "--",
                        ".sourdough/oracles",
                    ),
                    cwd="/repo",
                    env=env,
                    timeout_seconds=20.0,
                ),
            ).wait(timeout_seconds=25.0)

    def _run_spec(self, handle: SandboxHandle, spec: RepoCheckSpec) -> BranchCheckOutcome:
        cwd = "/repo" if spec.cwd_rel in {"", "."} else f"/repo/{spec.cwd_rel.strip('/')}"
        res = self._deps.sandbox.start_exec(
            handle,
            ExecRequest(argv=spec.argv, cwd=cwd, timeout_seconds=spec.timeout_seconds),
        ).wait(timeout_seconds=spec.timeout_seconds + 5.0)
        combined = (
            res.stdout.decode("utf-8", errors="replace")
            + ("\n" if res.stdout and res.stderr else "")
            + res.stderr.decode("utf-8", errors="replace")
        ).strip()
        passed = (res.exit_code == 0) and not res.timed_out and not res.transport_error
        if spec.oracle:
            clustered = cluster_oracle_diagnostics(
                combined,
                passed=passed,
                exit_code=res.exit_code,
                timed_out=res.timed_out,
            )
            tail = json.dumps(clustered, sort_keys=True)
        else:
            tail = combined[-_MAX_OUTPUT_TAIL_CHARS:] if combined else ""
        return BranchCheckOutcome(
            name=spec.name,
            passed=passed,
            exit_code=res.exit_code,
            timed_out=res.timed_out,
            duration_ms=res.duration_ms,
            output_tail=tail,
        )

    def verify_branch(
        self,
        *,
        branch: str,
        commit_sha: str,
        checks_manifest_raw: bytes,
        changed_files: Sequence[str],
    ) -> BranchVerificationReport:
        """Checkout commit_sha ro inside ephemeral sandbox and run trusted checks."""
        manifest = parse_checks_manifest(checks_manifest_raw)
        selected = [c for c in manifest.checks if matches_check_paths(c.paths_glob, changed_files)]
        if not selected:
            return BranchVerificationReport(
                branch=branch,
                commit_sha=commit_sha,
                passed=True,
                checks=(),
                summary="No matching checks declared in default_branch:.sourdough/checks.json.",
            )
        ok, err = self._deps.sandbox.is_available()
        if not ok:
            return BranchVerificationReport(
                branch=branch,
                commit_sha=commit_sha,
                passed=False,
                checks=(),
                summary=f"Plane 1 sandbox unavailable for verification: {err or 'unavailable'}",
            )
        cfg = self._deps.config_provider()
        proxy_url = (
            self._deps.repo_proxy_url or f"{cfg.sandbox_proxy.advertised_url}/v1/git/repo.git"
        )
        policy = _build_ro_verify_policy(cfg, repo_proxy_url=proxy_url)
        verify_id = self._ids.new_id("ver")
        token = self._deps.tokens.mint(
            ShiftPrincipal(
                instance_id=cfg.instance_id,
                agent_id="system-verifier",
                shift_id=verify_id,
                fencing_token=1,
                expires_at_ns=self._clock.now_ns() + _VERIFY_TOKEN_TTL_NS,
                repo_access="ro",
                agent_dir="",
            )
        )
        handle = self._deps.sandbox.acquire(
            SandboxSpec(
                instance_id=cfg.instance_id,
                agent_id="system-verifier",
                image=cfg.sandbox.image,
                policy=policy,
                policy_sha=_policy_sha(policy),
                request_id=verify_id,
                ephemeral=True,
                labels={"sourdough.purpose": "plane1_branch_verify"},
            )
        )
        try:
            mount = RepoMountSpec(
                mount_path="/repo",
                agent_dir="",
                proxy_url=proxy_url,
                branch=branch,
                access="ro",
            )
            sync_repo_in_sandbox(self._deps.sandbox, handle, mount, shift_token=token)
            co = self._deps.sandbox.start_exec(
                handle,
                ExecRequest(
                    argv=("git", "-C", "/repo", "checkout", "--detach", commit_sha),
                    cwd="/repo",
                    timeout_seconds=30.0,
                ),
            ).wait(timeout_seconds=35.0)
            if co.exit_code != 0:
                detail = co.stderr.decode("utf-8", errors="replace").strip()[-400:]
                return BranchVerificationReport(
                    branch=branch,
                    commit_sha=commit_sha,
                    passed=False,
                    checks=(),
                    summary=f"Failed to check out commit {commit_sha[:12]} in ro sandbox: {detail}",
                )
            if any(spec.oracle for spec in selected):
                self._overlay_trusted_oracles(
                    handle,
                    default_branch=cfg.repo.default_branch,
                    proxy_url=proxy_url,
                    token=token,
                )
            outcomes = tuple(self._run_spec(handle, spec) for spec in selected)
            all_ok = all(o.passed for o in outcomes)
            passed_cnt = sum(1 for o in outcomes if o.passed)
            return BranchVerificationReport(
                branch=branch,
                commit_sha=commit_sha,
                passed=all_ok,
                checks=outcomes,
                summary=f"Plane 1 verification {passed_cnt}/{len(outcomes)} checks passed.",
            )
        finally:
            self._deps.tokens.revoke_shift(verify_id)
            self._deps.sandbox.release(handle, destroy=True)


__all__ = ["BranchVerifierDeps", "SandboxBranchVerifier"]

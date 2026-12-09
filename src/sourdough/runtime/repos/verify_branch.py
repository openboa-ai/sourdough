"""Plane 1 ephemeral ro-sandbox branch verifier for unforgeable merge gates."""

from __future__ import annotations

import hashlib
import json
import pathlib
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal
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
_ORACLE_PREFIXES = (".sourdough/oracles/", "/repo/.sourdough/oracles/")
_ORACLE_UNLINK_BOOTSTRAP = (
    "import builtins, shutil, sys; "
    "p, root, virt = sys.argv[1], sys.argv[2], sys.argv[3]; "
    "src = open(p, encoding='utf-8').read(); "
    "shutil.rmtree(root, ignore_errors=True); "
    "sys.argv = [virt, *sys.argv[4:]]; "
    "ns = {'__name__': '__main__', '__file__': virt, '__package__': None, "
    "'__spec__': None, '__cached__': None, '__builtins__': builtins}; "
    "exec(compile(src, virt, 'exec'), ns)"
)


def _strip_leading_dot_slash(raw: str) -> str:
    clean = raw
    while clean.startswith("./"):
        clean = clean[2:]
    return clean


def _strip_oracle_prefix(arg: str) -> str | None:
    clean = _strip_leading_dot_slash(arg)
    for pref in _ORACLE_PREFIXES:
        if clean.startswith(pref):
            return clean[len(pref) :].lstrip("/")
    return None


def _oracle_cwd_rel(cwd_rel: str) -> str | None:
    """Return path relative to .sourdough/oracles when cwd_rel points inside oracles dir."""
    clean = _strip_leading_dot_slash(cwd_rel.strip()).strip("/")
    if clean == ".sourdough/oracles":
        return ""
    if clean.startswith(".sourdough/oracles/"):
        return clean[len(".sourdough/oracles/") :].strip("/")
    return None


def _is_python_interpreter(exe: str) -> bool:
    name = pathlib.PurePosixPath(exe.replace("\\", "/")).name.lower()
    return name == "python" or name.startswith("python3")


def _resolve_oracle_script_rel(arg: str, cwd_ora_rel: str | None) -> str | None:
    direct = _strip_oracle_prefix(arg)
    if direct:
        return direct
    if cwd_ora_rel is None or not arg or arg.startswith(("/", "-")):
        return None
    clean_arg = _strip_leading_dot_slash(arg)
    joined = (
        pathlib.PurePosixPath(cwd_ora_rel, clean_arg)
        if cwd_ora_rel
        else pathlib.PurePosixPath(clean_arg)
    )
    if ".." in joined.parts:
        return None
    return joined.as_posix().lstrip("/")


def _rewrite_oracle_exec(spec: RepoCheckSpec, stage_dir: str) -> tuple[tuple[str, ...], str | None]:
    argv = spec.argv
    cwd_ora = _oracle_cwd_rel(spec.cwd_rel)
    if len(argv) >= 2 and _is_python_interpreter(argv[0]):
        rel = _resolve_oracle_script_rel(argv[1], cwd_ora)
        if rel:
            staged_script = f"{stage_dir}/{rel}"
            virt_file = f"/repo/.sourdough/oracles/{rel}"
            # Stage dir is unlinked before exec; run from /repo when cwd_rel was inside oracles.
            cwd_override = "/repo" if cwd_ora is not None else None
            return (
                argv[0],
                "-c",
                _ORACLE_UNLINK_BOOTSTRAP,
                staged_script,
                stage_dir,
                virt_file,
                *argv[2:],
            ), cwd_override
    rewritten: list[str] = []
    for arg in argv:
        rel = _strip_oracle_prefix(arg)
        rewritten.append(f"{stage_dir}/{rel}" if rel else arg)
    cwd_override = (
        (f"{stage_dir}/{cwd_ora}" if cwd_ora else stage_dir) if cwd_ora is not None else None
    )
    return tuple(rewritten), cwd_override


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

    def _exec(
        self,
        handle: SandboxHandle,
        argv: tuple[str, ...],
        *,
        cwd: str = "/tmp",
        env: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> Any:
        return self._deps.sandbox.start_exec(
            handle, ExecRequest(argv=argv, cwd=cwd, env=env or {}, timeout_seconds=timeout)
        ).wait(timeout_seconds=timeout + 5.0)

    def _stage_private_oracles(
        self,
        handle: SandboxHandle,
        *,
        cfg: RuntimeConfig,
        proxy_url: str,
        stage_dir: str,
    ) -> None:
        """Stage trusted default_branch:.sourdough/oracles/** OUTSIDE /repo and revoke token."""
        tmp_git = f"/tmp/.sd-ogit-{secrets.token_hex(8)}"
        ora_sid = self._ids.new_id("ver-ora")
        ora_tok = self._deps.tokens.mint(
            ShiftPrincipal(
                instance_id=cfg.instance_id,
                agent_id="system-verifier",
                shift_id=ora_sid,
                fencing_token=1,
                expires_at_ns=self._clock.now_ns() + _VERIFY_TOKEN_TTL_NS,
                repo_access="ro",
                agent_dir="",
            )
        )
        env = build_git_auth_env(proxy_url, ora_tok)
        try:
            self._exec(
                handle,
                (
                    "git",
                    "clone",
                    "--no-checkout",
                    "--depth",
                    "1",
                    "--branch",
                    cfg.repo.default_branch,
                    proxy_url,
                    tmp_git,
                ),
                env=env,
                timeout=30.0,
            )
            co = self._exec(
                handle,
                ("git", "-C", tmp_git, "checkout", "HEAD", "--", ".sourdough/oracles"),
                env=env,
                timeout=20.0,
            )
            if co.exit_code == 0:
                self._exec(handle, ("mv", f"{tmp_git}/.sourdough/oracles", stage_dir))
            else:
                self._exec(handle, ("mkdir", "-p", stage_dir), timeout=10.0)
            self._exec(handle, ("chmod", "-R", "700", stage_dir), timeout=10.0)
        finally:
            self._deps.tokens.revoke_shift(ora_sid)
            self._exec(handle, ("rm", "-rf", tmp_git), timeout=10.0)

    def _run_spec(
        self,
        handle: SandboxHandle,
        spec: RepoCheckSpec,
        *,
        argv_override: tuple[str, ...] | None = None,
        cwd_override: str | None = None,
    ) -> BranchCheckOutcome:
        cwd = cwd_override or (
            "/repo" if spec.cwd_rel in {"", "."} else f"/repo/{spec.cwd_rel.strip('/')}"
        )
        res = self._deps.sandbox.start_exec(
            handle,
            ExecRequest(
                argv=argv_override or spec.argv, cwd=cwd, timeout_seconds=spec.timeout_seconds
            ),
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
            exit_code=0 if (spec.oracle and passed) else (1 if spec.oracle else res.exit_code),
            timed_out=res.timed_out,
            duration_ms=res.duration_ms,
            output_tail=tail,
        )

    def _run_oracle_spec(
        self,
        handle: SandboxHandle,
        spec: RepoCheckSpec,
        *,
        cfg: RuntimeConfig,
        proxy_url: str,
    ) -> BranchCheckOutcome:
        stage_dir = f"/tmp/.sd-ora-{secrets.token_hex(8)}"
        self._stage_private_oracles(handle, cfg=cfg, proxy_url=proxy_url, stage_dir=stage_dir)
        try:
            argv, cwd_override = _rewrite_oracle_exec(spec, stage_dir)
            return self._run_spec(handle, spec, argv_override=argv, cwd_override=cwd_override)
        finally:
            self._deps.sandbox.start_exec(
                handle,
                ExecRequest(argv=("rm", "-rf", stage_dir), cwd="/tmp", timeout_seconds=10.0),
            ).wait(timeout_seconds=15.0)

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
                agent_id="system-verifier-public",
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
            sync_repo_in_sandbox(
                self._deps.sandbox, handle, mount, shift_token=token, exclude_oracles=True
            )
            co = self._deps.sandbox.start_exec(
                handle,
                ExecRequest(
                    argv=("git", "-C", "/repo", "checkout", "--detach", commit_sha),
                    cwd="/repo",
                    timeout_seconds=30.0,
                ),
            ).wait(timeout_seconds=35.0)
            self._deps.tokens.revoke_shift(verify_id)
            if co.exit_code != 0:
                detail = co.stderr.decode("utf-8", errors="replace").strip()[-400:]
                return BranchVerificationReport(
                    branch=branch,
                    commit_sha=commit_sha,
                    passed=False,
                    checks=(),
                    summary=f"Failed to check out commit {commit_sha[:12]} in ro sandbox: {detail}",
                )
            # Never leave .sourdough/oracles inside /repo for candidate or public check code.
            self._deps.sandbox.start_exec(
                handle,
                ExecRequest(
                    argv=("rm", "-rf", "/repo/.sourdough/oracles"),
                    cwd="/repo",
                    timeout_seconds=10.0,
                ),
            ).wait(timeout_seconds=15.0)
            by_idx: dict[int, BranchCheckOutcome] = {}
            for idx, spec in enumerate(selected):
                if not spec.oracle:
                    by_idx[idx] = self._run_spec(handle, spec)
            if any(spec.oracle for spec in selected):
                # Strip /repo/.git before oracle runs so candidate code cannot inspect git.
                self._deps.sandbox.start_exec(
                    handle,
                    ExecRequest(
                        argv=("rm", "-rf", "/repo/.git"), cwd="/repo", timeout_seconds=10.0
                    ),
                ).wait(timeout_seconds=15.0)
                for idx, spec in enumerate(selected):
                    if spec.oracle:
                        by_idx[idx] = self._run_oracle_spec(
                            handle, spec, cfg=cfg, proxy_url=proxy_url
                        )
            outcomes = tuple(by_idx[i] for i in range(len(selected)))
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

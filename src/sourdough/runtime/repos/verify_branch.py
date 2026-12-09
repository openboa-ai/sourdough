"""Plane 1 ephemeral ro-sandbox branch verifier for unforgeable merge gates."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

from sourdough.foundation.checks_config import (
    RepoCheckSpec,
    cluster_oracle_diagnostics,
    matches_check_paths,
    parse_checks_manifest,
    parse_isolated_python_oracle_argv,
)
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.repos import BranchCheckOutcome, BranchVerificationReport
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ExecResult,
    NetworkEndpointRule,
    RepoMountSpec,
    SandboxHandle,
    SandboxPolicy,
    SandboxResourceLimits,
    SandboxRuntime,
    SandboxSpec,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import ValidationFailedError
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry
from sourdough.runtime.repos.git_sync import build_git_auth_env, sync_repo_in_sandbox

_MAX_OUTPUT_TAIL_CHARS = 1500
_VERIFY_TOKEN_TTL_NS = 300 * 1_000_000_000
_ORACLE_READER = (
    "import builtins,importlib.machinery,marshal,os,sys\n"
    "def _load():\n"
    " data=sys.stdin.buffer.read()\n"
    " try:\n"
    "  os.waitpid(-1,0)\n"
    " except ChildProcessError:\n"
    "  pass\n"
    " try:\n"
    "  import ctypes\n"
    "  ctypes.CDLL(None).prctl(4,0,0,0,0)\n"
    " except Exception:\n"
    "  pass\n"
    " base=sys.argv[0].split('/.sourdough/oracles/',1)[0]"
    " if '/.sourdough/oracles/' in sys.argv[0] else os.getcwd()\n"
    " repo=os.path.realpath(base)\n"
    " ora_dir=os.path.join(repo,'.sourdough','oracles')\n"
    " def _in_repo(p):\n"
    "  if not isinstance(p,str) or not p or p.startswith('<'): return False\n"
    "  if not os.path.isabs(p) and not os.path.exists(p): return False\n"
    "  rp=os.path.realpath(p)\n"
    "  if rp==ora_dir or rp.startswith(ora_dir+os.sep): return False\n"
    "  return rp==repo or rp.startswith(repo+os.sep)\n"
    " class _Guard:\n"
    "  def find_spec(self,name,path=None,target=None):\n"
    "   for b in (path or sys.path):\n"
    "    if isinstance(b,str) and _in_repo(b):\n"
    "     if importlib.machinery.PathFinder.find_spec(name,[b],target) is not None:\n"
    "      raise ImportError('Oracles must invoke candidate code via subprocess, not import.')\n"
    "   return None\n"
    " sys.meta_path.insert(0,_Guard())\n"
    " def _hook(ev,args):\n"
    "  if ev in ('compile','import') and len(args)>=2 and _in_repo(args[1]):\n"
    "   raise PermissionError('Blocked in-process candidate code load inside oracle.')\n"
    "  if ev=='ctypes.dlopen' and args and _in_repo(args[0]):\n"
    "   raise PermissionError('Blocked native candidate dlopen inside oracle.')\n"
    " sys.addaudithook(_hook)\n"
    " return marshal.loads(data)\n"
    "sys.argv=[sys.argv[1],*sys.argv[2:]]\n"
    "exec((_load,globals().pop('_load'))[0](),"
    "{'__name__':'__main__','__file__':sys.argv[0],'__package__':None,"
    "'__spec__':None,'__cached__':None,'__builtins__':builtins})\n"
)
_ORACLE_LAUNCHER = (
    "import marshal,os,shutil,sys\n"
    f"_R={_ORACLE_READER!r}\n"
    "p,root,py,virt,nf=sys.argv[1],sys.argv[2],sys.argv[3],sys.argv[4],int(sys.argv[5])\n"
    "flags,rest=sys.argv[6:6+nf],sys.argv[6+nf:]\n"
    "with open(p,encoding='utf-8') as fh:\n"
    " src=fh.read()\n"
    "shutil.rmtree(root,ignore_errors=True)\n"
    "payload=marshal.dumps(compile(src,virt,'exec'))\n"
    "del src\n"
    "r,w=os.pipe()\n"
    "if os.fork()==0:\n"
    " os.close(r)\n"
    " v=memoryview(payload)\n"
    " while v:\n"
    "  v=v[os.write(w,v):]\n"
    " os.close(w)\n"
    " os._exit(0)\n"
    "os.close(w)\n"
    "os.dup2(r,0)\n"
    "os.close(r)\n"
    "os.execvp(py,[py,'-I',*flags,'-c',_R,virt,*rest])\n"
)


def _rewrite_oracle_exec(spec: RepoCheckSpec, stage_dir: str) -> tuple[tuple[str, ...], str | None]:
    """Rewrite oracle spec to -I -S execvp-isolated launcher; fail closed on unsupported forms."""
    cmd = parse_isolated_python_oracle_argv(spec.argv, spec.cwd_rel)
    if cmd is None:
        raise ValidationFailedError(
            f"Refusing unisolated oracle command for check '{spec.name}'; "
            "oracles must invoke a Python script under '.sourdough/oracles/'."
        )
    staged_script = f"{stage_dir}/{cmd.script_rel}"
    virt_file = f"/repo/.sourdough/oracles/{cmd.script_rel}"
    cwd_override = "/repo" if cmd.cwd_in_oracles else None
    return (
        cmd.interpreter,
        "-I",
        "-S",
        "-c",
        _ORACLE_LAUNCHER,
        staged_script,
        stage_dir,
        cmd.interpreter,
        virt_file,
        str(len(cmd.py_flags)),
        *cmd.py_flags,
        *cmd.script_args,
    ), cwd_override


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


@dataclass(frozen=True, slots=True)
class _CandidateSandboxSpec:
    cfg: RuntimeConfig
    policy: SandboxPolicy
    proxy_url: str
    branch: str
    commit_sha: str
    strip_git: bool = False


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
    ) -> ExecResult:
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
                allow_oracle_access=True,
            )
        )
        env = build_git_auth_env(proxy_url, ora_tok)
        try:
            clone_cmd = (
                "git",
                "clone",
                "--no-checkout",
                "--depth",
                "1",
                "--branch",
                cfg.repo.default_branch,
                proxy_url,
                tmp_git,
            )
            self._exec(handle, clone_cmd, env=env, timeout=30.0)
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
            self._exec(handle, ("rm", "-rf", stage_dir), timeout=10.0)

    def _acquire_candidate_sandbox(
        self,
        spec: _CandidateSandboxSpec,
    ) -> tuple[SandboxHandle | None, str | None]:
        verify_id = self._ids.new_id("ver")
        token = self._deps.tokens.mint(
            ShiftPrincipal(
                instance_id=spec.cfg.instance_id,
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
                instance_id=spec.cfg.instance_id,
                agent_id="system-verifier",
                image=spec.cfg.sandbox.image,
                policy=spec.policy,
                policy_sha=_policy_sha(spec.policy),
                request_id=verify_id,
                ephemeral=True,
                labels={"sourdough.purpose": "plane1_branch_verify"},
            )
        )
        try:
            mount = RepoMountSpec("/repo", "", spec.proxy_url, branch=spec.branch, access="ro")
            sync_repo_in_sandbox(
                self._deps.sandbox, handle, mount, shift_token=token, exclude_oracles=True
            )
            co = self._exec(
                handle,
                ("git", "-C", "/repo", "checkout", "--detach", spec.commit_sha),
                cwd="/repo",
                timeout=30.0,
            )
            if co.exit_code != 0:
                detail = co.stderr.decode("utf-8", errors="replace").strip()[-400:]
                self._deps.sandbox.release(handle, destroy=True)
                return (
                    None,
                    f"Failed to check out commit {spec.commit_sha[:12]} in ro sandbox: {detail}",
                )
            self._exec(handle, ("rm", "-rf", "/repo/.sourdough/oracles"), cwd="/repo", timeout=10.0)
            if spec.strip_git:
                self._exec(handle, ("rm", "-rf", "/repo/.git"), cwd="/repo", timeout=10.0)
        except Exception:
            self._deps.sandbox.release(handle, destroy=True)
            raise
        else:
            return handle, None
        finally:
            self._deps.tokens.revoke_shift(verify_id)

    def verify_branch(
        self,
        *,
        branch: str,
        commit_sha: str,
        checks_manifest_raw: bytes,
        changed_files: Sequence[str],
    ) -> BranchVerificationReport:
        """Checkout commit_sha ro inside ephemeral sandbox(es) and run trusted checks."""
        manifest = parse_checks_manifest(checks_manifest_raw)
        selected = [c for c in manifest.checks if matches_check_paths(c.paths_glob, changed_files)]
        if not selected:
            return BranchVerificationReport(
                branch=branch,
                commit_sha=commit_sha,
                passed=True,
                checks=(),
                summary="No matching checks declared in checks.json.",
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
        by_idx: dict[int, BranchCheckOutcome] = {}
        public_specs = [(i, s) for i, s in enumerate(selected) if not s.oracle]
        oracle_specs = [(i, s) for i, s in enumerate(selected) if s.oracle]
        if public_specs:
            handle, err_msg = self._acquire_candidate_sandbox(
                _CandidateSandboxSpec(
                    cfg=cfg,
                    policy=policy,
                    proxy_url=proxy_url,
                    branch=branch,
                    commit_sha=commit_sha,
                )
            )
            if handle is None:
                return BranchVerificationReport(
                    branch=branch,
                    commit_sha=commit_sha,
                    passed=False,
                    checks=(),
                    summary=err_msg or "failed",
                )
            try:
                for idx, spec in public_specs:
                    by_idx[idx] = self._run_spec(handle, spec)
            finally:
                self._deps.sandbox.release(handle, destroy=True)
        for idx, spec in oracle_specs:
            # Fresh sandbox per oracle prevents surviving processes from inspecting stage_dir.
            handle, err_msg = self._acquire_candidate_sandbox(
                _CandidateSandboxSpec(
                    cfg=cfg,
                    policy=policy,
                    proxy_url=proxy_url,
                    branch=branch,
                    commit_sha=commit_sha,
                    strip_git=True,
                )
            )
            if handle is None:
                return BranchVerificationReport(
                    branch=branch,
                    commit_sha=commit_sha,
                    passed=False,
                    checks=(),
                    summary=err_msg or "failed",
                )
            try:
                by_idx[idx] = self._run_oracle_spec(handle, spec, cfg=cfg, proxy_url=proxy_url)
            finally:
                self._deps.sandbox.release(handle, destroy=True)
        outcomes = tuple(by_idx[i] for i in range(len(selected)))
        passed_cnt = sum(1 for o in outcomes if o.passed)
        return BranchVerificationReport(
            branch=branch,
            commit_sha=commit_sha,
            passed=all(o.passed for o in outcomes),
            checks=outcomes,
            summary=f"Plane 1 verification {passed_cnt}/{len(outcomes)} checks passed.",
        )


__all__ = ["BranchVerifierDeps", "SandboxBranchVerifier"]

"""Deterministic `$0` scripted harness driver for CI, E2E, and contract verification."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import httpx

from sourdough.domain.policy import normalize_repo_path
from sourdough.domain.types import CostBasis, TokenUsage, WorkerRunResult
from sourdough.platform.git_cli import _clean_git_env
from sourdough.platform.git_http import build_worker_git_env
from sourdough.platform.harnesses.registry import HarnessInvocation

if TYPE_CHECKING:
    import pathlib

    from sourdough.domain.types import GuestPaths, WorkerRunSpec
    from sourdough.platform.harnesses.usage import UsageAccumulator


class ScriptedHarnessDriver:
    """In-process `$0` deterministic driver executing workspace edits and live `/mcp` calls."""

    @property
    def driver_id(self) -> str:
        """Return `scripted`."""
        return "scripted"

    @property
    def default_provider(self) -> str | None:
        """Return None (`scripted` consumes `$0` LLM budget)."""
        return None

    def prepare_invocation(
        self,
        spec: WorkerRunSpec,
        guest_paths: GuestPaths,
    ) -> HarnessInvocation:
        """Return sentinel invocation (handled directly in-process by `execute_scripted_run`)."""
        _ = (spec, guest_paths)
        return HarnessInvocation(command=("scripted",))

    def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
        """No-op for in-process scripted execution."""
        _ = (line, acc)


def _apply_file_edits(base_dir: pathlib.Path, edits: object) -> None:
    if not isinstance(edits, dict):
        return
    for raw_rel, content in edits.items():
        if not isinstance(raw_rel, str):
            continue
        rel = normalize_repo_path(raw_rel)
        target = base_dir / rel
        if content is None:
            target.unlink(missing_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")


async def _run_mcp_calls(
    spec: WorkerRunSpec,
    calls: object,
    log_lines: list[str],
) -> None:
    if not isinstance(calls, list):
        return
    mcp_url = f"{spec.worker_plane_url.rstrip('/')}/mcp"
    headers = {
        "Authorization": f"Bearer {spec.mcp_token}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        for idx, entry in enumerate(calls, start=1):
            if not isinstance(entry, dict):
                continue
            tool_name = str(entry.get("tool", ""))
            tool_args = entry.get("arguments", {})
            rpc_body = {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": tool_args},
            }
            resp = await client.post(mcp_url, json=rpc_body, headers=headers)
            log_lines.append(
                json.dumps(
                    {
                        "event": "scripted_mcp_call",
                        "tool": tool_name,
                        "status": resp.status_code,
                        "body": resp.text[:400],
                    }
                )
            )


async def _run_scripted_git_push(spec: WorkerRunSpec, cfg: object, log_lines: list[str]) -> None:
    if not cfg:
        return
    opts = cfg if isinstance(cfg, dict) else {}
    target = (
        spec.company_clone_dir
        if opts.get("workspace") == "company" and spec.company_clone_dir is not None
        else spec.work_dir
    )
    base_env = _clean_git_env(())
    git_cfg = dict(build_worker_git_env(spec.worker_plane_url, spec.mcp_token))
    base_cnt = int(base_env.get("GIT_CONFIG_COUNT", "0"))
    extra_cnt = int(git_cfg.get("GIT_CONFIG_COUNT", "0"))
    env = {**base_env, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": str(base_cnt + extra_cnt)}
    for idx in range(extra_cnt):
        env[f"GIT_CONFIG_KEY_{base_cnt + idx}"] = git_cfg[f"GIT_CONFIG_KEY_{idx}"]
        env[f"GIT_CONFIG_VALUE_{base_cnt + idx}"] = git_cfg[f"GIT_CONFIG_VALUE_{idx}"]
    cmds = (
        ("add", "-A"),
        ("commit", "-m", str(opts.get("message", "scripted commit"))),
        ("push", "origin", f"HEAD:refs/heads/{opts.get('branch', 'main')}"),
    )
    for cmd in cmds:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *cmd,
            cwd=str(target),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        txt = (out_b + err_b).decode("utf-8", errors="replace")[:400]
        log_lines.append(
            json.dumps({"event": "scripted_git", "cmd": cmd[0], "rc": proc.returncode, "out": txt})
        )
        if proc.returncode != 0:
            break


async def execute_scripted_run(spec: WorkerRunSpec) -> WorkerRunResult:
    """Execute deterministic scripted steps (`sleep_seconds`, `edits`, `git_push`, `mcp_calls`)."""
    payload: dict[str, object] = dict(spec.scripted_payload)
    if not payload:
        try:
            parsed = json.loads(spec.prompt)
            if isinstance(parsed, dict) and parsed.get("scripted") is True:
                payload = parsed
        except json.JSONDecodeError:
            pass
    log_lines: list[str] = []
    sleep_sec = payload.get("sleep_seconds")
    if isinstance(sleep_sec, (int, float)) and sleep_sec > 0:
        await asyncio.sleep(float(sleep_sec))

    if spec.writable:
        _apply_file_edits(spec.work_dir, payload.get("edits"))
        if spec.company_clone_dir is not None:
            _apply_file_edits(spec.company_clone_dir, payload.get("company_edits"))
        await _run_scripted_git_push(spec, payload.get("git_push"), log_lines)

    await _run_mcp_calls(spec, payload.get("mcp_calls"), log_lines)

    spec.log_path.parent.mkdir(parents=True, exist_ok=True)
    spec.log_path.write_text("\n".join(log_lines) + ("\n" if log_lines else ""), encoding="utf-8")

    raw_exit = payload.get("exit_code", 0)
    exit_code = int(raw_exit) if isinstance(raw_exit, int) else 0
    raw_in = payload.get("input_tokens", 0)
    raw_out = payload.get("output_tokens", 0)
    usage = TokenUsage(
        input_tokens=int(raw_in) if isinstance(raw_in, int) else 0,
        output_tokens=int(raw_out) if isinstance(raw_out, int) else 0,
    )
    summary_raw = payload.get("summary")
    summary = str(summary_raw) if summary_raw is not None else "Scripted run completed."
    raw_cost = payload.get("cost_micros", 0)
    cost_micros = int(raw_cost) if isinstance(raw_cost, int) else None
    basis_raw = payload.get("cost_basis", "harness_reported")
    basis: CostBasis = (
        basis_raw
        if basis_raw
        in {"exact_proxy", "partial_proxy", "harness_reported", "unpriced_tokens", "unknown_killed"}
        else "harness_reported"
    )
    return WorkerRunResult(
        exit_code=exit_code,
        usage=usage,
        cost_micros=cost_micros,
        cost_basis=basis,
        summary=summary,
        sandbox_id=f"scripted-{spec.run_id[-12:]}",
    )

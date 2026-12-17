"""Ephemeral Quint ITF trace loader and shared live-runtime helpers for MBT harnesses."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
from typing import TYPE_CHECKING, cast

from scripts.verify_formal import TRACES_ENV_VAR, get_target, trace_slot_names

from sourdough.company.events import EventBroker
from sourdough.company.runtime import ActiveRunContext, CompanyRuntime
from sourdough.company.workspaces import get_workspace_by_slug
from sourdough.domain.clock import FakeClock, format_utc
from sourdough.domain.ids import new_ephemeral_token, new_id
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress.llm_proxy import LlmBudgetProxy
from sourdough.platform.egress.ssrf import SsrfPolicy
from sourdough.platform.git_cli import clone_standalone, resolve_ref_sha
from sourdough.platform.harnesses.runner import HarnessWorker, build_default_registry
from sourdough.platform.sandbox.host_os import HostOsSandboxProvider
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber

if TYPE_CHECKING:
    from sourdough.domain.types import WorkMode


def decode_itf(value: object) -> object:
    """Recursively decode Quint Apalache ITF JSON values into plain Python types."""
    if isinstance(value, dict):
        if set(value.keys()) == {"#bigint"}:
            return int(str(value["#bigint"]))
        if set(value.keys()) == {"#set"}:
            raw_items = value["#set"]
            assert isinstance(raw_items, list)
            return frozenset(decode_itf(item) for item in raw_items)
        if set(value.keys()) == {"#tup"}:
            raw_tup = value["#tup"]
            assert isinstance(raw_tup, list)
            return tuple(decode_itf(item) for item in raw_tup)
        if set(value.keys()) == {"#map"}:
            pairs = value["#map"]
            assert isinstance(pairs, list)
            return {decode_itf(pair[0]): decode_itf(pair[1]) for pair in pairs}
        if set(value.keys()) == {"tag", "value"} and isinstance(value["tag"], str):
            val = value["value"]
            if isinstance(val, dict) and val == {"#tup": []}:
                return value["tag"]
            return (value["tag"], decode_itf(val))
        return {str(k): decode_itf(v) for k, v in value.items()}
    if isinstance(value, list):
        return [decode_itf(item) for item in value]
    return value


def get_traces_dir() -> pathlib.Path:
    """Return ephemeral traces directory exported by `scripts/verify_formal.py` (never skip)."""
    raw = os.environ.get(TRACES_ENV_VAR, "").strip()
    assert raw, f"{TRACES_ENV_VAR} must be set by scripts/verify_formal.py (no static fixtures)."
    path = pathlib.Path(raw)
    assert path.is_dir(), f"Exported traces directory not found: {path}"
    return path


def load_trace_states(target_name: str, slot: str) -> list[dict[str, object]]:
    """Load and decode all `st` states from `<target_name>_<slot>.itf.json`."""
    trace_path = get_traces_dir() / f"{target_name}_{slot}.itf.json"
    assert trace_path.is_file(), f"Missing exported ITF trace: {trace_path}"
    raw = json.loads(trace_path.read_text(encoding="utf-8"))
    states = raw.get("states")
    assert isinstance(states, list)
    assert len(states) >= 1
    out: list[dict[str, object]] = []
    for entry in states:
        st = decode_itf(entry["st"])
        assert isinstance(st, dict)
        out.append(cast("dict[str, object]", st))
    return out


def verify_target_slots_present(target_name: str) -> None:
    """Assert every expected random + milestone ITF trace file exists for `target_name`."""
    target = get_target(target_name)
    tdir = get_traces_dir()
    for slot in trace_slot_names(target):
        p = tdir / f"{target_name}_{slot}.itf.json"
        assert p.is_file(), f"Missing trace slot {slot} at {p}"


def as_str_map(val: object) -> dict[str, str]:
    """Narrow decoded ITF map[str, str]."""
    assert isinstance(val, dict)
    return {str(k): str(v) for k, v in val.items()}


def as_int_map(val: object) -> dict[str, int]:
    """Narrow decoded ITF map[str, int]."""
    assert isinstance(val, dict)
    return {str(k): int(v) for k, v in val.items()}


def as_bool_map(val: object) -> dict[str, bool]:
    """Narrow decoded ITF map[str, bool]."""
    assert isinstance(val, dict)
    return {str(k): bool(v) for k, v in val.items()}


def as_str_set(val: object) -> frozenset[str]:
    """Narrow decoded ITF Set[str]."""
    assert isinstance(val, (set, frozenset))
    return frozenset(str(x) for x in val)


def as_int_set(val: object) -> frozenset[int]:
    """Narrow decoded ITF Set[int]."""
    assert isinstance(val, (set, frozenset))
    return frozenset(int(x) for x in val)


def make_mbt_runtime(
    tmp_path: pathlib.Path,
    *,
    start_dt: dt.datetime | None = None,
    allow_loopback: bool = False,
) -> tuple[CompanyRuntime, FakeClock]:
    """Construct a real SQLite WAL + Git + SecretStore + SandboxProvider runtime for MBT."""
    cdir = tmp_path / "mbt_node"
    cdir.mkdir(parents=True, exist_ok=True)
    clk = FakeClock(start_dt or dt.datetime(2026, 6, 15, 10, 0, 0, tzinfo=dt.UTC))
    db = CompanyDatabase(cdir)
    scrubber = SecretScrubber()
    secrets = LocalAesGcmSecretStore(cdir)
    ssrf = SsrfPolicy(
        is_production=not allow_loopback,
        allow_dev_loopback=allow_loopback,
        allow_private_hosts=allow_loopback,
    )
    sandbox = HostOsSandboxProvider(company_dir=cdir, is_production=False)
    llm_proxy = LlmBudgetProxy(ssrf_policy=ssrf, scrubber=scrubber)
    worker = HarnessWorker(
        sandbox=sandbox,
        scrubber=scrubber,
        registry=build_default_registry(),
        llm_proxy=llm_proxy,
    )
    rt = CompanyRuntime(
        company_dir=cdir,
        db=db,
        clock=clk,
        secret_store=secrets,
        scrubber=scrubber,
        sandbox=sandbox,
        worker=worker,
        llm_proxy=llm_proxy,
        ssrf_policy=ssrf,
        events=EventBroker(),
    )
    return rt, clk


def init_attached_git_repo(repo_dir: pathlib.Path) -> None:
    """Create a real non-bare external Git repo with one initial commit on `main`."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Founder"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "founder@sourdough.local"],
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("# Attached Repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True
    )


async def bind_running_run_ctx(
    rt: CompanyRuntime,
    *,
    work_id: str,
    agent_id: str,
    agent_slug: str,
    workspace_slug: str = "company",
    mode: WorkMode = "execute",
) -> ActiveRunContext:
    """Transition `work` to `running`, insert a real `runs` row, and clone workspace(s)."""
    ws = get_workspace_by_slug(rt, workspace_slug)
    company_ws = get_workspace_by_slug(rt, "company")
    run_id = new_id("run")
    now = rt.now_iso()
    lease = format_utc(rt.clock.now() + dt.timedelta(minutes=5))
    with rt.db.write_tx() as tx:
        tx.execute(
            "UPDATE runs SET status = 'completed', finished_at = ? "
            "WHERE work_id = ? AND status = 'running'",
            (now, work_id),
        )
        tx.execute(
            """
            UPDATE work
            SET status = 'running', agent_id = ?, lease_until = ?, updated_at = ?
            WHERE work_id = ?
            """,
            (agent_id, lease, now, work_id),
        )
        tx.execute(
            """
            INSERT INTO runs
              (run_id, work_id, agent_id, mode, harness, model, status,
               trace_id, cost_basis, started_at)
            VALUES (?, ?, ?, ?, 'scripted', 'scripted-v1', 'running', ?, 'exact_proxy', ?)
            """,
            (run_id, work_id, agent_id, mode, "0" * 32, now),
        )
    base_sha = await resolve_ref_sha(pathlib.Path(ws.root_path), f"refs/heads/{ws.default_branch}")
    work_clone = rt.clones_dir / f"{run_id}_work"
    await clone_standalone(pathlib.Path(ws.root_path), work_clone, commit_sha=base_sha)
    company_clone: pathlib.Path | None = None
    company_base_sha: str | None = None
    if ws.slug != "company":
        company_base_sha = await resolve_ref_sha(
            pathlib.Path(company_ws.root_path), "refs/heads/main"
        )
        company_clone = rt.clones_dir / f"{run_id}_company"
        await clone_standalone(
            pathlib.Path(company_ws.root_path), company_clone, commit_sha=company_base_sha
        )
    ctx = ActiveRunContext(
        token=new_ephemeral_token(),
        run_id=run_id,
        work_id=work_id,
        agent_id=agent_id,
        agent_slug=agent_slug,
        workspace_id=ws.workspace_id,
        workspace_slug=ws.slug,
        mode=mode,
        base_sha=base_sha,
        work_clone_dir=work_clone,
        company_clone_dir=company_clone,
        trace_id="0" * 32,
        company_base_sha=company_base_sha,
    )
    rt.mcp_tokens.register(ctx)
    return ctx

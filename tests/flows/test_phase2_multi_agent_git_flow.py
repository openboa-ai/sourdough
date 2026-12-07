"""Phase 2 Multi-Agent Git Smart HTTP collaboration, 403 isolation & Tier 3 SoD merge flow."""

from __future__ import annotations

import asyncio
import pathlib
import socket
import subprocess
import threading
import time

import httpx
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company.admin import (
    BootstrapDeps,
    BootstrapRequest,
    load_template_bundle,
    run_bootstrap,
)
from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.state_models import ShiftRecord
from sourdough.runtime.events import SqlEventTransport
from sourdough.server import ControlPlaneRuntime, build_control_plane

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FOUNDING_TEMPLATE = REPO_ROOT / "templates" / "founding"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _git(
    args: list[str], *, cwd: pathlib.Path, token: str = ""
) -> subprocess.CompletedProcess[bytes]:
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "GIT_TERMINAL_PROMPT": "0"}
    if token:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
        env["GIT_CONFIG_VALUE_0"] = f"Authorization: Bearer {token}"
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, check=False)


def _boot_runtime(tmp_path: pathlib.Path) -> tuple[ControlPlaneRuntime, str, str]:
    rt = build_control_plane(
        tmp_path / "inst", sandbox_override=FakeSandboxRuntime(tmp_path / "sbx")
    )
    team_spec, repo_files = load_template_bundle(FOUNDING_TEMPLATE)
    asyncio.run(
        run_bootstrap(
            BootstrapDeps(
                state=rt.state,
                repo=rt.repo,
                policies=rt.policies,
                agents=rt.agents,
                work_board=rt.work_board,
                timers=rt.timer_scheduler,
                audit=rt.audit,
            ),
            BootstrapRequest(template_spec=team_spec, repo_files=repo_files),
        )
    )
    with rt.state.begin_write() as uow:
        uow.scheduler.insert_shift(ShiftRecord("sh-ceo", "ceo", 1, "{}", "running", 10))
        uow.scheduler.insert_shift(ShiftRecord("sh-fin", "finance", 1, "{}", "running", 10))
        uow.commit()
    ceo_tok = rt.tokens.mint(
        ShiftPrincipal(
            "sourdough-main", "ceo", "sh-ceo", 1, expires_at_ns=10**19, agent_dir="agents/ceo"
        )
    )
    fin_tok = rt.tokens.mint(
        ShiftPrincipal(
            "sourdough-main",
            "finance",
            "sh-fin",
            1,
            expires_at_ns=10**19,
            agent_dir="agents/finance",
        )
    )
    return rt, ceo_tok, fin_tok


def _start_live_dual_server(
    rt: ControlPlaneRuntime, proxy_port: int, admin_port: int
) -> threading.Thread:
    rt.server._sandbox_server.config.host = "127.0.0.1"
    rt.server._sandbox_server.config.port = proxy_port
    rt.server._admin_server.config.host = "127.0.0.1"
    rt.server._admin_server.config.port = admin_port
    loop = asyncio.new_event_loop()

    def _run() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(rt.server.serve())

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{admin_port}/healthz", timeout=0.5).status_code == 200:
                return thread
        except httpx.HTTPError:
            time.sleep(0.05)
    raise RuntimeError("DualListenerServer failed to start in time.")


def _assert_publish_sod(proxy_port: int, ceo_tok: str, fin_tok: str, branch: str) -> None:
    url = f"http://127.0.0.1:{proxy_port}/v1/actions/call"
    ceo_hdr = {"Authorization": f"Bearer {ceo_tok}"}
    fin_hdr = {"Authorization": f"Bearer {fin_tok}"}

    prop = httpx.post(
        url,
        headers=ceo_hdr,
        json={
            "action": "company.publish",
            "args": {"mode": "propose", "branch": branch},
        },
    )
    assert prop.status_code == 200 and prop.json()["data"]["status"] == "proposed"

    self_merge = httpx.post(
        url,
        headers=ceo_hdr,
        json={
            "action": "company.publish",
            "args": {"mode": "merge", "branch": branch},
        },
    )
    assert self_merge.status_code == 403

    peer_merge = httpx.post(
        url,
        headers=fin_hdr,
        json={
            "action": "company.publish",
            "args": {"mode": "merge", "branch": branch},
        },
    )
    assert peer_merge.status_code == 200 and peer_merge.json()["data"]["status"] == "merged"


def _assert_board_only_charter_merge(
    wt: pathlib.Path,
    proxy_port: int,
    admin_port: int,
    ceo_tok: str,
    fin_tok: str,
) -> None:
    """Verify Board-only default protected CHARTER.md blocks peer merge and allows Board merge."""
    assert _git(["checkout", "main"], cwd=wt).returncode == 0
    assert _git(["pull", "--rebase", "origin", "main"], cwd=wt, token=ceo_tok).returncode == 0
    (wt / "CHARTER.md").write_text("# Updated Charter v2\n", encoding="utf-8")
    assert _git(["add", "CHARTER.md"], cwd=wt).returncode == 0
    assert _git(["commit", "-m", "feat(charter): propose v2"], cwd=wt).returncode == 0
    assert _git(["checkout", "-b", "work/ceo/charter-v2"], cwd=wt).returncode == 0
    assert _git(["push", "origin", "work/ceo/charter-v2"], cwd=wt, token=ceo_tok).returncode == 0
    peer_charter = httpx.post(
        f"http://127.0.0.1:{proxy_port}/v1/actions/call",
        headers={"Authorization": f"Bearer {fin_tok}"},
        json={
            "action": "company.publish",
            "args": {"mode": "merge", "branch": "work/ceo/charter-v2"},
        },
    )
    assert peer_charter.status_code == 403
    board_charter = httpx.post(
        f"http://127.0.0.1:{admin_port}/v1/admin/actions/call",
        json={
            "action": "company.publish",
            "args": {"mode": "merge", "branch": "work/ceo/charter-v2"},
        },
    )
    assert board_charter.status_code == 200


def test_live_git_smart_http_proxy_isolation_and_tier3_peer_merge(tmp_path: pathlib.Path) -> None:
    """Live HTTP Git clone/push through :8000 proving 403 isolation & Tier 3 independent merge."""
    proxy_port, admin_port = _free_port(), _free_port()
    rt, ceo_tok, fin_tok = _boot_runtime(tmp_path)
    thread = _start_live_dual_server(rt, proxy_port, admin_port)
    try:
        git_url = f"http://127.0.0.1:{proxy_port}/v1/git/repo.git"
        wt = tmp_path / "ceo-wt"
        assert _git(["clone", git_url, str(wt)], cwd=tmp_path, token=ceo_tok).returncode == 0
        _git(["config", "user.name", "Executive Lead"], cwd=wt)
        _git(["config", "user.email", "ceo@sourdough.local"], cwd=wt)

        # 1. Own personal file agents/ceo/MEMORY.md -> push to main ALLOWED!
        mem = wt / "agents" / "ceo" / "MEMORY.md"
        mem.write_text(mem.read_text() + "- Personal note persisted.\n", encoding="utf-8")
        assert _git(["add", "agents/ceo/MEMORY.md"], cwd=wt).returncode == 0
        assert _git(["commit", "-m", "docs(ceo): update personal memory"], cwd=wt).returncode == 0
        assert _git(["push", "origin", "main"], cwd=wt, token=ceo_tok).returncode == 0

        # 2. Cross-employee write to agents/finance/MEMORY.md -> REJECTED (403 pre-receive)!
        sib = wt / "agents" / "finance" / "MEMORY.md"
        sib.write_text(sib.read_text() + "- Intrusion\n", encoding="utf-8")
        assert _git(["add", "agents/finance/MEMORY.md"], cwd=wt).returncode == 0
        assert _git(["commit", "-m", "bad: sibling tamper"], cwd=wt).returncode == 0
        denied_sib = _git(["push", "origin", "main"], cwd=wt, token=ceo_tok)
        assert denied_sib.returncode != 0 and b"403" in denied_sib.stderr
        assert _git(["reset", "--hard", "HEAD~1"], cwd=wt).returncode == 0

        # 3. Tier 3 AGENTS.md direct push -> REJECTED; branch work/ceo/agents-v2 -> ALLOWED!
        (wt / "AGENTS.md").write_text("# Updated Shared Rules v2\n", encoding="utf-8")
        assert _git(["add", "AGENTS.md"], cwd=wt).returncode == 0
        assert _git(["commit", "-m", "feat(agents): propose v2"], cwd=wt).returncode == 0
        assert _git(["push", "origin", "main"], cwd=wt, token=ceo_tok).returncode != 0
        assert _git(["checkout", "-b", "work/ceo/agents-v2"], cwd=wt).returncode == 0
        assert _git(["push", "origin", "work/ceo/agents-v2"], cwd=wt, token=ceo_tok).returncode == 0

        # 4. company.publish: propose OK, ceo self-merge DENIED (403), finance peer merge OK!
        _assert_publish_sod(proxy_port, ceo_tok, fin_tok, "work/ceo/agents-v2")
        assert rt.repo.read_file("AGENTS.md") == b"# Updated Shared Rules v2\n"

        # 5. Board-only default protected CHARTER.md blocks peer merge and allows Board merge!
        _assert_board_only_charter_merge(wt, proxy_port, admin_port, ceo_tok, fin_tok)
        assert rt.repo.read_file("CHARTER.md") == b"# Updated Charter v2\n"
    finally:
        rt.server.shutdown()
        thread.join(timeout=5.0)
        rt.state.close()
        if isinstance(rt.events, SqlEventTransport):
            rt.events.close()

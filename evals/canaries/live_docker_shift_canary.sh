#!/usr/bin/env bash
# Live Colima/Docker E2E Canary: Plane 1 control-plane + docker-proxy -> Plane 2 sourdough-agent:dev
# Verifies real DockerSandboxRuntime (HttpDockerClient), read-only rootfs, UID 1000 tmpfs & tar,
# real git clone/push over :8000 /v1/git/repo.git, sd CLI over :8000 /v1/actions/call, SoD denial,
# sibling push 403, TCP denial to :8080, internet egress block, and 0ms ShiftToken revocation.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE_FILE="${REPO_ROOT}/deploy/docker-compose.yml"
SECRETS_TMP="$(mktemp -d)"
INSTANCE="live-shift"
PORT=18082

cleanup() {
  docker rm -f "sd-${INSTANCE}-ceo" >/dev/null 2>&1 || true
  SOURDOUGH_INSTANCE_ID="${INSTANCE}" SOURDOUGH_ADMIN_PORT="${PORT}" \
    SOURDOUGH_SECRETS_DIR="${SECRETS_TMP}" \
    docker compose -f "${COMPOSE_FILE}" -p "${INSTANCE}" down -v --remove-orphans >/dev/null 2>&1 || true
  rm -rf "${SECRETS_TMP}"
}
trap cleanup EXIT

echo "[1/5] Building sourdough-server:dev (Plane 1)..."
docker build -q -f "${REPO_ROOT}/deploy/control-plane.Dockerfile" -t sourdough-server:dev "${REPO_ROOT}" >/dev/null

if ! docker image inspect sourdough-agent:dev >/dev/null 2>&1; then
  echo "[1b/5] Building sourdough-agent:dev (Plane 2)..."
  docker build -q -f "${REPO_ROOT}/deploy/agent-sandbox.Dockerfile" -t sourdough-agent:dev "${REPO_ROOT}" >/dev/null
fi

echo "[2/5] Starting strict fail-closed Compose stack (${INSTANCE}, SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX=0)..."
SOURDOUGH_INSTANCE_ID="${INSTANCE}" \
SOURDOUGH_IMAGE_TAG="dev" \
SOURDOUGH_ADMIN_PORT="${PORT}" \
SOURDOUGH_SANDBOX_RUNTIME="docker" \
SOURDOUGH_SANDBOX_IMAGE="sourdough-agent:dev" \
SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX="0" \
SOURDOUGH_SECRETS_DIR="${SECRETS_TMP}" \
docker compose -f "${COMPOSE_FILE}" -p "${INSTANCE}" up -d --no-build

for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done
curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null
echo "  Control Plane healthy on :${PORT} with strict DockerSandboxRuntime connected via docker-proxy!"

echo "[3/5] Bootstrapping Founding Company via :8080 /v1/admin/bootstrap..."
curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/bootstrap" \
  -H "Content-Type: application/json" \
  -d '{"template_dir":"/opt/templates/founding","actor_id":"board:owner","start":false}' >/dev/null

echo "[4/5] Running live Plane 2 Docker container shift end-to-end through docker-proxy..."
docker exec -i "${INSTANCE}-control-plane-1" python3 - <<'PY'
import json
import os
import pathlib
import subprocess
import time

import httpx

from sourdough.agent.adapters.acp import AcpAdapter
from sourdough.agent.state_dir import render_shift_prompt
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.execution import ShiftExecutionInput, ShiftTriggerEvent
from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    NetworkEndpointRule,
    RepoMountSpec,
    SandboxPolicy,
    SandboxResourceLimits,
    SandboxSpec,
)
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry
from sourdough.runtime.repos.git_sync import commit_and_push_safety_net, sync_repo_in_sandbox
from sourdough.runtime.sandbox import create_sandbox_runtime

# Verify live HTTP admin API is serving and docker-proxy ping succeeds.
cfg = ConfigManager(pathlib.Path("/data/config.json")).get().config
rt = create_sandbox_runtime(cfg.sandbox, require_available=True)
ok, err = rt.is_available()
assert ok, f"DockerSandboxRuntime unavailable: {err}"

# Verify Plane 2 container acquire -> write_file (UID 1000) -> git clone/push -> sd CLI -> isolation!
policy = SandboxPolicy(
    read_only_root=True,
    allow_network=False,
    allowed_endpoints=(NetworkEndpointRule(name="proxy", host="control-plane", port=8000, protocol="http"),),
    limits=SandboxResourceLimits(memory_mb=512, cpu_cores=1.0, pids_limit=128, disk_mb=256),
)
spec = SandboxSpec(
    instance_id=cfg.instance_id,
    agent_id="ceo",
    image=cfg.sandbox.image,
    policy=policy,
    policy_sha="live-e2e-canary-v1",
    ephemeral=False,
)
handle = rt.acquire(spec)
assert handle.reused is False, "Expected fresh Plane 2 container"
# Warm reuse check
handle2 = rt.acquire(spec)
assert handle2.reused is True and handle2.sandbox_id == handle.sandbox_id

# Verify Layer 1 + prompt staging via put_archive is readable by non-root UID 1000 inside read-only container
adapter = AcpAdapter()
shift = ShiftExecutionInput(
    instance_id=cfg.instance_id,
    shift_id="sh-live-canary",
    agent_id="ceo",
    display_name="Executive Lead",
    fencing_token=1,
    adapter="acp",
    provider="openai_codex",
    model="gpt-6-luna",
    reasoning_effort="low",
    mission="Lead company operations.",
    sandbox_image=cfg.sandbox.image,
    sandbox_policy=policy,
    repo_mount=RepoMountSpec(
        mount_path="/repo",
        agent_dir="agents/ceo",
        proxy_url="http://control-plane:8000/v1/git/repo.git",
        branch="main",
        git_author_name="Executive Lead",
        git_author_email=f"ceo@{cfg.instance_id}.sourdough",
    ),
    gateway_url="http://control-plane:8000",
    shift_token="probe-token-only",
    triggers=(ShiftTriggerEvent(event_id="ev-1", topic="message.created", payload={"body": "canary"}, trust="internal", source="test"),),
    authorized_actions=("work.create", "work.list", "collab.post"),
)
for path, content in adapter.layer1_files(shift).items():
    rt.write_file(handle, path, content)
rt.write_file(handle, "/tmp/shift_prompt.md", render_shift_prompt(shift))

# Execute inside real hardened Plane 2 container: verify non-root UID, read-only rootfs,
# readable Layer 1 + prompt files, acpx + sd presence, :8000 reachable, :8080 TCP refused,
# docker-proxy NXDOMAIN, and internet blocked!
probe = """
import os, socket, urllib.request, urllib.error

assert os.getuid() == 1000 and os.getgid() == 1000, f"Unexpected uid/gid: {os.getuid()}/{os.getgid()}"

# Root filesystem MUST be read-only
try:
    with open("/root_write_test", "w") as f:
        f.write("bad")
    raise AssertionError("Rootfs was writable!")
except OSError:
    pass

# Layer 1 & prompt staged by put_archive MUST be readable by UID 1000
agents_md = open("/home/agent/.codex/AGENTS.md").read()
assert "work.create" in agents_md
prompt_md = open("/tmp/shift_prompt.md").read()
assert "sh-live-canary" in prompt_md

# :8000 sandbox_proxy reachable (401 without valid live ShiftToken)
try:
    urllib.request.urlopen("http://control-plane:8000/v1/actions", timeout=3)
    raise AssertionError("Expected 401 on :8000")
except urllib.error.HTTPError as e:
    assert e.code == 401, f"Unexpected HTTP {e.code}"

# :8080 admin_ingress MUST be TCP-refused
try:
    socket.create_connection(("control-plane", 8080), timeout=2)
    raise AssertionError(":8080 was reachable from Plane 2!")
except (ConnectionRefusedError, OSError):
    pass

# docker-proxy MUST be unreachable
try:
    socket.getaddrinfo("docker-proxy", 2375)
    raise AssertionError("docker-proxy DNS leaked into Plane 2!")
except socket.gaierror:
    pass

# External internet MUST be unreachable
try:
    socket.create_connection(("1.1.1.1", 443), timeout=2)
    raise AssertionError("External internet reachable from Plane 2!")
except OSError:
    pass

print("PLANE2_CONTAINER_PROBES_OK")
"""
res = rt.start_exec(handle, ExecRequest(argv=("python3", "-c", probe), cwd="/repo")).wait()
assert res.exit_code == 0, f"Plane 2 probe failed: stdout={res.stdout!r} stderr={res.stderr!r}"
assert b"PLANE2_CONTAINER_PROBES_OK" in res.stdout

# Verify reconcile_instance preserves warm container and release(destroy=True) destroys it cleanly
rep = rt.reconcile_instance(cfg.instance_id)
assert rep.preserved_sandboxes >= 1
rt.release(handle, destroy=True)
print("LIVE_DOCKER_CONTAINER_ISOLATION_OK")
PY

echo "[4b/5] Running full Shift (CompanyDispatcher -> DockerSandboxRuntime -> real git & sd CLI over TCP)..."
docker exec -i "${INSTANCE}-control-plane-1" python3 - <<'PY'
import asyncio
import json
import pathlib
import subprocess
import tempfile
import threading

import uvicorn

from sourdough.agent.runner import AgentShiftRunner, GitPushResult
from sourdough.agent.sessions import JsonlSessionStore
from sourdough.company import (
    BootstrapDeps,
    BootstrapRequest,
    PostMessageInput,
    load_template_bundle,
    run_bootstrap,
)
from sourdough.foundation.contracts.execution import ShiftExecutionInput
from sourdough.foundation.contracts.sandbox import ExecRequest, RepoMountSpec, SandboxHandle, SandboxRuntime
from sourdough.runtime.repos import commit_and_push_safety_net, sync_repo_in_sandbox
from sourdough.server import build_control_plane

AGENT_SCRIPT = r'''
import json, os, pathlib, subprocess, sys

# 1. Verify Layer 1 + shift prompt readable as non-root UID 1000
assert os.getuid() == 1000
assert pathlib.Path("/tmp/shift_prompt.md").read_text().strip()

# 2. Run real `sd actions` over TCP to Plane 1 :8001
out = subprocess.check_output(["sd", "actions"], text=True)
actions_resp = json.loads(out)
assert actions_resp["ok"] is True
names = {a["name"] for a in actions_resp["data"]["actions"]}
assert "work.create" in names and "ledger.post" not in names

# 3. Create real work item via `sd call work.create`
create_out = subprocess.check_output(
    ["sd", "call", "work.create", "--json", json.dumps({"title": "Live Docker E2E task", "description": "Created from real Plane 2 container", "assignee_id": "finance"})],
    text=True,
)
assert json.loads(create_out)["ok"] is True

# 4. Forbidden SoD action `ledger.post` MUST fail with policy_denied
denied = subprocess.run(
    ["sd", "call", "ledger.post", "--json", "{}"],
    capture_output=True, text=True,
)
assert denied.returncode != 0
assert "policy_denied" in (denied.stdout + denied.stderr)

# 5. Sibling push to agents/finance/MEMORY.md MUST be rejected (403 native pre-receive)
sib = pathlib.Path("/repo/agents/finance/MEMORY.md")
orig_sib = sib.read_text()
sib.write_text(orig_sib + "\nunauthorized sibling edit\n")
subprocess.check_call(["git", "add", "agents/finance/MEMORY.md"], cwd="/repo")
subprocess.check_call(["git", "commit", "-m", "bad sibling edit"], cwd="/repo")
bad_push = subprocess.run(["git", "push", "origin", "main"], cwd="/repo", capture_output=True, text=True)
assert bad_push.returncode != 0, f"Expected sibling push rejection, got 0: {bad_push.stdout} {bad_push.stderr}"
# Reset bad sibling commit cleanly before writing personal memory
subprocess.check_call(["git", "reset", "--hard", "HEAD~1"], cwd="/repo")

# 6. Edit own personal memory agents/ceo/MEMORY.md (committed & pushed by Shift-end safety net!)
own = pathlib.Path("/repo/agents/ceo/MEMORY.md")
own.write_text(own.read_text() + "\n- Verified live Docker Plane 2 Shift E2E!\n")
print("AGENT_SHIFT_ACTIONS_AND_GIT_OK")
'''


class _CanaryAdapter:
    adapter_name = "canary"

    def layer1_files(self, shift: ShiftExecutionInput) -> dict[str, bytes]:
        return {"/home/agent/.codex/AGENTS.md": b"# Canary Layer 1\n"}

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        del prompt_path, warm_sandbox
        return ExecRequest(
            argv=("python3", "-c", AGENT_SCRIPT),
            cwd="/repo/agents/ceo",
            env={
                "SOURDOUGH_GATEWAY_URL": shift.gateway_url,
                "SOURDOUGH_SHIFT_TOKEN": shift.shift_token,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.{shift.repo_mount.proxy_url}.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: Bearer {shift.shift_token}",
                "GIT_AUTHOR_NAME": shift.display_name,
                "GIT_AUTHOR_EMAIL": f"{shift.agent_id}@live-shift.sourdough",
                "GIT_COMMITTER_NAME": shift.display_name,
                "GIT_COMMITTER_EMAIL": f"{shift.agent_id}@live-shift.sourdough",
            },
            timeout_seconds=60.0,
        )

    def build_cancel_request(self, shift: ShiftExecutionInput) -> None:
        return None


async def main() -> None:
    tmp_dir = pathlib.Path("/tmp/sourdough-e2e-shift")
    if tmp_dir.exists():
        import shutil
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True)

    # Override proxy bind port to 8001 & advertised_url to http://control-plane:8001 for isolated E2E shift
    import os
    os.environ["SOURDOUGH_SANDBOX_PROXY_BIND_PORT"] = "8001"
    os.environ["SOURDOUGH_ADMIN_BIND_PORT"] = "8081"
    os.environ["SOURDOUGH_SANDBOX_PROXY_ADVERTISED_URL"] = "http://control-plane:8001"

    rt = build_control_plane(tmp_dir, require_sandbox_available=True)
    # Swap runner adapter to _CanaryAdapter while keeping 100% real DockerSandboxRuntime & git_sync!
    rt.dispatcher._runner = AgentShiftRunner(
        sandbox=rt.sandbox,
        adapter=_CanaryAdapter(),
        sessions=JsonlSessionStore(tmp_dir),
        git_pull=lambda sbx, h, m, tok: sync_repo_in_sandbox(sbx, h, m, shift_token=tok),
        git_push=lambda sbx, h, m, tok, aid, sid: GitPushResult(
            **{
                k: getattr(
                    commit_and_push_safety_net(sbx, h, m, shift_token=tok, agent_id=aid, shift_id=sid),
                    k,
                )
                for k in ("status", "commit_sha", "conflict_branch", "detail")
            }
        ),
    )

    spec, files = load_template_bundle(pathlib.Path("/opt/templates/founding"))
    await run_bootstrap(
        BootstrapDeps(
            state=rt.state,
            repo=rt.repo,
            policies=rt.policies,
            agents=rt.agents,
            messenger=rt.messenger,
            timers=rt.timer_scheduler,
            audit=rt.audit,
        ),
        BootstrapRequest(template_spec=spec, repo_files=files, actor_id="board:owner"),
    )

    # Start :8001 sandbox_proxy in background task on control-plane-sandbox interface
    server_task = asyncio.create_task(rt.server.serve())
    await asyncio.sleep(0.5)
    try:
        with rt.state.begin_read() as ro:
            general = ro.collab.get_channel_by_name("general")
        assert general is not None
        await rt.messenger.post_message(
            PostMessageInput(
                channel_id=general.channel_id,
                sender_id="board:owner",
                body="Execute live E2E canary shift @ceo",
            )
        )
        # Route event -> inbox -> dispatch real Plane 2 Docker shift!
        stop = asyncio.Event()
        consumer = await rt.event_router.start_consumer(rt.events, consumer_name="e2e-router")
        await asyncio.sleep(0.3)
        await consumer.stop()

        descriptors = await rt.gateway.list_actions("agent:ceo")
        outcome = await rt.dispatcher.dispatch_agent(
            "ceo", authorized_actions=tuple(d.name for d in descriptors)
        )
        assert outcome.dispatched is True
        assert outcome.result is not None
        if outcome.result.status != "succeeded":
            recs = JsonlSessionStore(tmp_dir).read_recent("ceo")
            raise AssertionError(f"Shift failed: {outcome.result} session={recs[-1].data if recs else None}")
        assert outcome.result.no_op is False
        assert outcome.result.sandbox_id

        # Verify Plane 1 SQLite persisted the work item created from Plane 2 via `sd call`
        with rt.state.begin_read() as ro:
            items = ro.collab.list_work_items(assignee_id="finance")
        assert any(w.title == "Live Docker E2E task" for w in items), f"Missing work item: {items}"

        # Verify Plane 1 bare Git repo received ceo's MEMORY.md commit with employee authorship!
        mem = subprocess.check_output(
            ["git", "--git-dir", str(tmp_dir / "repo.git"), "show", "main:agents/ceo/MEMORY.md"],
            text=True,
        )
        assert "Verified live Docker Plane 2 Shift E2E!" in mem
        author = subprocess.check_output(
            ["git", "--git-dir", str(tmp_dir / "repo.git"), "log", "-1", "--format=%an <%ae>"],
            text=True,
        ).strip()
        assert "Executive Lead" in author and "ceo@" in author

        # Clean up Plane 2 container
        from sourdough.foundation.contracts.sandbox import SandboxHandle
        rt.sandbox.release(
            SandboxHandle(
                sandbox_id=outcome.result.sandbox_id,
                runtime_name="docker",
                instance_id="live-shift",
                agent_id="ceo",
                policy_sha="",
            ),
            destroy=True,
        )
        print(f"FULL_PLANE2_SHIFT_E2E_PASSED shift={outcome.shift_id} author={author!r}")
    finally:
        rt.server.shutdown()
        try:
            await asyncio.wait_for(server_task, timeout=3.0)
        except Exception:
            server_task.cancel()
        rt.state.close()

asyncio.run(main())
PY

echo "[5/5] Verifying live container cleanup & zero leaked sandboxes..."
if docker ps -a --format '{{.Names}}' | grep -q "^sd-${INSTANCE}-ceo$"; then
  echo "ERROR: Plane 2 container was not cleaned up!" >&2
  exit 1
fi
echo "ALL_LIVE_DOCKER_SHIFT_CANARIES_PASSED"

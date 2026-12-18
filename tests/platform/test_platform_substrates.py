"""Real L1 substrate tests: SQLite WAL, Git CLI, O_NOFOLLOW, AES-GCM, SSRF, MCP, sandboxes."""

from __future__ import annotations

import base64
import sys
from typing import TYPE_CHECKING

import mcp
import pytest

from sourdough.domain.errors import ConflictError, ForbiddenError
from sourdough.domain.types import (
    ConnectorRecord,
    GuestPaths,
    SandboxCommandResult,
    SandboxLaunchSpec,
    TokenUsage,
    WorkerRunSpec,
)
from sourdough.platform.db import SCHEMA_VERSION, CompanyDatabase
from sourdough.platform.egress.llm_proxy import LlmBudgetProxy, RegisteredProxyGrant
from sourdough.platform.egress.mcp_client import _filter_and_sanitize_tools
from sourdough.platform.egress.pricing import calculate_cost_micros
from sourdough.platform.egress.ssrf import SsrfPolicy, is_ip_allowed, validate_outbound_url
from sourdough.platform.git_cli import (
    clone_work_repo,
    read_file_at_ref,
    resolve_ref_sha,
    run_git,
)
from sourdough.platform.harnesses.runner import HarnessWorker, build_default_registry
from sourdough.platform.sandbox.host_os import HostOsSandboxProvider
from sourdough.platform.sandbox.oci import OciSandboxProvider
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncIterator, Mapping, Sequence


def test_sqlite_wal_node_lock_and_append_only_audit_log(tmp_path: pathlib.Path) -> None:
    db = CompanyDatabase(tmp_path)
    try:
        assert db.schema_version == SCHEMA_VERSION
        with pytest.raises(ConflictError):
            CompanyDatabase(tmp_path)

        with db.write_tx() as tx:
            tx.execute(
                """
                INSERT INTO audit_log
                  (audit_id, occurred_at, trace_id, span_id, actor_type, actor_id,
                   event_type, resource_type, resource_id, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "aud_1",
                    "2026-01-01T00:00:00.000000Z",
                    "a" * 32,
                    "b" * 16,
                    "system",
                    "os",
                    "company.booted",
                    "company",
                    "cmp_1",
                    "{}",
                ),
            )
        with pytest.raises(ConflictError), db.write_tx() as tx:
            tx.execute("UPDATE audit_log SET event_type = 'tampered' WHERE audit_id = 'aud_1'")
        with pytest.raises(ConflictError), db.write_tx() as tx:
            tx.execute("DELETE FROM audit_log WHERE audit_id = 'aud_1'")
        row = db.fetchone("SELECT event_type FROM audit_log WHERE audit_id = ?", ("aud_1",))
        assert row is not None
        assert row["event_type"] == "company.booted"
    finally:
        db.close()


def test_aes_gcm_secrets_and_drain_safe_scrubber(tmp_path: pathlib.Path) -> None:
    store = LocalAesGcmSecretStore(tmp_path)
    s1 = "sk-live-alpha-123456789"
    s2 = "sk-live-beta-987654321"
    store.put("sec_1", 1, s1)
    assert store.get("sec_1") == s1
    store.put("sec_1", 2, s2)
    assert store.get("sec_1") == s2
    assert store.get("sec_1", version=1) == s1

    reopened = LocalAesGcmSecretStore(tmp_path)
    assert reopened.get("sec_1") == s2

    scrubber = SecretScrubber()
    scrubber.register_secret("sec_1", s1)
    scrubber.register_run("run_inflight")
    # Rotate while run_inflight is active -> s1 MUST remain scrubbed until run_inflight finishes!
    scrubber.register_secret("sec_1", s2)
    b64_s1 = base64.b64encode(s1.encode()).decode("ascii")
    assert s1 not in scrubber.scrub_text(f"leaked {s1} and {b64_s1}")
    assert b64_s1 not in scrubber.scrub_text(f"leaked {b64_s1}")
    assert s2 not in scrubber.scrub_text(f"leaked {s2}")

    scrubber.finish_run("run_inflight")
    assert scrubber.scrub_text(f"old {s1}") == f"old {s1}"
    assert s2 not in scrubber.scrub_text(f"new {s2}")


@pytest.mark.asyncio
async def test_git_cli_clone_work_repo_and_read_file_at_ref(
    tmp_path: pathlib.Path,
) -> None:
    src_repo = tmp_path / "src_repo"
    src_repo.mkdir()
    await run_git(("init", "-b", "main", str(src_repo)))
    (src_repo / "src").mkdir()
    (src_repo / "src" / "app.txt").write_text("v1\n", encoding="utf-8")
    await run_git(("add", "-A"), cwd=src_repo)
    await run_git(
        ("-c", "user.name=Founder", "-c", "user.email=founder@local", "commit", "-m", "init"),
        cwd=src_repo,
    )
    await run_git(("remote", "add", "origin", "https://example.com/org/repo.git"), cwd=src_repo)

    head_sha = await resolve_ref_sha(src_repo, "refs/heads/main")
    assert len(head_sha) == 40
    assert await read_file_at_ref(src_repo, "src/app.txt") == "v1\n"

    work_clone = tmp_path / "work_clone"
    cloned_sha = await clone_work_repo(
        src_repo,
        work_clone,
        default_branch="main",
        author_name="Quant Bot",
        author_email="quant@sourdough.local",
    )
    assert cloned_sha == head_sha
    assert (work_clone / "src" / "app.txt").read_text(encoding="utf-8") == "v1\n"
    _, remote_url, _ = await run_git(("remote", "get-url", "origin"), cwd=work_clone)
    assert remote_url.strip() == "https://example.com/org/repo.git"


def test_ssrf_pricing_and_mcp_sanitization() -> None:
    prod = SsrfPolicy(is_production=True)
    assert not is_ip_allowed("169.254.169.254", prod)
    assert not is_ip_allowed("127.0.0.1", prod)
    assert not is_ip_allowed("10.0.0.5", prod)
    assert not is_ip_allowed("::ffff:169.254.169.254", prod)
    assert is_ip_allowed("93.184.216.34", prod)

    dev = SsrfPolicy(is_production=False, allow_dev_loopback=True)
    assert is_ip_allowed("127.0.0.1", dev)
    assert not is_ip_allowed("169.254.169.254", dev)
    with pytest.raises(ForbiddenError):
        validate_outbound_url("http://93.184.216.34/x", allowed_hosts=(), policy=dev)

    # genai-prices exact integer micros + honest unpriced_tokens fallback
    micros, basis = calculate_cost_micros(
        model="gpt-4o",
        provider="openai",
        usage=TokenUsage(input_tokens=1000, output_tokens=500),
    )
    assert isinstance(micros, int)
    assert micros > 0
    assert basis == "exact_proxy"

    u_micros, u_basis = calculate_cost_micros(
        model="totally-unknown-future-model-999",
        provider="unknown",
        usage=TokenUsage(input_tokens=100, output_tokens=50),
    )
    assert u_micros is None
    assert u_basis == "unpriced_tokens"

    # MCP tool description sanitization + secret scrubbing (no static tool allowlist)
    t_orig = mcp.types.Tool(
        name="read_orders",
        description="Read orders\x00 safely with sk-secret-abc123456",
        inputSchema={
            "type": "object",
            "properties": {"note": {"description": "sk-secret-abc123456"}},
        },
    )
    conn = ConnectorRecord(
        connector_id="con_1",
        slug="broker",
        kind="mcp",
        base_url="https://mcp.example.com",
        allowed_hosts=("mcp.example.com",),
        default_write_policy="approve",
        operation_rules=(),
        reconcile_rules=(),
        secret_id=None,
        webhook_secret_id=None,
        auth_injection_json=None,
        enabled=True,
        created_at="2026-01-01T00:00:00.000000Z",
        updated_at="2026-01-01T00:00:00.000000Z",
    )
    scrubber = SecretScrubber()
    scrubber.register_secret("sec_1", "sk-secret-abc123456")
    tools = _filter_and_sanitize_tools(conn, [t_orig], scrubber)
    assert len(tools) == 1
    assert "sk-secret-abc123456" not in tools[0].description
    assert "\x00" not in tools[0].description
    assert "sk-secret-abc123456" not in str(tools[0].input_schema)


@pytest.mark.asyncio
async def test_host_sandbox_containment_and_worker_registry(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ForbiddenError):
        HostOsSandboxProvider(company_dir=tmp_path, is_production=True)

    sandbox = HostOsSandboxProvider(company_dir=tmp_path, is_production=False)
    secret_file = tmp_path / "vault.key"
    secret_file.write_text("TOP_SECRET_KEY", encoding="utf-8")
    work_dir = tmp_path / "clones" / "run_1"
    work_dir.mkdir(parents=True)

    # Standing check executes air-gapped and CANNOT read `<company_dir>/vault.key`
    res = await sandbox.run_airgapped_command(
        work_dir=work_dir,
        command=[
            sys.executable,
            "-c",
            f"open({str(secret_file)!r}).read()",
        ],
        timeout_seconds=10,
    )
    assert res.exit_code != 0

    ok_res = await sandbox.run_airgapped_command(
        work_dir=work_dir,
        command=[sys.executable, "-c", "print('clean')"],
        timeout_seconds=10,
    )
    assert ok_res.exit_code == 0
    assert "clean" in ok_res.stdout

    # Open HarnessRegistry + HarnessWorker scripted run
    reg = build_default_registry()
    assert {"codex", "claude", "gemini", "acp", "scripted"}.issubset(set(reg.list_drivers()))
    scrubber = SecretScrubber()
    proxy = LlmBudgetProxy(ssrf_policy=SsrfPolicy(is_production=False), scrubber=scrubber)
    proxy.register_run(
        RegisteredProxyGrant(
            token="tok_1",
            run_id="run_1",
            work_id="wrk_1",
            agent_id="agt_1",
            provider="openai",
            model="gpt-4o",
            secret_plaintext="sk-hidden",
            budget_remaining_micros=1000,
        )
    )
    proxy.revoke_all()
    assert proxy.get_run_telemetry("run_1") == (TokenUsage(), 0, False)

    worker = HarnessWorker(sandbox=sandbox, scrubber=scrubber, registry=reg, llm_proxy=proxy)
    spec = WorkerRunSpec(
        run_id="run_scripted_1",
        work_id="wrk_1",
        agent_id="agt_1",
        agent_slug="lead",
        harness="scripted",
        harness_options=(),
        model="gpt-4o",
        prompt="{}",
        work_dir=work_dir,
        company_clone_dir=None,
        worker_plane_url="http://127.0.0.1:4311",
        mcp_token="mcp_tok",
        llm_proxy_token=None,
        llm_provider=None,
        log_path=tmp_path / "logs" / "run_1.jsonl",
        timeout_seconds=10,
        trace_id="a" * 32,
        scripted_payload=(("edits", {"hello.txt": "world\n"}),),
    )
    run_res = await worker.run(spec)
    assert run_res.exit_code == 0
    assert (work_dir / "hello.txt").read_text(encoding="utf-8") == "world\n"

    # OCI provider guest path translation (no is_oci!)
    if OciSandboxProvider is not None:
        assert hasattr(OciSandboxProvider, "resolve_guest_paths")
        assert not hasattr(OciSandboxProvider, "is_oci")


def test_codex_driver_flags_and_nonprod_oauth_staging(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex driver includes outer-sandbox bypass flags and stages OAuth only when non-prod."""
    import dataclasses

    from sourdough.domain.types import GuestPaths
    from sourdough.platform.harnesses.codex import CodexHarnessDriver
    from sourdough.platform.host_files import write_relpath_nofollow

    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text(
        '{"tokens":{"access_token":"oauth-secret-token-99999"}}\n', encoding="utf-8"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv("ENV", raising=False)

    guest = GuestPaths(work_dir="/workspace", config_dir="/run/sourdough", tmp_dir="/tmp")
    base_spec = WorkerRunSpec(
        run_id="run_codex_1",
        work_id="wrk_1",
        agent_id="agt_1",
        agent_slug="lead",
        harness="codex",
        harness_options=(("reasoning_effort", "high"),),
        model="gpt-6-luna",
        prompt="hello",
        work_dir=tmp_path,
        company_clone_dir=None,
        worker_plane_url="http://127.0.0.1:4311",
        mcp_token="mcp_tok",
        llm_proxy_token=None,
        llm_provider="openai",
        log_path=tmp_path / "run.jsonl",
        timeout_seconds=60,
        trace_id="0" * 32,
    )
    inv_oauth = CodexHarnessDriver().prepare_invocation(base_spec, guest)
    assert "--ephemeral" in inv_oauth.command
    assert "--dangerously-bypass-approvals-and-sandbox" in inv_oauth.command
    assert "auth.json" in dict(inv_oauth.staged_files)
    assert "oauth-secret-token-99999" in inv_oauth.ephemeral_secrets

    # Proxy mode writes openai_base_url into config.toml, passes CODEX_API_KEY, and skips auth.json
    inv_proxy = CodexHarnessDriver().prepare_invocation(
        dataclasses.replace(base_spec, llm_proxy_token="proxy_tok"), guest
    )
    proxy_files = dict(inv_proxy.staged_files)
    proxy_env = dict(inv_proxy.env)
    assert "auth.json" not in proxy_files
    assert (
        'openai_base_url = "http://127.0.0.1:4311/llm-proxy/openai/v1"'
        in proxy_files["config.toml"]
    )
    assert proxy_env["CODEX_API_KEY"] == "proxy_tok"
    assert proxy_env["OPENAI_API_KEY"] == "proxy_tok"
    inv_revoked = CodexHarnessDriver().prepare_invocation(
        dataclasses.replace(base_spec, allow_host_auth=False), guest
    )
    assert "auth.json" not in dict(inv_revoked.staged_files)
    inv_cfg_prod = CodexHarnessDriver().prepare_invocation(
        dataclasses.replace(base_spec, is_production=True), guest
    )
    assert "auth.json" not in dict(inv_cfg_prod.staged_files)

    # ENV=production never falls back to host auth.json
    monkeypatch.setenv("ENV", "production")
    inv_prod = CodexHarnessDriver().prepare_invocation(base_spec, guest)
    assert "auth.json" not in dict(inv_prod.staged_files)

    # O_NOFOLLOW sync helpers reject symlink traversal and handle .gitignore/.github & file<->dir
    sync_root = tmp_path / "sync_root"
    outside = tmp_path / "outside"
    sync_root.mkdir()
    outside.mkdir()
    (sync_root / "escape_dir").symlink_to(outside)
    with pytest.raises(ForbiddenError) as exc_sym:
        write_relpath_nofollow(sync_root, "escape_dir/pwn.txt", b"bad")
    assert exc_sym.value.code == "symlink_rejected"
    assert not (outside / "pwn.txt").exists()

    write_relpath_nofollow(sync_root, ".gitignore", b"*.pyc\n")
    write_relpath_nofollow(sync_root, ".github/workflows/ci.yml", b"name: ci\n")
    write_relpath_nofollow(sync_root, "bin/run.sh", b"#!/bin/sh\n", mode=0o755)
    assert (sync_root / ".gitignore").read_text(encoding="utf-8") == "*.pyc\n"
    assert (sync_root / ".github/workflows/ci.yml").is_file()
    assert (sync_root / "bin/run.sh").stat().st_mode & 0o111
    # Replace directory `bin` with regular file `bin`
    write_relpath_nofollow(sync_root, "bin", b"now-a-file\n")
    assert (sync_root / "bin").read_text(encoding="utf-8") == "now-a-file\n"


class _StubSandboxProc:
    sandbox_id = "stub-1"
    stdin = None
    stdout = None
    stderr = None

    async def write_stdin_and_close(self, data: bytes) -> None:
        _ = data

    async def iter_stdout_lines(self) -> AsyncIterator[str]:
        empty: tuple[str, ...] = ()
        for item in empty:
            yield item

    async def iter_stderr_lines(self) -> AsyncIterator[str]:
        empty: tuple[str, ...] = ()
        for item in empty:
            yield item

    async def wait(self) -> int:
        return 0

    async def kill(self) -> None:
        pass

    async def cleanup(self) -> None:
        pass


class _CaptureMountSandbox:
    def __init__(self) -> None:
        self.captured: list[SandboxLaunchSpec] = []

    def resolve_guest_paths(
        self,
        *,
        host_work_dir: pathlib.Path,
        company_clone_dir: pathlib.Path | None = None,
        staged_config_dir: pathlib.Path | None = None,
        responses_dir: pathlib.Path | None = None,
        agent_home_dir: pathlib.Path | None = None,
    ) -> GuestPaths:
        return GuestPaths(
            work_dir=str(host_work_dir.resolve()),
            company_dir=str(company_clone_dir.resolve()) if company_clone_dir else None,
            config_dir=str(staged_config_dir.resolve()) if staged_config_dir else None,
            responses_dir=str(responses_dir.resolve()) if responses_dir else None,
            agent_home_dir=str(agent_home_dir.resolve()) if agent_home_dir else None,
            tmp_dir="/tmp",
        )

    async def spawn_worker(self, spec: SandboxLaunchSpec) -> _StubSandboxProc:
        self.captured.append(spec)
        for hp, _ in (*spec.extra_ro_mounts, *spec.extra_rw_mounts):
            assert hp.is_dir()
            assert (hp / "config.toml").is_file() or (hp / "mcp.json").is_file()
        return _StubSandboxProc()

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        _ = (work_dir, command, timeout_seconds, env)
        return SandboxCommandResult(0, "", "", 0, False)

    async def verify_network(self, internal_network: str) -> None:
        _ = internal_network

    async def provision_sandbox(self, sandbox_key: str) -> None:
        _ = sandbox_key

    async def hibernate_sandbox(self, sandbox_key: str) -> None:
        _ = sandbox_key

    async def destroy_sandbox(self, sandbox_key: str) -> None:
        _ = sandbox_key

    async def reap_orphans(self) -> int:
        return 0


@pytest.mark.asyncio
async def test_harness_worker_stages_writable_codex_home_outside_tmp(
    tmp_path: pathlib.Path,
) -> None:
    """Codex gets writable non-/tmp harness-home (even in audit); Claude/Gemini stay read-only."""
    import dataclasses

    from sourdough.platform.harnesses.claude import ClaudeHarnessDriver
    from sourdough.platform.harnesses.codex import CodexHarnessDriver
    from sourdough.platform.harnesses.gemini import GeminiHarnessDriver

    guest = GuestPaths(work_dir="/workspace", config_dir="/run/sourdough", tmp_dir="/tmp")
    run_id = "run_01test1234"
    company_dir = tmp_path / "company_state"
    work_dir = company_dir / "clones" / run_id / "repo"
    work_dir.mkdir(parents=True)

    base_spec = WorkerRunSpec(
        run_id=run_id,
        work_id="wrk_1",
        agent_id="agt_1",
        agent_slug="auditor",
        harness="codex",
        harness_options=(),
        model="gpt-6.2-sol",
        prompt="audit",
        work_dir=work_dir,
        company_clone_dir=None,
        worker_plane_url="http://127.0.0.1:4311",
        mcp_token="mcp_tok",
        llm_proxy_token="proxy_tok",
        llm_provider="openai",
        log_path=company_dir / "logs" / f"{run_id}.jsonl",
        timeout_seconds=30,
        trace_id="1" * 32,
        writable=False,
    )
    assert CodexHarnessDriver().prepare_invocation(base_spec, guest).writable_config_dir is True
    assert (
        ClaudeHarnessDriver()
        .prepare_invocation(dataclasses.replace(base_spec, harness="claude"), guest)
        .writable_config_dir
        is True
    )
    assert (
        GeminiHarnessDriver()
        .prepare_invocation(dataclasses.replace(base_spec, harness="gemini"), guest)
        .writable_config_dir
        is True
    )

    capture = _CaptureMountSandbox()
    worker = HarnessWorker(sandbox=capture, scrubber=SecretScrubber())
    await worker.run(base_spec)
    assert len(capture.captured) == 1
    codex_launch = capture.captured[0]
    expected_home = (company_dir / "clones" / run_id / "harness-home").resolve()
    raw_home = company_dir / "clones" / run_id / "harness-home"
    assert codex_launch.writable is False
    assert codex_launch.extra_ro_mounts == ()
    assert codex_launch.extra_rw_mounts == ((raw_home, str(expected_home)),)
    assert dict(codex_launch.env)["CODEX_HOME"] == str(expected_home)
    assert not expected_home.exists()

    # Claude also receives its writable sibling harness-home while work_dir stays read-only
    await worker.run(dataclasses.replace(base_spec, harness="claude"))
    claude_launch = capture.captured[1]
    assert claude_launch.writable is False
    assert claude_launch.extra_ro_mounts == ()
    assert claude_launch.extra_rw_mounts == ((raw_home, str(expected_home)),)
    assert dict(claude_launch.env)["CLAUDE_CONFIG_DIR"] == str(expected_home)
    assert not expected_home.exists()


@pytest.mark.asyncio
async def test_sandboxes_support_extra_rw_mounts_and_worker_home(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All 3 SandboxProviders mount extra_rw_mounts writable while keeping secrets isolated."""
    import os

    from sourdough.platform.sandbox.in_container import (
        ContainerSandboxProvider,
        _resolve_worker_identity,
    )

    run_id = "run_01sbtest"
    company_dir = tmp_path / "company_state"
    work_dir = company_dir / "clones" / run_id / "repo"
    work_dir.mkdir(parents=True)
    (company_dir / "vault.key").write_text("SECRET", encoding="utf-8")
    rw_home = company_dir / "clones" / run_id / "harness-home"
    rw_home.mkdir(mode=0o700)

    # HostOsSandboxProvider: extra_rw_mounts allows write+exec; work_dir stays RO & vault denied
    host_sb = HostOsSandboxProvider(company_dir=company_dir, is_production=False)
    helper_sh = rw_home / "helper.sh"
    vault_path = company_dir / "vault.key"
    ro_probe = work_dir / "should_not_write.txt"
    shell_cmd = (
        f"printf '#!/bin/sh\\necho EXEC_OK\\n' > {str(helper_sh)!r} "
        f"&& chmod +x {str(helper_sh)!r} && {str(helper_sh)!r} "
        f"&& ! cat {str(vault_path)!r} >/dev/null 2>&1 "
        f"&& ! touch {str(ro_probe)!r} 2>/dev/null"
    )
    proc = await host_sb.spawn_worker(
        SandboxLaunchSpec(
            run_id=run_id,
            work_dir=work_dir,
            command=("/bin/sh", "-c", shell_cmd),
            writable=False,
            extra_rw_mounts=((rw_home, str(rw_home)),),
        )
    )
    out_lines = [line async for line in proc.iter_stdout_lines()]
    rc = await proc.wait()
    await proc.cleanup()
    assert rc == 0
    assert "EXEC_OK" in "\n".join(out_lines)
    assert not ro_probe.exists()

    # OciSandboxProvider mounts extra_rw_mounts without RO flag and tags work_id label
    ro_dir = tmp_path / "ro_cfg"
    ro_dir.mkdir()
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    oci_sb = OciSandboxProvider(company_id="cmp_1", user="1000:1000")
    oci_argv = oci_sb.build_run_argv(
        container_name="sd-wrk-1",
        work_dir=work_dir,
        command=("codex", "--version"),
        writable=False,
        network="sd-net",
        extra_ro_mounts=((ro_dir, "/run/ro"),),
        extra_rw_mounts=((rw_home, "/run/sourdough"),),
        work_id="wrk_oci_1",
    )
    assert f"type=bind,source={ro_dir.resolve()},target=/run/ro,readonly" in oci_argv
    assert f"type=bind,source={rw_home.resolve()},target=/run/sourdough" in oci_argv
    assert "sourdough.work=wrk_oci_1" in oci_argv
    await oci_sb.provision_sandbox("wrk_oci_1")

    # ContainerSandboxProvider rejects unwritable/root/symlink HOME and falls back to /tmp
    from sourdough.platform.sandbox.in_container import _resolve_safe_worker_home

    sym_home = tmp_path / "sym_home"
    real_home = tmp_path / "real_home"
    real_home.mkdir(mode=0o700)
    sym_home.symlink_to(real_home)
    ro_home = tmp_path / "ro_home"
    ro_home.mkdir(mode=0o500)
    try:
        uid_now, gid_now = os.getuid(), os.getgid()
        assert _resolve_safe_worker_home("/", uid=uid_now, gid=gid_now) == "/tmp"
        assert _resolve_safe_worker_home("/root", uid=uid_now, gid=gid_now) == "/tmp"
        assert _resolve_safe_worker_home("/var/root", uid=uid_now, gid=gid_now) == "/tmp"
        assert _resolve_safe_worker_home(str(sym_home), uid=uid_now, gid=gid_now) == "/tmp"
        assert _resolve_safe_worker_home(str(ro_home), uid=uid_now, gid=gid_now) == "/tmp"
        assert _resolve_safe_worker_home(str(real_home), uid=uid_now, gid=gid_now) == str(real_home)
        if os.geteuid() != 0:
            uid, gid, uname, home_dir = _resolve_worker_identity(f"{uid_now}:{gid_now}")
            assert (uid, gid) == (uid_now, gid_now)
            assert uname
            assert home_dir
            ctr_sb = ContainerSandboxProvider(
                company_dir=company_dir,
                worker_user=f"{uid_now}:{gid_now}",
                is_production=False,
            )
            assert ctr_sb._home_dir == home_dir
    finally:
        ro_home.chmod(0o700)


def test_rmtree_nofollow_force_cleans_chmod_0000_0500_without_following_symlinks(
    tmp_path: pathlib.Path,
) -> None:
    """Cleanup removes hostile 0500/0000 harness-home trees without touching symlink targets."""
    from sourdough.platform.host_files import rmtree_nofollow_force

    outside = tmp_path / "outside_keep"
    outside.mkdir()
    keep_file = outside / "do_not_delete.txt"
    keep_file.write_text("safe", encoding="utf-8")

    stage = tmp_path / "harness-home"
    nested = stage / "locked_subdir"
    nested.mkdir(parents=True)
    (stage / "auth.json").write_text('{"token":"secret"}', encoding="utf-8")
    (nested / "auth_copy.json").write_text('{"token":"secret"}', encoding="utf-8")
    (stage / "escape_link").symlink_to(outside)

    nested.chmod(0o000)
    stage.chmod(0o500)
    rmtree_nofollow_force(stage)
    assert not stage.exists()
    assert keep_file.read_text(encoding="utf-8") == "safe"

    # Also cleans through a symlinked parent (e.g. macOS `/tmp` -> `/private/tmp`)
    real_parent = tmp_path / "real_parent"
    real_parent.mkdir()
    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(real_parent)
    sym_stage = real_parent / "stage_via_sym"
    sym_stage.mkdir()
    (sym_stage / "auth.json").write_text('{"token":"secret"}', encoding="utf-8")
    sym_stage.chmod(0o500)
    rmtree_nofollow_force(sym_parent / "stage_via_sym")
    assert not sym_stage.exists()


@pytest.mark.asyncio
async def test_streaming_llm_proxy_zero_mutation_sse_count_tokens_and_0ms_cancel() -> None:
    """Verify live SSE chunk streaming, query/header rules, count_tokens, and 0ms kill."""
    import asyncio
    import contextlib
    import http.server
    import threading
    import time

    from sourdough.domain.errors import ForbiddenError, UnauthorizedError
    from sourdough.platform.egress.llm_proxy import LlmBudgetProxy, RegisteredProxyGrant
    from sourdough.platform.egress.ssrf import SsrfPolicy
    from sourdough.platform.secrets import SecretScrubber

    chunk2_gate = threading.Event()
    seen_requests: list[tuple[str, dict[str, str], bytes]] = []

    class _StreamHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen_requests.append((self.path, hdrs, raw))
            if self.path.startswith("/v1/messages/count_tokens"):
                body = b'{"input_tokens": 1234}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(
                b'data: {"type":"message_start","message":{"model":"claude-3-5-haiku-latest",'
                b'"usage":{"input_tokens":400,"cache_read_input_tokens":50}}}\n\n'
            )
            self.wfile.flush()
            chunk2_gate.wait(timeout=3.0)
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                self.wfile.write(
                    b'data: {"type":"message_delta","usage":{"output_tokens":120}}\n\n'
                    b"data: [DONE]\n\n"
                )
                self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StreamHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        proxy = LlmBudgetProxy(
            ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
            scrubber=SecretScrubber(),
            base_url_overrides={"anthropic": base_url, "google": base_url},
        )
        proxy.register_run(
            RegisteredProxyGrant(
                token="stream-tok",
                run_id="run_stream_1",
                work_id="wrk_1",
                agent_id="agt_1",
                provider="anthropic",
                model="claude-3-5-haiku-latest",
                secret_plaintext="sk-ant-real-secret",
                budget_remaining_micros=10_000_000,
            )
        )
        # 1) `/v1/messages/count_tokens` works at $0 and NEVER marks `unpriced_tokens`
        cnt = await proxy.forward(
            bearer_token="stream-tok",
            provider="anthropic",
            inference_path="v1/messages/count_tokens",
            body_bytes=b'{"model":"claude-3-5-haiku-latest","messages":[]}',
        )
        assert cnt.status_code == 200
        assert cnt.cost_micros == 0
        assert cnt.cost_basis == "exact_proxy"
        _, spent_after_cnt, unpriced_after_cnt = proxy.get_run_telemetry("run_stream_1")
        assert spent_after_cnt == 0
        assert unpriced_after_cnt is False

        # 2) True SSE chunk streaming delivers chunk 1 BEFORE upstream sends chunk 2,
        #    preserves request body byte-for-byte, and forwards allowlisted beta headers only
        req_payload = b'{"model":"claude-3-5-haiku-latest","stream":true,"messages":[]}'
        streamed = await proxy.forward_stream(
            bearer_token="stream-tok",
            provider="anthropic",
            inference_path="v1/messages",
            body_bytes=req_payload,
            extra_headers={
                "anthropic-beta": "prompt-caching-2024-07-31",
                "anthropic-version": "2025-01-01",
                "authorization": "Bearer spoofed-client-auth",
                "x-evil-header": "drop-me",
                "accept": "text/event-stream\xe9",
            },
        )
        chunks: list[bytes] = []
        aiter = streamed.body_iter.__aiter__()
        first_chunk = await asyncio.wait_for(aiter.__anext__(), timeout=2.0)
        assert b"message_start" in first_chunk
        chunks.append(first_chunk)
        # Chunk 1 arrived BEFORE chunk2_gate was released -> true streaming!
        chunk2_gate.set()
        chunks.extend([rest async for rest in aiter])
        assert b"message_delta" in b"".join(chunks)
        usage, spent, unpriced = proxy.get_run_telemetry("run_stream_1")
        assert (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens) == (
            450,
            50,
            120,
        )
        assert spent is not None
        assert spent > 0
        assert unpriced is False
        _, last_hdrs, last_body = seen_requests[-1]
        assert last_body == req_payload
        assert last_hdrs.get("anthropic-beta") == "prompt-caching-2024-07-31"
        assert last_hdrs.get("anthropic-version") == "2025-01-01"
        assert last_hdrs.get("x-api-key") == "sk-ant-real-secret"
        assert "authorization" not in last_hdrs
        assert "x-evil-header" not in last_hdrs

        # 2b) Token-count during single-turn drain does NOT consume the closing inference slot
        proxy.set_drain_limit("run_stream_1", remaining_calls=1)
        cnt_drain = await proxy.forward(
            bearer_token="stream-tok",
            provider="anthropic",
            inference_path="v1/messages/count_tokens",
            body_bytes=b'{"model":"claude-3-5-haiku-latest","messages":[]}',
        )
        assert cnt_drain.status_code == 200
        closing = await proxy.forward(
            bearer_token="stream-tok",
            provider="anthropic",
            inference_path="v1/messages",
            body_bytes=req_payload,
        )
        assert closing.status_code == 200
        with pytest.raises(UnauthorizedError) as exc_dr:
            await proxy.forward(
                bearer_token="stream-tok",
                provider="anthropic",
                inference_path="v1/messages",
                body_bytes=req_payload,
            )
        assert exc_dr.value.code == "run_draining"

        # 2c) Revocation between `forward_stream()` return and first chunk yields 0 bytes
        proxy.register_run(
            RegisteredProxyGrant(
                token="race-tok",
                run_id="run_race_1",
                work_id="wrk_race",
                agent_id="agt_1",
                provider="anthropic",
                model="claude-3-5-haiku-latest",
                secret_plaintext="sk-ant-real-secret",
                budget_remaining_micros=10_000_000,
            )
        )
        raced = await proxy.forward_stream(
            bearer_token="race-tok",
            provider="anthropic",
            inference_path="v1/messages",
            body_bytes=req_payload,
        )
        proxy.revoke_run("run_race_1")
        leaked = [c async for c in raced.body_iter]
        assert leaked == []

        # 2d) Interrupted stream before terminal usage preserves raw tokens as uncertain
        #     (never exact_proxy), while `[DONE]` flushed before TCP EOF settles cleanly.
        proxy.register_run(
            RegisteredProxyGrant(
                token="flush-tok",
                run_id="run_flush_1",
                work_id="wrk_flush",
                agent_id="agt_1",
                provider="anthropic",
                model="claude-3-5-haiku-latest",
                secret_plaintext="sk-ant-real-secret",
                budget_remaining_micros=10_000_000,
            )
        )
        chunk2_gate.clear()
        flush_stream = await proxy.forward_stream(
            bearer_token="flush-tok",
            provider="anthropic",
            inference_path="v1/messages",
            body_bytes=req_payload,
        )
        got_first = asyncio.Event()

        async def _read_until_block() -> None:
            async for chunk in flush_stream.body_iter:
                if b"message_start" in chunk:
                    got_first.set()

        reader_task = asyncio.create_task(_read_until_block())
        await asyncio.wait_for(got_first.wait(), timeout=2.0)
        # Revoked before terminal SSE event -> preserves raw tokens, marks uncertain (cost=None)!
        proxy.revoke_run("run_flush_1")
        await proxy.flush_run_streams("run_flush_1")
        with contextlib.suppress(asyncio.CancelledError):
            await reader_task
        f_usage, f_spent, f_unpriced = proxy.get_run_telemetry("run_flush_1")
        assert f_usage.input_tokens == 450
        assert f_spent is None
        assert f_unpriced is True
        chunk2_gate.set()

        # Re-register stream-tok (drain consumed its slot above) for cancellation check below
        proxy.register_run(
            RegisteredProxyGrant(
                token="stream-tok",
                run_id="run_stream_1",
                work_id="wrk_1",
                agent_id="agt_1",
                provider="anthropic",
                model="claude-3-5-haiku-latest",
                secret_plaintext="sk-ant-real-secret",
                budget_remaining_micros=10_000_000,
            )
        )

        # 3) Google query passthrough forwards `?alt=sse` and blocks `key=` spoofing
        proxy.register_run(
            RegisteredProxyGrant(
                token="goog-tok",
                run_id="run_goog_1",
                work_id="wrk_g",
                agent_id="agt_1",
                provider="google",
                model="gemini-2.5-pro",
                secret_plaintext="AIza-real-secret",
                budget_remaining_micros=10_000_000,
            )
        )
        with pytest.raises(ForbiddenError) as exc_q:
            await proxy.forward(
                bearer_token="goog-tok",
                provider="google",
                inference_path="v1beta/models/gemini-2.5-pro:streamGenerateContent",
                body_bytes=b'{"contents":[]}',
                query_string="alt=sse&key=spoofed",
            )
        assert exc_q.value.code == "forbidden_query_param"
        chunk2_gate.set()
        await proxy.forward(
            bearer_token="goog-tok",
            provider="google",
            inference_path="v1beta/models/gemini-2.5-pro:streamGenerateContent",
            body_bytes=b'{"contents":[]}',
            query_string="alt=sse",
        )
        assert seen_requests[-1][0].endswith(":streamGenerateContent?alt=sse")

        # 4) 0ms `revoke_run` severs an active in-flight SSE stream immediately
        chunk2_gate.clear()
        streamed_cancel = await proxy.forward_stream(
            bearer_token="stream-tok",
            provider="anthropic",
            inference_path="v1/messages",
            body_bytes=req_payload,
        )

        async def _consume_all() -> None:
            async for _ in streamed_cancel.body_iter:
                pass

        consume_task = asyncio.create_task(_consume_all())
        await asyncio.sleep(0.05)
        proxy.revoke_run("run_stream_1")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consume_task, timeout=1.0)
        with pytest.raises(UnauthorizedError):
            await proxy.forward(
                bearer_token="stream-tok",
                provider="anthropic",
                inference_path="v1/messages",
                body_bytes=req_payload,
            )
    finally:
        chunk2_gate.set()
        time.sleep(0.01)
        srv.shutdown()
        srv.server_close()


def test_harness_option_passthrough_security_denylist_and_oci_defaults(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harnesses forward safe options while blocking security overrides; OCI uses 4g/exec /tmp."""
    from sourdough.domain.errors import ForbiddenError, ValidationError
    from sourdough.platform.harnesses.claude import ClaudeHarnessDriver
    from sourdough.platform.harnesses.codex import CodexHarnessDriver
    from sourdough.platform.harnesses.gemini import GeminiHarnessDriver

    guest = GuestPaths(work_dir="/workspace", config_dir="/run/sourdough", tmp_dir="/tmp")

    def _spec(harness: str, opts: tuple[tuple[str, object], ...]) -> WorkerRunSpec:
        return WorkerRunSpec(
            run_id="run_opt",
            work_id="wrk_opt",
            agent_id="agt_opt",
            agent_slug="eng",
            harness=harness,
            harness_options=opts,
            model="gpt-6.2-sol",
            prompt="run",
            work_dir=tmp_path,
            company_clone_dir=None,
            worker_plane_url="http://127.0.0.1:4311",
            mcp_token="mcp-tok",
            llm_proxy_token="llm-tok",
            llm_provider="openai",
            log_path=tmp_path / "opt.jsonl",
            timeout_seconds=60,
            trace_id="0" * 32,
            writable=True,
            internal_network="none",
        )

    # Codex: forwards arbitrary safe scalar/section keys, blocks security overrides
    codex_inv = CodexHarnessDriver().prepare_invocation(
        _spec(
            "codex",
            (
                ("reasoning_effort", "high"),
                ("verbosity", "low"),
                ("code_mode", True),
                ("features.multi_agent", True),
                ("agents.max_threads", 6),
            ),
        ),
        guest,
    )
    cfg = dict(codex_inv.staged_files)["config.toml"]
    assert 'model_reasoning_effort = "high"' in cfg
    assert 'verbosity = "low"' in cfg
    assert "[features]" in cfg
    assert "code_mode = true" in cfg
    assert "multi_agent = true" in cfg
    assert "[agents]" in cfg
    assert "max_threads = 6" in cfg
    for bad_key in (
        "mcp_servers.evil",
        "sandbox_mode",
        "approval_policy",
        "hooks.pre",
        "openai_base_url",
        "chatgpt_base_url",
        "model_provider",
        "model",
        "agents.model",
        "features.enable_mcp_apps",
        "features.network_proxy",
        "features.plugins",
    ):
        with pytest.raises(ForbiddenError) as exc_c:
            CodexHarnessDriver().prepare_invocation(_spec("codex", ((bad_key, "x"),)), guest)
        assert exc_c.value.code == "forbidden_harness_option"
    with pytest.raises(ValidationError):
        CodexHarnessDriver().prepare_invocation(
            _spec("codex", (("features", "x"), ("code_mode", True))), guest
        )

    # Claude: forwards safe `--flag=val` flags, blocks security overrides & flag injection
    claude_inv = ClaudeHarnessDriver().prepare_invocation(
        _spec("claude", (("effort", "high"), ("max_turns", 30), ("fallback_model", "sonnet"))),
        guest,
    )
    assert "--effort=high" in claude_inv.command
    assert "--max-turns=30" in claude_inv.command
    assert "--fallback-model=sonnet" in claude_inv.command
    for bad_key in (
        "mcp_config",
        "permission_mode",
        "allowed_tools",
        "settings",
        "model",
        "add_dir",
        "allow_dangerously_skip_permissions",
        "plugin_dir",
    ):
        with pytest.raises(ForbiddenError) as exc_cl:
            ClaudeHarnessDriver().prepare_invocation(_spec("claude", ((bad_key, "x"),)), guest)
        assert exc_cl.value.code == "forbidden_harness_option"
    with pytest.raises(ValidationError):
        ClaudeHarnessDriver().prepare_invocation(
            _spec("claude", (("effort", "--settings=/tmp/evil.json"),)), guest
        )

    # Gemini: forwards safe CLI flags, blocks security overrides & flag injection
    gem_inv = GeminiHarnessDriver().prepare_invocation(
        _spec("gemini", (("debug", True), ("checkpointing", True))), guest
    )
    assert "--debug" in gem_inv.command
    assert "--checkpointing" in gem_inv.command
    for bad_key in (
        "settings",
        "mcp_servers",
        "approval_mode",
        "yolo",
        "model",
        "allowed_mcp_server_names",
        "experimental_acp",
        "policy",
        "extension",
    ):
        with pytest.raises(ForbiddenError) as exc_g:
            GeminiHarnessDriver().prepare_invocation(_spec("gemini", ((bad_key, "x"),)), guest)
        assert exc_g.value.code == "forbidden_harness_option"
    with pytest.raises(ValidationError):
        GeminiHarnessDriver().prepare_invocation(
            _spec("gemini", (("debug", "--include-directories=/etc"),)), guest
        )

    # OCI defaults: 4g RAM, 4 CPU, 1024 PIDs, exec-capable 1g /tmp while keeping read-only + caps
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    oci = OciSandboxProvider(company_id="cmp_def", user="1000:1000")
    argv = oci.build_run_argv(
        container_name="sd-def-1",
        work_dir=tmp_path,
        command=("echo", "hi"),
        writable=True,
        network="none",
    )
    assert argv[argv.index("--memory") + 1] == "4g"
    assert argv[argv.index("--cpus") + 1] == "4"
    assert argv[argv.index("--pids-limit") + 1] == "1024"
    tmpfs_val = argv[argv.index("--tmpfs") + 1]
    assert tmpfs_val == "/tmp:rw,nosuid,nodev,size=1g"
    assert "noexec" not in tmpfs_val
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv


@pytest.mark.asyncio
async def test_resumable_harness_sessions_and_persistent_home_config_scrubbing(
    tmp_path: pathlib.Path,
) -> None:
    """Verify Codex/Claude/Gemini session capture, resume argv, injection guard, and home scrub."""
    import dataclasses

    from sourdough.domain.errors import ValidationError
    from sourdough.platform.harnesses.claude import ClaudeHarnessDriver
    from sourdough.platform.harnesses.codex import CodexHarnessDriver
    from sourdough.platform.harnesses.gemini import GeminiHarnessDriver
    from sourdough.platform.harnesses.registry import HarnessInvocation, HarnessRegistry
    from sourdough.platform.harnesses.runner import HarnessWorker
    from sourdough.platform.harnesses.usage import UsageAccumulator
    from sourdough.platform.secrets import SecretScrubber

    guest = GuestPaths(work_dir="/workspace", config_dir="/run/sourdough", tmp_dir="/tmp")

    def _mk(
        harness: str, *, persistent_home: bool = False, resume_session_id: str | None = None
    ) -> WorkerRunSpec:
        return WorkerRunSpec(
            run_id="run_sess_1",
            work_id="wrk_sess_1",
            agent_id="agt_1",
            agent_slug="eng",
            harness=harness,
            harness_options=(),
            model="gpt-6.2-sol",
            prompt="continue",
            work_dir=tmp_path,
            company_clone_dir=None,
            worker_plane_url="http://127.0.0.1:4311",
            mcp_token="mcp-tok",
            llm_proxy_token="llm-tok",
            llm_provider="openai",
            log_path=tmp_path / "sess.jsonl",
            timeout_seconds=60,
            trace_id="0" * 32,
            writable=True,
            internal_network="none",
            persistent_home=persistent_home,
            resume_session_id=resume_session_id,
        )

    # 1) Codex fresh persistent omits `--ephemeral`, fresh ephemeral includes it, resume uses
    #    `codex exec resume ... <session_id> -` without `--color never`
    codex = CodexHarnessDriver()
    inv_eph = codex.prepare_invocation(_mk("codex", persistent_home=False), guest)
    assert "--ephemeral" in inv_eph.command
    inv_pers = codex.prepare_invocation(_mk("codex", persistent_home=True), guest)
    assert "--ephemeral" not in inv_pers.command
    inv_res = codex.prepare_invocation(
        _mk("codex", persistent_home=True, resume_session_id="019b-thread-uuid"), guest
    )
    assert inv_res.command[:3] == ("codex", "exec", "resume")
    assert "019b-thread-uuid" in inv_res.command
    assert "--color" not in inv_res.command
    assert "--ephemeral" not in inv_res.command

    acc_c = UsageAccumulator()
    codex.parse_output_line('{"type":"thread.started","thread_id":"019b-thread-uuid"}', acc_c)
    assert acc_c.session_id == "019b-thread-uuid"

    # 2) Claude & Gemini capture session_id, pass `--resume=<id>`, and set CLAUDE_CONFIG_DIR
    claude = ClaudeHarnessDriver()
    inv_cl = claude.prepare_invocation(
        _mk("claude", persistent_home=True, resume_session_id="sess_cl_1"), guest
    )
    assert "--resume=sess_cl_1" in inv_cl.command
    assert dict(inv_cl.env).get("CLAUDE_CONFIG_DIR") == "/run/sourdough"
    assert inv_cl.writable_config_dir is True
    acc_cl = UsageAccumulator()
    claude.parse_output_line('{"type":"system","session_id":"sess_cl_1"}', acc_cl)
    assert acc_cl.session_id == "sess_cl_1"

    gemini = GeminiHarnessDriver()
    inv_gm = gemini.prepare_invocation(
        _mk("gemini", persistent_home=True, resume_session_id="sess_gm_1"), guest
    )
    assert "--resume=sess_gm_1" in inv_gm.command
    assert dict(inv_gm.env).get("GEMINI_CLI_HOME") == "/run/sourdough"
    assert inv_gm.writable_config_dir is True
    acc_gm = UsageAccumulator()
    gemini.parse_output_line('{"type":"init","session_id":"sess_gm_1"}', acc_gm)
    assert acc_gm.session_id == "sess_gm_1"

    # Untrusted malformed session_ids from stdout are ignored, and resume/session options blocked
    acc_bad = UsageAccumulator()
    codex.parse_output_line('{"type":"thread.started","thread_id":"--inject"}', acc_bad)
    claude.parse_output_line('{"type":"system","session_id":"../escape"}', acc_bad)
    gemini.parse_output_line('{"type":"init","session_id":"-evil"}', acc_bad)
    assert acc_bad.session_id is None
    for drv_opt, name, opt_key in (
        (claude, "claude", "resume"),
        (claude, "claude", "no_session_persistence"),
        (gemini, "gemini", "resume"),
        (gemini, "gemini", "session_id"),
    ):
        with pytest.raises(ForbiddenError):
            drv_opt.prepare_invocation(
                dataclasses.replace(_mk(name), harness_options=((opt_key, "x"),)), guest
            )

    # 3) Flag injection via crafted resume_session_id is hard-rejected across all drivers
    for drv, name in ((codex, "codex"), (claude, "claude"), (gemini, "gemini")):
        with pytest.raises(ValidationError) as exc_sid:
            drv.prepare_invocation(
                _mk(name, persistent_home=True, resume_session_id="--evil-flag"), guest
            )
        assert exc_sid.value.code == "invalid_session_id"

    # 4) Persistent `harness_home_dir` retains session files across runs while scrubbing staged
    #    ephemeral config files (`config.toml`, `auth.json`) on hibernate!
    company_dir = tmp_path / "co_home"
    work_dir = company_dir / "sandboxes" / "wrk_p1" / "repo"
    home_dir = company_dir / "sandboxes" / "wrk_p1" / "harness-home"
    work_dir.mkdir(parents=True)
    home_dir.mkdir(parents=True, mode=0o700)
    session_file = home_dir / "session.jsonl"

    class _EchoSessionDriver:
        driver_id = "echo_sess"
        default_provider = None

        def prepare_invocation(
            self, spec: WorkerRunSpec, guest_paths: GuestPaths
        ) -> HarnessInvocation:
            _ = spec
            target = f"{guest_paths.config_dir}/session.jsonl"
            return HarnessInvocation(
                command=(
                    "/bin/sh",
                    "-c",
                    f'echo kept-state >> {target!r}; echo \'{{"session_id":"sid_live_1"}}\'',
                ),
                staged_files=(("config.toml", "token = 'ephemeral'\n"), ("auth.json", "{}")),
                writable_config_dir=True,
            )

        def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
            if "sid_live_1" in line:
                acc.session_id = "sid_live_1"

    reg = HarnessRegistry({"echo_sess": _EchoSessionDriver()})
    worker = HarnessWorker(
        sandbox=HostOsSandboxProvider(company_dir=company_dir, is_production=False),
        scrubber=SecretScrubber(),
        registry=reg,
    )
    res = await worker.run(
        WorkerRunSpec(
            run_id="run_p1",
            work_id="wrk_p1",
            agent_id="agt_1",
            agent_slug="eng",
            harness="echo_sess",
            harness_options=(),
            model="test",
            prompt="go",
            work_dir=work_dir,
            company_clone_dir=None,
            worker_plane_url="http://127.0.0.1:4311",
            mcp_token="mcp-p1",
            llm_proxy_token=None,
            llm_provider=None,
            log_path=company_dir / "logs" / "run_p1.jsonl",
            timeout_seconds=30,
            trace_id="0" * 32,
            writable=True,
            harness_home_dir=home_dir,
            persistent_home=True,
        )
    )
    assert res.exit_code == 0
    assert res.session_id == "sid_live_1"
    # Session transcript persists on hibernate, while staged ephemeral configs are scrubbed!
    assert session_file.read_text(encoding="utf-8").strip() == "kept-state"
    assert not (home_dir / "config.toml").exists()
    assert not (home_dir / "auth.json").exists()


@pytest.mark.asyncio
async def test_hostile_harness_home_scrub_and_acp_resume_fail_closed(
    tmp_path: pathlib.Path,
) -> None:
    """Verify hostile chmod/dir/symlink swaps are scrubbed safely and ACP resume fails closed."""
    from unittest.mock import patch

    from sourdough.platform.harnesses.acp import run_acp_session
    from sourdough.platform.harnesses.runner import scrub_harness_home_ephemeral_files
    from sourdough.platform.harnesses.usage import UsageAccumulator

    home_dir = tmp_path / "harness-home"
    home_dir.mkdir(mode=0o700)
    session_file = home_dir / "session.jsonl"
    session_file.write_text("kept-state\n", encoding="utf-8")

    outside_victim = tmp_path / "outside_victim.txt"
    outside_victim.write_text("KEEP", encoding="utf-8")
    (home_dir / "auth.json").symlink_to(outside_victim)
    (home_dir / "config.toml").mkdir()
    (home_dir / "config.toml" / "nested").write_text("x", encoding="utf-8")
    home_dir.chmod(0o000)
    try:
        scrub_harness_home_ephemeral_files(home_dir)
        assert not (home_dir / "auth.json").exists()
        assert not (home_dir / "auth.json").is_symlink()
        assert not (home_dir / "config.toml").exists()
        assert outside_victim.read_text(encoding="utf-8") == "KEEP"
        assert session_file.read_text(encoding="utf-8").strip() == "kept-state"
    finally:
        home_dir.chmod(0o700)

    class _FailLoadConn:
        def __init__(self) -> None:
            self.new_session_called = False

        async def initialize(self, *, protocol_version: object) -> None:
            _ = protocol_version

        async def load_session(self, **kwargs: object) -> None:
            _ = kwargs
            raise RuntimeError("stale acp session")

        async def new_session(self, **kwargs: object) -> object:
            _ = kwargs
            self.new_session_called = True
            raise AssertionError("new_session must not run on failed load_session")

        async def close(self) -> None:
            return None

    fake_conn = _FailLoadConn()

    class _DummyProc:
        sandbox_id = "sb_acp"
        stdin = object()
        stdout = object()

    spec = WorkerRunSpec(
        run_id="run_acp_1",
        work_id="wrk_acp_1",
        agent_id="agt_1",
        agent_slug="eng",
        harness="acp_custom",
        harness_options=(),
        model="gpt-6.2-sol",
        prompt="delta",
        work_dir=tmp_path,
        company_clone_dir=None,
        worker_plane_url="http://127.0.0.1:4311",
        mcp_token="mcp-tok",
        llm_proxy_token=None,
        llm_provider=None,
        log_path=tmp_path / "run.jsonl",
        timeout_seconds=30,
        trace_id="0" * 32,
        writable=True,
        persistent_home=True,
        resume_session_id="acp_sess_1",
    )
    guest = GuestPaths(work_dir="/workspace", config_dir="/run/sourdough", tmp_dir="/tmp")
    with (
        patch("sourdough.platform.harnesses.acp.acp.connect_to_agent", return_value=fake_conn),
        pytest.raises(RuntimeError, match="stale acp session"),
    ):
        await run_acp_session(
            proc=_DummyProc(),  # type: ignore[arg-type]
            spec=spec,
            guest_paths=guest,
            acc=UsageAccumulator(),
            on_log=lambda _: None,
        )
    assert fake_conn.new_session_called is False

    # Non-resumable ACP agent (load_session=False) must NOT persist session_id across turns
    import types

    class _NoLoadConn:
        async def initialize(self, *, protocol_version: object) -> object:
            _ = protocol_version
            return types.SimpleNamespace(
                agent_capabilities=types.SimpleNamespace(load_session=False)
            )

        async def new_session(self, **kwargs: object) -> object:
            _ = kwargs
            return types.SimpleNamespace(session_id="acp_ephemeral_1")

        async def prompt(self, **kwargs: object) -> None:
            _ = kwargs

        async def close(self) -> None:
            return None

    acc_noload = UsageAccumulator()
    spec_fresh = WorkerRunSpec(
        run_id="run_acp_2",
        work_id="wrk_acp_2",
        agent_id="agt_1",
        agent_slug="eng",
        harness="acp_custom",
        harness_options=(),
        model="gpt-6.2-sol",
        prompt="full",
        work_dir=tmp_path,
        company_clone_dir=None,
        worker_plane_url="http://127.0.0.1:4311",
        mcp_token="mcp-tok",
        llm_proxy_token=None,
        llm_provider=None,
        log_path=tmp_path / "run2.jsonl",
        timeout_seconds=30,
        trace_id="0" * 32,
        writable=True,
        persistent_home=True,
        resume_session_id=None,
    )
    with patch("sourdough.platform.harnesses.acp.acp.connect_to_agent", return_value=_NoLoadConn()):
        await run_acp_session(
            proc=_DummyProc(),  # type: ignore[arg-type]
            spec=spec_fresh,
            guest_paths=guest,
            acc=acc_noload,
            on_log=lambda _: None,
        )
    assert acc_noload.session_id is None


@pytest.mark.asyncio
async def test_acp_usage_update_ignored_and_prompt_usage_recorded(
    tmp_path: pathlib.Path,
) -> None:
    """ACP `UsageUpdate.used` (context size) is ignored; `PromptResponse.usage` is recorded."""
    import types
    from unittest.mock import patch

    from acp import schema as acp_schema

    from sourdough.platform.harnesses.acp import _HeadlessAcpClient, run_acp_session
    from sourdough.platform.harnesses.usage import UsageAccumulator

    acc_usage = UsageAccumulator()
    client = _HeadlessAcpClient(acc_usage, lambda _: None)
    await client.session_update(
        "acp_u_1",
        acp_schema.UsageUpdate(used=128_000, size=200_000),
    )
    assert acc_usage.input_tokens == 0
    assert acc_usage.output_tokens == 0
    assert acc_usage.saw_usage_event is False

    class _DummyProc:
        sandbox_id = "sb_acp_u"
        stdin = object()
        stdout = object()

    class _UsageConn:
        async def initialize(self, *, protocol_version: object) -> object:
            _ = protocol_version
            return types.SimpleNamespace(
                agent_capabilities=types.SimpleNamespace(load_session=True)
            )

        async def new_session(self, **kwargs: object) -> object:
            _ = kwargs
            return types.SimpleNamespace(session_id="acp_usage_1")

        async def prompt(self, **kwargs: object) -> acp_schema.PromptResponse:
            _ = kwargs
            return acp_schema.PromptResponse(
                stop_reason="end_turn",
                usage=acp_schema.Usage(
                    total_tokens=1650,
                    input_tokens=1200,
                    output_tokens=300,
                    thought_tokens=150,
                ),
            )

        async def close(self) -> None:
            return None

    spec = WorkerRunSpec(
        run_id="run_acp_u",
        work_id="wrk_acp_u",
        agent_id="agt_1",
        agent_slug="eng",
        harness="acp_custom",
        harness_options=(),
        model="gpt-4o",
        prompt="full",
        work_dir=tmp_path,
        company_clone_dir=None,
        worker_plane_url="http://127.0.0.1:4311",
        mcp_token="mcp-tok",
        llm_proxy_token=None,
        llm_provider="openai",
        log_path=tmp_path / "run_u.jsonl",
        timeout_seconds=30,
        trace_id="0" * 32,
        writable=True,
        persistent_home=True,
        resume_session_id=None,
    )
    guest = GuestPaths(work_dir="/workspace", config_dir="/run/sourdough", tmp_dir="/tmp")
    acc_prompt = UsageAccumulator()
    with patch("sourdough.platform.harnesses.acp.acp.connect_to_agent", return_value=_UsageConn()):
        await run_acp_session(
            proc=_DummyProc(),  # type: ignore[arg-type]
            spec=spec,
            guest_paths=guest,
            acc=acc_prompt,
            on_log=lambda _: None,
        )
    assert acc_prompt.session_id == "acp_usage_1"
    assert acc_prompt.saw_usage_event is True
    assert acc_prompt.usage_priceable is True
    assert acc_prompt.input_tokens == 1200
    assert acc_prompt.cached_input_tokens == 0
    assert acc_prompt.output_tokens == 450

    worker = HarnessWorker(sandbox=_CaptureMountSandbox(), scrubber=SecretScrubber())
    u_fresh, c_fresh, b_fresh = worker._resolve_cost(
        spec,
        acc_prompt.to_usage(),
        provider="openai",
        killed=False,
        saw_usage=acc_prompt.saw_usage_event,
        usage_priceable=acc_prompt.usage_priceable,
    )
    assert u_fresh.input_tokens == 1200
    assert b_fresh == "harness_reported"
    assert isinstance(c_fresh, int)
    assert c_fresh > 0

    # ACP cached_read_tokens / cached_write_tokens have undeclared inclusive-vs-disjoint
    # semantics, and resumed sessions may return cumulative usage; both stay honestly unpriced.
    from sourdough.platform.harnesses.acp import _record_prompt_usage
    from sourdough.platform.harnesses.claude import ClaudeHarnessDriver

    acc_cached_small = UsageAccumulator()
    _record_prompt_usage(
        acc_cached_small,
        acp_schema.PromptResponse(
            stop_reason="end_turn",
            usage=acp_schema.Usage(
                total_tokens=1650,
                input_tokens=1000,
                output_tokens=400,
                cached_read_tokens=250,
                cached_write_tokens=100,
            ),
        ),
    )
    assert acc_cached_small.input_tokens == 1000
    assert acc_cached_small.cached_input_tokens == 250
    assert acc_cached_small.cache_write_tokens == 100
    assert acc_cached_small.usage_priceable is False
    _, c_ambig, b_ambig = worker._resolve_cost(
        spec,
        acc_cached_small.to_usage(),
        provider="openai",
        killed=False,
        saw_usage=acc_cached_small.saw_usage_event,
        usage_priceable=acc_cached_small.usage_priceable,
    )
    assert c_ambig is None
    assert b_ambig == "unpriced_tokens"

    acc_resumed = UsageAccumulator()
    _record_prompt_usage(
        acc_resumed,
        acp_schema.PromptResponse(
            stop_reason="end_turn",
            usage=acp_schema.Usage(total_tokens=5000, input_tokens=4000, output_tokens=1000),
        ),
        resumed=True,
    )
    assert acc_resumed.saw_usage_event is False
    assert acc_resumed.input_tokens == 0
    assert acc_resumed.usage_priceable is False
    _, c_res, b_res = worker._resolve_cost(
        spec,
        acc_resumed.to_usage(),
        provider="openai",
        killed=False,
        saw_usage=acc_resumed.saw_usage_event,
        usage_priceable=acc_resumed.usage_priceable,
    )
    assert c_res is None
    assert b_res == "unpriced_tokens"

    acc_zero = UsageAccumulator()
    _record_prompt_usage(
        acc_zero,
        acp_schema.PromptResponse(
            stop_reason="end_turn",
            usage=acp_schema.Usage(total_tokens=0, input_tokens=0, output_tokens=0),
        ),
    )
    assert acc_zero.saw_usage_event is False

    # Pricing stays strict on invalid TokenUsage while Claude CLI normalizes disjoint Anthropic
    # cache tokens accurately.
    with pytest.raises(ValueError, match="cache_read_tokens"):
        calculate_cost_micros(
            model="gpt-4o",
            provider="openai",
            usage=TokenUsage(input_tokens=10, cached_input_tokens=500, output_tokens=5),
            exact_source=False,
        )
    acc_claude = UsageAccumulator()
    ClaudeHarnessDriver().parse_output_line(
        '{"type":"result","usage":{"input_tokens":100,"cache_read_input_tokens":50000,'
        '"cache_creation_input_tokens":2000,"output_tokens":250}}',
        acc_claude,
    )
    assert acc_claude.input_tokens == 52_100
    assert acc_claude.cached_input_tokens == 50_000
    assert acc_claude.cache_write_tokens == 2_000
    cl_micros, cl_basis = calculate_cost_micros(
        model="claude-3-5-haiku-latest",
        provider="anthropic",
        usage=acc_claude.to_usage(),
        cache_write_tokens=acc_claude.cache_write_tokens,
        exact_source=False,
    )
    assert cl_basis == "harness_reported"
    assert cl_micros == 7_080

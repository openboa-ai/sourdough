"""Real-substrate contract tests for L1 `platform/containment.py`."""

from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
import stat
import sys
import tempfile

import pytest

from sourdough.domain.errors import ForbiddenError, InvariantError, ValidationError
from sourdough.platform.containment import (
    HostOsSandboxProvider,
    OciSandboxProvider,
    _clean_env,
    _exec_bounded,
    _sensitive_home_paths,
)


async def test_exec_bounded_preserves_timeout_diagnostics_and_handles_cancel(
    tmp_path: pathlib.Path,
) -> None:
    # Output above 128 KiB is bounded cleanly without OOM.
    big = await _exec_bounded(
        (sys.executable, "-c", "print('A' * 250000)"),
        cwd=tmp_path,
        env=_clean_env(None),
        timeout_seconds=15,
    )
    assert big.exit_code == 0
    assert "...[truncated]" in big.stdout

    # Timeout preserves flushed diagnostics collected before deadline.
    timed = await _exec_bounded(
        (sys.executable, "-c", "import time; print('before timeout', flush=True); time.sleep(30)"),
        cwd=tmp_path,
        env=_clean_env(None),
        timeout_seconds=1,
    )
    assert timed.timed_out is True
    assert timed.exit_code == -9
    assert "before timeout" in timed.stdout

    # Cancellation cleanly terminates running subprocess instead of leaking.
    task = asyncio.create_task(
        _exec_bounded(
            (sys.executable, "-c", "import time; time.sleep(30)"),
            cwd=tmp_path,
            env=_clean_env(None),
            timeout_seconds=30,
        )
    )
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_containment_host_sandbox_and_oci_argv(tmp_path: pathlib.Path) -> None:
    company_dir = tmp_path / "company"
    work_dir = company_dir / "clones" / "ses_1"
    company_dir.mkdir()
    work_dir.mkdir(parents=True)
    secret_file = company_dir / "vault.key"
    secret_file.write_text("SECRET_KEY_BYTES", encoding="utf-8")

    # HostOsSandboxProvider ALWAYS fails closed when ENV=production.
    with pytest.raises(ForbiddenError):
        HostOsSandboxProvider(company_dir=company_dir, is_production=True)

    has_host_sandbox = sys.platform == "darwin" or shutil.which("bwrap") is not None
    if has_host_sandbox:
        provider = HostOsSandboxProvider(company_dir=company_dir, is_production=False)
        ok = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(sys.executable, "-c", "print('hello-sandbox')"),
            timeout_seconds=15,
        )
        assert ok.exit_code == 0
        assert "hello-sandbox" in ok.stdout

        # Executables inside work_dir are permitted while <company_dir> stays denied.
        script = work_dir / "run_check.sh"
        script.write_text("#!/bin/sh\necho exec-ok\n", encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        exec_ok = await provider.run_airgapped_command(
            work_dir=work_dir, command=(str(script),), timeout_seconds=15
        )
        assert exec_ok.exit_code == 0
        assert "exec-ok" in exec_ok.stdout

        # Reading, writing, stat'ing <company_dir>/vault.key AND listing <company_dir> MUST fail!
        denied_r = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(sys.executable, "-c", f"open({str(secret_file)!r}).read()"),
            timeout_seconds=15,
        )
        assert denied_r.exit_code != 0
        denied_w = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(sys.executable, "-c", f"open({str(secret_file)!r}, 'w').write('pwn')"),
            timeout_seconds=15,
        )
        assert denied_w.exit_code != 0
        denied_stat = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(sys.executable, "-c", f"import os; os.stat({str(secret_file)!r})"),
            timeout_seconds=15,
        )
        assert denied_stat.exit_code != 0
        if sys.platform == "darwin":
            denied_ls = await provider.run_airgapped_command(
                work_dir=work_dir,
                command=(sys.executable, "-c", f"import os; os.listdir({str(company_dir)!r})"),
                timeout_seconds=15,
            )
            assert denied_ls.exit_code != 0
        # Ancestor metadata canonicalize inside work_dir succeeds on macOS & Linux.
        canon_ok = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(
                sys.executable,
                "-c",
                f"import pathlib; print(pathlib.Path({str(work_dir)!r}).resolve())",
            ),
            timeout_seconds=15,
        )
        assert canon_ok.exit_code == 0
        assert secret_file.read_text(encoding="utf-8") == "SECRET_KEY_BYTES"

        with pytest.raises(ForbiddenError):
            provider.wrap_command(
                work_dir=company_dir, command=("true",), allow_network=False, writable=True
            )
        with pytest.raises(ForbiddenError):
            provider.wrap_command(
                work_dir=tmp_path, command=("true",), allow_network=False, writable=True
            )
        rw_home = tmp_path / "ephemeral_rw"
        rw_home.mkdir()
        (rw_home / "seed.txt").write_text("seed-ok", encoding="utf-8")
        rw_wrapped = provider.wrap_command(
            work_dir=work_dir,
            command=(
                sys.executable,
                "-c",
                (
                    f"import pathlib; p=pathlib.Path({str(rw_home)!r}); "
                    "assert (p/'seed.txt').read_text()=='seed-ok'; "
                    "(p/'out.txt').write_text('rw-ok')"
                ),
            ),
            allow_network=False,
            writable=True,
            extra_rw_paths=(rw_home,),
        )
        rw_res = await _exec_bounded(
            rw_wrapped, cwd=work_dir, env=_clean_env(None), timeout_seconds=15
        )
        assert rw_res.exit_code == 0
        assert (rw_home / "out.txt").read_text(encoding="utf-8") == "rw-ok"
        # Review mode (`writable=False`): /tmp writes succeed while work_dir writes fail.
        rev_wrapped = provider.wrap_command(
            work_dir=work_dir,
            command=(
                sys.executable,
                "-c",
                (
                    "import pathlib, tempfile; "
                    "p = pathlib.Path(tempfile.mktemp(dir='/tmp')); "
                    "p.write_text('ok'); p.unlink(); print('TMP_OK'); "
                    f"open({str(work_dir / 'blocked.txt')!r}, 'w').write('no')"
                ),
            ),
            allow_network=False,
            writable=False,
        )
        rev_res = await _exec_bounded(
            rev_wrapped, cwd=work_dir, env=_clean_env(None), timeout_seconds=15
        )
        assert "TMP_OK" in rev_res.stdout
        assert rev_res.exit_code != 0
        assert not (work_dir / "blocked.txt").exists()
        # Even when work_dir itself sits directly under /tmp outside company_dir, review mode
        # MUST still deny writes into work_dir (and extra_ro_paths).
        tmp_work = pathlib.Path(tempfile.mkdtemp(prefix="sd-rev-tmp-", dir="/tmp"))
        try:
            rev_tmp_wrapped = provider.wrap_command(
                work_dir=tmp_work,
                command=(
                    sys.executable,
                    "-c",
                    f"open({str(tmp_work / 'blocked.txt')!r}, 'w').write('no')",
                ),
                allow_network=False,
                writable=False,
            )
            rev_tmp_res = await _exec_bounded(
                rev_tmp_wrapped, cwd=tmp_work, env=_clean_env(None), timeout_seconds=15
            )
            assert rev_tmp_res.exit_code != 0
            assert not (tmp_work / "blocked.txt").exists()
        finally:
            shutil.rmtree(tmp_work, ignore_errors=True)
        # Sensitive $HOME credential dirs are enumerated safely (and symlink-to-HOME is ignored).
        fake_home = tmp_path / "fake_home"
        fake_home.mkdir()
        (fake_home / ".ssh").mkdir()
        (fake_home / ".aws").symlink_to(fake_home)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(pathlib.Path, "home", classmethod(lambda _cls: fake_home))
            denied_creds = _sensitive_home_paths(company_dir, work_dir, (), ())
        assert (fake_home / ".ssh").resolve() in denied_creds
        assert fake_home.resolve() not in denied_creds

        with pytest.raises(ForbiddenError):
            provider.wrap_command(
                work_dir=work_dir,
                command=("true",),
                allow_network=False,
                writable=True,
                extra_rw_paths=(company_dir,),
            )
        with pytest.raises(ValidationError):
            await provider.run_airgapped_command(
                work_dir=work_dir,
                command=("true",),
                timeout_seconds=5,
                env={"DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib"},
            )
    else:
        # On Linux hosts without bwrap, HostOsSandboxProvider MUST fail closed (never fall back).
        with pytest.raises(InvariantError):
            HostOsSandboxProvider(company_dir=company_dir, is_production=False)

    # Verify OciSandboxProvider hardened flags, non-root UID, --log-driver=none, key-only -e.
    if shutil.which("docker"):
        for bad_user in ("0", "00", "0000:65532", "65532:00", "root", "65532:root"):
            with pytest.raises(ForbiddenError):
                OciSandboxProvider(company_id="cmp_test", user=bad_user)
        for bad_flag_user in ("-u", "-0:1000"):
            with pytest.raises(ValidationError):
                OciSandboxProvider(company_id="cmp_test", user=bad_flag_user)
        oci = OciSandboxProvider(company_id="cmp_test")
        with pytest.raises(ForbiddenError):
            oci.build_worker_argv(
                container_name="sd-test",
                clone_dir=work_dir,
                internal_network="host",
                command=("python3", "-c", "print(1)"),
                writable=False,
            )
        cfg_file = tmp_path / "claude-mcp.json"
        cfg_file.write_text("{}", encoding="utf-8")
        argv = oci.build_worker_argv(
            container_name="sd-test",
            clone_dir=work_dir,
            internal_network="none",
            command=("python3", "-c", "print(1)"),
            writable=False,
            env={"SOURDOUGH_MCP_TOKEN": "super-secret-tok"},
            extra_ro_mounts=((cfg_file, "/run/sourdough/claude-mcp.json"),),
        )
        assert any(
            f"source={cfg_file.resolve()},target=/run/sourdough/claude-mcp.json,readonly" in arg
            for arg in argv
        )
        # Reject mount traversal, non-/run/sourdough targets, duplicates, and docker env hijack.
        for bad_target in ("/etc/passwd", "/run/sourdough/../etc/passwd", "/run/sourdough/"):
            with pytest.raises(ValidationError):
                oci.build_worker_argv(
                    container_name="sd-test",
                    clone_dir=work_dir,
                    internal_network="none",
                    command=("python3", "-c", "print(1)"),
                    writable=False,
                    extra_ro_mounts=((cfg_file, bad_target),),
                )
        with pytest.raises(ValidationError):
            oci.build_worker_argv(
                container_name="sd-test",
                clone_dir=work_dir,
                internal_network="none",
                command=("python3", "-c", "print(1)"),
                writable=False,
                extra_ro_mounts=(
                    (cfg_file, "/run/sourdough/a.json"),
                    (cfg_file, "/run/sourdough/a.json"),
                ),
            )
        for bad_env_key in (
            "DOCKER_HOST",
            "DOCKER_CONFIG",
            "PATH",
            "HOME",
            "TMPDIR",
            "HTTP_PROXY",
            "GODEBUG",
            "SSLKEYLOGFILE",
        ):
            with pytest.raises(ValidationError):
                oci.build_worker_argv(
                    container_name="sd-test",
                    clone_dir=work_dir,
                    internal_network="none",
                    command=("python3", "-c", "print(1)"),
                    writable=False,
                    env={bad_env_key: "hijack"},
                )
        # All three harnesses' proxy env vars (incl. GOOGLE_GEMINI_BASE_URL) pass OCI validation.
        launch_argv, _, _ = oci.prepare_worker_launch(
            session_id="ses_gemini_proxy_1234",
            work_dir=work_dir,
            command=("gemini",),
            worker_env={
                "OPENAI_BASE_URL": "http://172.18.0.1:4311/llm-proxy/openai/v1",
                "ANTHROPIC_BASE_URL": "http://172.18.0.1:4311/llm-proxy/anthropic",
                "GOOGLE_GEMINI_BASE_URL": "http://172.18.0.1:4311/llm-proxy/google",
                "GEMINI_API_KEY": "tok",
            },
            writable=True,
            internal_network="none",
        )
        assert "GOOGLE_GEMINI_BASE_URL" in launch_argv
        expected_user = (
            f"{os.getuid()}:{os.getgid()}"
            if (os.getuid() > 0 and os.getgid() > 0)
            else "65532:65532"
        )
        assert "--log-driver=none" in argv
        assert "--user" in argv
        assert expected_user in argv
        assert "--network" in argv
        assert "--read-only" in argv
        assert "--cap-drop=ALL" in argv
        assert "--security-opt=no-new-privileges" in argv
        assert "--mount" in argv
        assert "-e" in argv
        assert "SOURDOUGH_MCP_TOKEN" in argv
        assert all("super-secret-tok" not in arg for arg in argv)


async def test_oci_reap_orphans_fails_honestly_when_docker_errors(
    tmp_path: pathlib.Path,
) -> None:
    fake_docker = tmp_path / "fake-docker"
    fake_docker.write_text("#!/bin/sh\necho 'daemon unreachable' >&2\nexit 1\n", encoding="utf-8")
    fake_docker.chmod(0o755)
    oci = OciSandboxProvider(
        company_id="cmp_reap_err", image="sourdough-agent:test", docker_bin=str(fake_docker)
    )
    with pytest.raises(InvariantError, match="daemon unreachable"):
        await oci.reap_orphans()


async def test_oci_verify_network_enforces_docker_internal_flag(tmp_path: pathlib.Path) -> None:
    fake_docker = tmp_path / "fake-docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "network" ] && [ "$2" = "inspect" ]; then\n'
        '  case "$6" in\n'
        '    ok-net) echo "true"; exit 0 ;;\n'
        '    open-net) echo "false"; exit 0 ;;\n'
        '    *) echo "no such network" >&2; exit 1 ;;\n'
        "  esac\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    oci = OciSandboxProvider(
        company_id="cmp_net", image="sourdough-agent:local", docker_bin=str(fake_docker)
    )
    await oci.verify_network("none")
    await oci.verify_network("ok-net")
    with pytest.raises(ForbiddenError) as exc_open:
        await oci.verify_network("open-net")
    assert exc_open.value.code == "oci_network_not_internal"
    with pytest.raises(InvariantError) as exc_miss:
        await oci.verify_network("missing-net")
    assert exc_miss.value.code == "oci_network_inspect_failed"


async def test_container_sandbox_provider_production_gate_readonly_and_hardening(
    tmp_path: pathlib.Path,
) -> None:
    import pwd
    import stat

    from sourdough.company.session_ops import remove_path_sync
    from sourdough.platform.containment import ContainerSandboxProvider

    cdir = tmp_path / "company"
    cdir.mkdir()
    (cdir / "host.token").write_text("x" * 64, encoding="ascii")
    (cdir / "clones").mkdir()
    (cdir / "staging").mkdir()
    work_dir = cdir / "clones" / "ses_1"
    work_dir.mkdir()
    (work_dir / "note.txt").write_text("hello", encoding="utf-8")

    # 1. Production hard-rejects ContainerSandboxProvider.
    with pytest.raises(ForbiddenError) as exc_prod:
        ContainerSandboxProvider(company_dir=cdir, is_production=True, worker_user="1000:1000")
    assert exc_prod.value.code == "container_sandbox_forbidden_in_production"

    # 2. Missing, root, malformed, unknown, same-UID, or non-root-server worker_user fails closed.
    for bad_user in (None, "", "  ", "root", "0", "0:0", "1000:0", "nonexistent-user-xyz-999"):
        with pytest.raises((ForbiddenError, ValidationError)):
            ContainerSandboxProvider(company_dir=cdir, is_production=False, worker_user=bad_user)

    cur_pw = pwd.getpwuid(os.getuid())
    distinct_uid = cur_pw.pw_uid if cur_pw.pw_uid != 0 else 65534
    distinct_gid = cur_pw.pw_gid if cur_pw.pw_gid != 0 else 65534
    if os.geteuid() != 0:
        with pytest.raises(ForbiddenError) as exc_same:
            ContainerSandboxProvider(
                company_dir=cdir,
                is_production=False,
                worker_user=f"{cur_pw.pw_uid}:{cur_pw.pw_gid}",
            )
        assert exc_same.value.code == "container_distinct_worker_uid_required"
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "sourdough.platform.containment._resolve_worker_identity",
                lambda _u: (distinct_uid + 1, distinct_gid, "worker", "/tmp"),
            )
            with pytest.raises(ForbiddenError) as exc_root:
                ContainerSandboxProvider(
                    company_dir=cdir, is_production=False, worker_user="worker"
                )
            assert exc_root.value.code == "container_worker_user_requires_root"

    # 3. Root server + distinct unprivileged worker enforces ownership check, hardening, RO review
    #    + safe.directory, and 1-session serialization.
    chowned: list[tuple[int, int]] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "geteuid", lambda: 0)
        mp.setattr(
            "sourdough.platform.containment._resolve_worker_identity",
            lambda _u: (distinct_uid, distinct_gid, "worker", "/home/worker"),
        )
        mp.setattr(os, "fchown", lambda _fd, u, g: chowned.append((u, g)))
        mp.setattr(os, "chown", lambda *_a, **_kw: chowned.append((distinct_uid, distinct_gid)))
        sb = ContainerSandboxProvider(company_dir=cdir, is_production=False, worker_user="worker")
        assert sb.is_oci is False
        assert sb.subprocess_user_group == (distinct_uid, distinct_gid)

        # Non-server-owned company_dir fails closed with company_dir_ownership_mismatch.
        if os.getuid() != 0:
            with pytest.raises(ForbiddenError) as exc_own:
                sb._harden_company_dir()
            assert exc_own.value.code == "company_dir_ownership_mismatch"
            mp.setattr(os, "geteuid", os.getuid)

        with pytest.raises(ForbiddenError):
            sb.prepare_worker_launch(
                session_id="ses_bad",
                work_dir=cdir,
                command=[sys.executable, "-c", "pass"],
                worker_env={},
                writable=True,
            )

        argv, env, sid = sb.prepare_worker_launch(
            session_id="ses_1",
            work_dir=work_dir,
            command=[sys.executable, "-c", "print('ok')"],
            worker_env={"SOURDOUGH_MCP_TOKEN": "t"},
            writable=False,
        )
        assert sid is None
        assert argv[0] == sys.executable
        assert env["SOURDOUGH_MCP_TOKEN"] == "t"
        assert env["USER"] == "worker"
        assert env["HOME"] == "/home/worker"
        assert env["GIT_CONFIG_COUNT"] == "1"
        assert env["GIT_CONFIG_KEY_0"] == "safe.directory"
        assert env["GIT_CONFIG_VALUE_0"] == str(work_dir.resolve())
        assert chowned == []
        assert stat.S_IMODE(cdir.lstat().st_mode) == 0o711
        assert stat.S_IMODE((cdir / "clones").lstat().st_mode) == 0o711
        assert stat.S_IMODE((cdir / "host.token").lstat().st_mode) == 0o600
        assert (stat.S_IMODE((work_dir / "note.txt").lstat().st_mode) & 0o222) == 0
        assert (stat.S_IMODE(work_dir.lstat().st_mode) & 0o222) == 0

        # Concurrent second session is rejected fail-closed until ses_1 is released!
        rw_dir = cdir / "clones" / "ses_rw"
        rw_dir.mkdir()
        (rw_dir / "a.txt").write_text("hi", encoding="utf-8")
        assert sb.max_concurrent_sessions == 1
        with pytest.raises(ForbiddenError) as exc_conc:
            sb.prepare_worker_launch(
                session_id="ses_rw",
                work_dir=rw_dir,
                command=[sys.executable, "-c", "pass"],
                worker_env={},
                writable=True,
            )
        assert exc_conc.value.code == "container_concurrent_session_forbidden"
        sb.release_session("ses_1")

        # Writable standard launch succeeds after ses_1 release, chowns bottom-up, no safe.dir.
        _, rw_env, _ = sb.prepare_worker_launch(
            session_id="ses_rw",
            work_dir=rw_dir,
            command=[sys.executable, "-c", "pass"],
            worker_env={},
            writable=True,
        )
        sb.release_session("ses_rw")
        assert "GIT_CONFIG_COUNT" not in rw_env
        assert stat.S_IMODE(rw_dir.lstat().st_mode) == 0o700
        assert (distinct_uid, distinct_gid) in chowned

    # remove_path_sync cleanly removes read-only review clone trees (and 0000 subdirs) without
    # following external symlinks!
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("keep", encoding="utf-8")
    outside.chmod(0o600)
    remove_path_sync(work_dir)
    assert not work_dir.exists()
    locked_dir = cdir / "clones" / "ses_locked"
    (locked_dir / "nested").mkdir(parents=True)
    (locked_dir / "nested" / "f.txt").write_text("x", encoding="utf-8")
    (locked_dir / "escape").symlink_to(outside)
    (locked_dir / "nested").chmod(0o000)
    remove_path_sync(locked_dir)
    assert not locked_dir.exists()
    assert outside.read_text(encoding="utf-8") == "keep"
    assert stat.S_IMODE(outside.lstat().st_mode) == 0o600

    # Verify iterative remove_path_sync cleans deeply nested trees without RecursionError.
    deep_root = cdir / "clones" / "ses_deep"
    cur_d = deep_root
    for idx in range(150):
        cur_d = cur_d / f"d{idx}"
    cur_d.mkdir(parents=True)
    (cur_d / "leaf.txt").write_text("ok", encoding="utf-8")
    old_limit = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(120)
        remove_path_sync(deep_root)
    finally:
        sys.setrecursionlimit(old_limit)
    assert not deep_root.exists()

    # Verify _exec_bounded and run_airgapped_command drop UID/GID with extra_groups=[] and reap
    # the check process group even on normal completion.
    captured_kwargs: list[dict[str, object]] = []
    killed_pgids: list[int] = []

    class _FakeProc:
        pid = 51001
        returncode = 0
        stdout = None
        stderr = None

        async def wait(self) -> int:
            return 0

    async def _fake_exec(*_args: object, **kwargs: object) -> _FakeProc:
        captured_kwargs.append(dict(kwargs))
        return _FakeProc()

    chk_dir = cdir / "staging" / "chk_1"
    chk_dir.mkdir()
    check_uid, check_gid = sb.check_user_group
    assert check_uid not in {0, distinct_uid}
    assert check_gid not in {0, distinct_gid}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "fchown", lambda _fd, _u, _g: None)
        mp.setattr(os, "chown", lambda *_a, **_kw: None)
        mp.setattr(os, "killpg", lambda pg, _sig: killed_pgids.append(pg))
        mp.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        res_chk = await sb.run_airgapped_command(
            work_dir=chk_dir,
            command=[sys.executable, "-c", "print('checked')"],
            timeout_seconds=10,
        )
    assert res_chk.exit_code == 0
    assert 51001 in killed_pgids
    assert stat.S_IMODE(chk_dir.lstat().st_mode) == 0o700
    assert captured_kwargs[-1]["user"] == check_uid
    assert captured_kwargs[-1]["group"] == check_gid
    assert captured_kwargs[-1]["extra_groups"] == []

    # Verify startup reap_orphans verifies (pid, starttime) against PID reuse while killing marked
    # /proc orphans and ignoring unrelated UIDs.
    fake_proc = tmp_path / "fake_proc"

    def stat_line(pid_i: int, st_i: int) -> str:
        return f"{pid_i} (worker) S " + " ".join(["0"] * 18) + f" {st_i} 0\n"

    for pid_str, uid_val, st_val, env_bytes in (
        ("42001", distinct_uid, 7777, b"PATH=/usr/bin\x00"),
        (
            "42002",
            check_uid,
            8888,
            f"SOURDOUGH_CONTAINER_COMPANY_ID={sb._company_marker}\x00".encode(),
        ),
        ("42003", 99999, 9999, f"SOURDOUGH_CONTAINER_COMPANY_ID={sb._company_marker}\x00".encode()),
        ("42004", distinct_uid, 5555, b"PATH=/usr/bin\x00"),
    ):
        pdir = fake_proc / pid_str
        pdir.mkdir(parents=True)
        (pdir / "status").write_text(f"Uid:\t{uid_val}\t{uid_val}\t{uid_val}\t{uid_val}\n")
        (pdir / "stat").write_text(stat_line(int(pid_str), st_val))
        (pdir / "environ").write_bytes(env_bytes)
    sb._pids_file().write_text("42001 7777\n42004 1111\n", encoding="ascii")
    killed_pids: list[int] = []

    def _record_kill(pid: int) -> bool:
        killed_pids.append(pid)
        return True

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sourdough.platform.containment._PROC_ROOT", fake_proc)
        mp.setattr("sourdough.platform.containment._kill_pid_or_pgid", _record_kill)
        reaped = await sb.reap_orphans()
    assert reaped == 2
    assert set(killed_pids) == {42001, 42002}
    assert not sb._pids_file().exists()

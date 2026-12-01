"""Host CLI runtime probe and isolated 0o700 CLI home paths (Agent Zone, zero Vault/SQLite)."""

from __future__ import annotations

import os
import pwd
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLI_AUTH_FILES: dict[str, tuple[str, ...]] = {
    "codex": ("auth.json", "credentials.json"),
    "gemini": ("oauth_creds.json", ".gemini/oauth_creds.json", "credentials.json"),
}


def _user_home() -> Path:
    return Path(pwd.getpwuid(os.geteuid()).pw_dir)


def default_codex_home() -> Path:
    return _user_home() / "Library/Application Support/Sourdough/Codex"


def default_gemini_home() -> Path:
    return _user_home() / "Library/Application Support/Sourdough/Gemini"


def ensure_isolated_cli_home(path: Path) -> Path:
    """Create and verify a private 0o700 host CLI home directory (never following symlinks)."""
    target = path.absolute()
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(target)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"CLI home must be a non-symlink directory: {target}")
    os.chmod(target, 0o700)
    return target


def agent_cli_runtime_dir(
    desk_root: Path, adapter_kind: Literal["codex", "gemini"]
) -> Path:
    """Return per-agent isolated 0o700 CLI runtime dir under <desk_root>/.harness/runtime/<adapter>."""
    if adapter_kind not in ("codex", "gemini"):
        raise ValueError(f"Unsupported CLI adapter kind: {adapter_kind!r}")
    root = ensure_isolated_cli_home(desk_root)
    harness = ensure_isolated_cli_home(root / ".harness")
    runtime = ensure_isolated_cli_home(harness / "runtime")
    return ensure_isolated_cli_home(runtime / adapter_kind)


def seed_cli_auth_readonly(
    host_auth_dir: Path,
    agent_runtime_dir: Path,
    *,
    adapter_kind: Literal["codex", "gemini"],
) -> list[str]:
    """Safely copy allowlisted host CLI auth files into an agent's runtime dir (0o600, O_NOFOLLOW).

    Rejects symlinks and hardlinks (st_nlink > 1); never copies settings.json, logs, or foreign sessions.
    """
    candidates = _CLI_AUTH_FILES.get(adapter_kind, ())
    if (
        not host_auth_dir.exists()
        or host_auth_dir.is_symlink()
        or not host_auth_dir.is_dir()
    ):
        return []
    target_root = ensure_isolated_cli_home(agent_runtime_dir)
    copied: list[str] = []
    for rel in candidates:
        src = host_auth_dir / rel
        if not src.exists():
            continue
        try:
            src_info = os.lstat(src)
        except OSError:
            continue
        if (
            stat.S_ISLNK(src_info.st_mode)
            or not stat.S_ISREG(src_info.st_mode)
            or src_info.st_nlink > 1
            or src_info.st_size <= 0
            or src_info.st_size > 1_048_576
        ):
            continue
        try:
            sfd = os.open(src, os.O_RDONLY | _O_NOFOLLOW)
        except OSError:
            continue
        try:
            sfinfo = os.fstat(sfd)
            if not stat.S_ISREG(sfinfo.st_mode) or sfinfo.st_nlink > 1:
                continue
            chunks: list[bytes] = []
            while True:
                buf = os.read(sfd, 65_536)
                if not buf:
                    break
                chunks.append(buf)
            raw = b"".join(chunks)
        finally:
            os.close(sfd)
        if not raw:
            continue

        dst = target_root / rel
        ensure_isolated_cli_home(dst.parent)
        if dst.is_symlink():
            dst.unlink(missing_ok=True)
        tmp = dst.parent / f".{dst.name}.seed.{os.getpid()}"
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink(missing_ok=True)
        dfd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | _O_NOFOLLOW, 0o600)
        try:
            os.write(dfd, raw)
            os.fsync(dfd)
        finally:
            os.close(dfd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
        os.chmod(dst, 0o600)
        copied.append(rel)
    return copied


def find_cli_executable(
    binary_name: str,
    *,
    env_override: str | None = None,
) -> str | None:
    if env_override:
        override = os.environ.get(env_override, "").strip()
        if override and Path(override).is_file():
            return override
    found = shutil.which(binary_name)
    if found:
        return found
    for candidate in (
        f"/opt/homebrew/bin/{binary_name}",
        f"/usr/local/bin/{binary_name}",
        str(_user_home() / ".local/bin" / binary_name),
    ):
        if Path(candidate).is_file():
            return candidate
    return None


@dataclass(frozen=True)
class HostCliStatus:
    provider: str
    adapter: str
    executable: str | None
    isolated_home: str
    logged_in: bool
    default_model: str
    available_models: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "adapter": self.adapter,
            "executable": self.executable,
            "installed": self.executable is not None,
            "isolated_home": self.isolated_home,
            "logged_in": self.logged_in,
            "default_model": self.default_model,
            "available_models": list(self.available_models),
        }


def _has_nonempty_auth_file(home: Path, candidates: tuple[str, ...]) -> bool:
    if not home.is_dir():
        return False
    for rel in candidates:
        p = home / rel
        if p.is_file() and not p.is_symlink() and p.stat().st_size > 0:
            return True
    return False


def probe_host_cli_runtimes(
    *,
    codex_home: Path | None = None,
    gemini_home: Path | None = None,
) -> tuple[HostCliStatus, HostCliStatus]:
    """Probe local Codex and Gemini CLI runtimes using isolated 0o700 Sourdough homes."""
    c_home = (codex_home or default_codex_home()).absolute()
    g_home = (gemini_home or default_gemini_home()).absolute()
    codex_bin = find_cli_executable("codex", env_override="SOURDOUGH_CODEX_EXECUTABLE")
    gemini_bin = find_cli_executable(
        "gemini", env_override="SOURDOUGH_GEMINI_EXECUTABLE"
    )
    codex_logged_in = _has_nonempty_auth_file(c_home, ("auth.json", "credentials.json"))
    gemini_logged_in = _has_nonempty_auth_file(
        g_home, ("oauth_creds.json", ".gemini/oauth_creds.json", "credentials.json")
    )
    return (
        HostCliStatus(
            provider="openai_codex",
            adapter="codex_cli",
            executable=codex_bin,
            isolated_home=str(c_home),
            logged_in=codex_logged_in,
            default_model="gpt-6.2-sol",
            available_models=(
                "gpt-6.2-sol",
                "gpt-6.1-terra",
                "gpt-6-luna",
                "gpt-5.6-sol",
                "gpt-5.6-luna",
            ),
        ),
        HostCliStatus(
            provider="google_gemini_cli",
            adapter="gemini_cli",
            executable=gemini_bin,
            isolated_home=str(g_home),
            logged_in=gemini_logged_in,
            default_model="gemini-2.5-flash",
            available_models=("gemini-2.5-flash", "gemini-2.5-pro"),
        ),
    )


__all__ = [
    "HostCliStatus",
    "agent_cli_runtime_dir",
    "default_codex_home",
    "default_gemini_home",
    "ensure_isolated_cli_home",
    "find_cli_executable",
    "probe_host_cli_runtimes",
    "seed_cli_auth_readonly",
]

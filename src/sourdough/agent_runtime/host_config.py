"""Sourdough-isolated host runtime environment, CLI discovery, fresh login, and provider config.

Local CLI providers (`codex_cli`, `gemini_cli`) ALWAYS run inside Sourdough's own private
application directories (`~/Library/Application Support/Sourdough/Codex` and `.../Gemini`)
and require fresh sign-in inside Sourdough—never falling back to or copying personal host
`~/.codex` or `~/.gemini` credentials.

Remote API provider secrets (`openai`, `gemini`, `anthropic`) are stored strictly in the
host SecretVault (`keychain:<service>/<account>`) and NEVER persisted in `providers.json`,
SQLite, or returned by GET endpoints.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from time import time_ns
from typing import Any

from ..security.vault import CredentialRefused, HostSecretVault
from .protocol import (
    PROVIDER_ANTHROPIC,
    PROVIDER_CODEX_CLI,
    PROVIDER_GEMINI,
    PROVIDER_GEMINI_CLI,
    PROVIDER_OPENAI,
)

_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_URL_RE = re.compile(r"https://[^\s\"'<>]+")
_DEVICE_CODE_RE = re.compile(r"\b[A-Z0-9]{4,5}-[A-Z0-9]{4,5}\b")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

CONFIGURABLE_PROVIDERS: tuple[str, ...] = (
    PROVIDER_CODEX_CLI,
    PROVIDER_GEMINI_CLI,
    PROVIDER_OPENAI,
    PROVIDER_GEMINI,
    PROVIDER_ANTHROPIC,
)

KEYCHAIN_HANDLES: dict[str, str] = {
    PROVIDER_OPENAI: "keychain:ai.openboa.sourdough.provider/openai",
    PROVIDER_GEMINI: "keychain:ai.openboa.sourdough.provider/gemini",
    PROVIDER_ANTHROPIC: "keychain:ai.openboa.sourdough.provider/anthropic",
}

PROVIDER_METADATA: dict[str, dict[str, Any]] = {
    PROVIDER_CODEX_CLI: {
        "label": "Codex CLI",
        "kind": "local_cli",
        "default_model": "gpt-6-luna",
        "suggested_models": [
            "gpt-6-luna",
            "gpt-6-sol",
            "gpt-6.1-terra",
            "gpt-6.2-sol",
        ],
        "sandbox_backend": "codex-confinement",
        "install_hint": "Install Codex CLI (0.171+ recommended for 6-series models) or point to ChatGPT.app bundled CodexCLI.",
    },
    PROVIDER_GEMINI_CLI: {
        "label": "Google Gemini CLI",
        "kind": "local_cli",
        "default_model": "gemini-2.5-flash",
        "suggested_models": [
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-3-flash",
            "gemini-3-pro",
        ],
        "sandbox_backend": "gemini-isolated-home",
        "install_hint": "Install Google Gemini CLI (`npm install -g @google/gemini-cli`) or configure its executable path.",
    },
    PROVIDER_OPENAI: {
        "label": "OpenAI API",
        "kind": "remote_api",
        "default_model": "gpt-6-luna",
        "suggested_models": [
            "gpt-6-luna",
            "gpt-6-sol",
            "gpt-6.2-sol",
            "gpt-5-mini",
        ],
        "sandbox_backend": "https-broker",
        "install_hint": "Store an OpenAI API key in macOS Keychain via Sourdough Settings.",
    },
    PROVIDER_GEMINI: {
        "label": "Google Gemini API",
        "kind": "remote_api",
        "default_model": "gemini-2.5-flash",
        "suggested_models": [
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-3-flash",
            "gemini-3-pro",
        ],
        "sandbox_backend": "https-broker",
        "install_hint": "Store a Google AI Studio / Gemini API key in macOS Keychain via Sourdough Settings.",
    },
    PROVIDER_ANTHROPIC: {
        "label": "Anthropic API",
        "kind": "remote_api",
        "default_model": "claude-4-5-sonnet",
        "suggested_models": [
            "claude-4-5-haiku",
            "claude-4-5-sonnet",
            "claude-4-5-opus",
        ],
        "sandbox_backend": "https-broker",
        "install_hint": "Store an Anthropic API key in macOS Keychain via Sourdough Settings.",
    },
}


def _host_home() -> Path:
    return Path(pwd.getpwuid(os.geteuid()).pw_dir)


def default_sourdough_app_support() -> Path:
    override = os.environ.get("SOURDOUGH_APP_SUPPORT", "").strip()
    if override:
        return Path(override)
    return _host_home() / "Library/Application Support/Sourdough"


def default_runtime_config_dir() -> Path:
    override = os.environ.get("SOURDOUGH_RUNTIME_HOME", "").strip()
    if override:
        return Path(override)
    return default_sourdough_app_support() / "runtime"


def default_isolated_codex_home() -> Path:
    override = os.environ.get("SOURDOUGH_CODEX_HOME", "").strip()
    if override:
        return Path(override)
    return default_sourdough_app_support() / "Codex"


def default_isolated_gemini_home() -> Path:
    override = os.environ.get("SOURDOUGH_GEMINI_HOME", "").strip()
    if override:
        return Path(override)
    return default_sourdough_app_support() / "Gemini"


def ensure_private_runtime_dir(path: Path) -> Path:
    """Create a private 0700 runtime directory without following symlinks on the leaf."""
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Runtime directory must not be a symlink: {path}")
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def parse_semver_tuple(version_text: str) -> tuple[int, int, int]:
    match = _SEMVER_RE.search(version_text or "")
    if match is None:
        return (0, 0, 0)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _probe_binary_version(executable: Path) -> tuple[tuple[int, int, int], str | None]:
    try:
        proc = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return (0, 0, 0), None
    combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    first_line = combined.splitlines()[0].strip() if combined else ""
    if proc.returncode != 0 and not first_line:
        return (0, 0, 0), None
    return parse_semver_tuple(first_line), (first_line[:120] if first_line else None)


def _is_usable_executable(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _validate_executable_override(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > 512 or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid executable path")
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        raise ValueError("Executable path override must be an absolute path")
    if not _is_usable_executable(candidate):
        raise ValueError(f"Executable not found or not executable: {cleaned}")
    return str(candidate)


def _mask_secret_hint(secret: str) -> str:
    trimmed = secret.strip()
    if len(trimmed) >= 8:
        return f"••••{trimmed[-4:]}"
    return "••••"


def _read_providers_file(config_dir: Path) -> dict[str, dict[str, Any]]:
    cfg_path = config_dir / "providers.json"
    if not cfg_path.exists():
        return {}
    if cfg_path.is_symlink():
        raise ValueError("providers.json must not be a symlink")
    raw = cfg_path.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in parsed.items():
        if k in CONFIGURABLE_PROVIDERS and isinstance(v, dict):
            out[k] = dict(v)
    return out


def _write_providers_file(config_dir: Path, data: dict[str, dict[str, Any]]) -> None:
    ensure_private_runtime_dir(config_dir)
    cfg_path = config_dir / "providers.json"
    if cfg_path.is_symlink():
        raise ValueError("providers.json must not be a symlink")
    tmp_path = config_dir / f".providers.{os.getpid()}.{time_ns()}.tmp"
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd = os.open(
        tmp_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
        0o600,
    )
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, cfg_path)
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass


@dataclass(frozen=True)
class DetectedCliBinary:
    path: str | None
    version_text: str | None
    semver: tuple[int, int, int]


def _select_newest_candidate(candidates: list[Path]) -> DetectedCliBinary:
    seen: set[str] = set()
    best: DetectedCliBinary = DetectedCliBinary(None, None, (0, 0, 0))
    for cand in candidates:
        if not _is_usable_executable(cand):
            continue
        try:
            key = str(cand.resolve())
        except OSError:
            key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        semver, text = _probe_binary_version(cand)
        if best.path is None or semver > best.semver:
            best = DetectedCliBinary(str(cand), text, semver)
    return best


def discover_codex_executable(
    *,
    configured_path: str | None = None,
    config_dir: Path | None = None,
) -> DetectedCliBinary:
    """Resolve the newest compatible Codex CLI executable (explicit override -> env -> installed)."""
    explicit = configured_path
    if explicit is None and config_dir is not None:
        try:
            entry = _read_providers_file(config_dir).get(PROVIDER_CODEX_CLI, {})
            if (
                isinstance(entry.get("executable_path"), str)
                and entry["executable_path"].strip()
            ):
                explicit = entry["executable_path"].strip()
        except (OSError, ValueError, json.JSONDecodeError):
            explicit = None
    env_override = os.environ.get("SOURDOUGH_CODEX_EXECUTABLE", "").strip()
    for chosen in (env_override, explicit or ""):
        if chosen:
            p = Path(chosen)
            if _is_usable_executable(p):
                semver, text = _probe_binary_version(p)
                return DetectedCliBinary(str(p), text, semver)
            return DetectedCliBinary(None, None, (0, 0, 0))

    candidates: list[Path] = [
        Path(
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
        ),
        Path("/Applications/Codex.app/Contents/Resources/codex"),
    ]
    which_codex = shutil.which("codex")
    if which_codex:
        candidates.append(Path(which_codex))
    candidates.extend(
        [
            Path("/opt/homebrew/bin/codex"),
            Path("/usr/local/bin/codex"),
            _host_home() / ".local/bin/codex",
        ]
    )
    return _select_newest_candidate(candidates)


def discover_gemini_executable(
    *,
    configured_path: str | None = None,
    config_dir: Path | None = None,
) -> DetectedCliBinary:
    """Resolve the newest compatible Google Gemini CLI executable."""
    explicit = configured_path
    if explicit is None and config_dir is not None:
        try:
            entry = _read_providers_file(config_dir).get(PROVIDER_GEMINI_CLI, {})
            if (
                isinstance(entry.get("executable_path"), str)
                and entry["executable_path"].strip()
            ):
                explicit = entry["executable_path"].strip()
        except (OSError, ValueError, json.JSONDecodeError):
            explicit = None
    env_override = os.environ.get("SOURDOUGH_GEMINI_EXECUTABLE", "").strip()
    for chosen in (env_override, explicit or ""):
        if chosen:
            p = Path(chosen)
            if _is_usable_executable(p):
                semver, text = _probe_binary_version(p)
                return DetectedCliBinary(str(p), text, semver)
            return DetectedCliBinary(None, None, (0, 0, 0))

    candidates: list[Path] = []
    which_gemini = shutil.which("gemini")
    if which_gemini:
        candidates.append(Path(which_gemini))
    home = _host_home()
    candidates.extend(
        [
            Path("/opt/homebrew/bin/gemini"),
            Path("/usr/local/bin/gemini"),
            home / ".npm-global/bin/gemini",
            home / ".local/bin/gemini",
        ]
    )
    return _select_newest_candidate(candidates)


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def _check_codex_isolated_auth(codex_home: Path) -> tuple[bool, str]:
    auth_file = codex_home / "auth.json"
    if not auth_file.is_file():
        return False, "Not signed in inside Sourdough isolated Codex home"
    try:
        parsed = json.loads(auth_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, "Isolated Codex auth file unreadable; sign in again"
    if not isinstance(parsed, dict):
        return False, "Isolated Codex auth file invalid; sign in again"
    has_tokens = isinstance(parsed.get("tokens"), dict) and bool(parsed["tokens"])
    has_key = isinstance(parsed.get("OPENAI_API_KEY"), str) and bool(
        parsed["OPENAI_API_KEY"].strip()
    )
    if has_tokens or has_key:
        mode = str(parsed.get("auth_mode") or ("api_key" if has_key else "oauth"))
        return True, f"Signed in ({mode}) inside Sourdough isolated environment"
    return False, "Isolated Codex session has no active credentials"


def _check_gemini_isolated_auth(gemini_home: Path) -> tuple[bool, str]:
    # Gemini CLI stores OAuth credentials under $HOME/.gemini/oauth_creds.json or google_accounts.json
    dot_gemini = gemini_home / ".gemini"
    for filename in ("oauth_creds.json", "google_accounts.json", "auth.json"):
        cand = dot_gemini / filename
        if cand.is_file():
            try:
                content = cand.read_text(encoding="utf-8").strip()
                if content and content not in ("{}", "[]"):
                    return (
                        True,
                        f"Signed in ({filename}) inside Sourdough isolated environment",
                    )
            except OSError:
                continue
    return False, "Not signed in inside Sourdough isolated Gemini home"


@dataclass
class _LoginSession:
    provider: str
    proc: subprocess.Popen[str]
    started_at_ns: int
    verification_url: str | None = None
    user_code: str | None = None
    last_message: str | None = None
    finished: bool = False
    returncode: int | None = None


class HostRuntimeManager:
    """Manages Sourdough's isolated CLI runtimes, fresh sign-in sessions, and API vault metadata."""

    def __init__(
        self,
        *,
        config_dir: Path | None = None,
        codex_home: Path | None = None,
        gemini_home: Path | None = None,
        secret_vault: Any | None = None,
    ) -> None:
        self._config_dir = config_dir or default_runtime_config_dir()
        self._codex_home = codex_home or default_isolated_codex_home()
        self._gemini_home = gemini_home or default_isolated_gemini_home()
        self._vault = secret_vault if secret_vault is not None else HostSecretVault()
        self._lock = threading.RLock()
        self._login_sessions: dict[str, _LoginSession] = {}

    @property
    def config_dir(self) -> Path:
        return self._config_dir

    @property
    def codex_home(self) -> Path:
        return self._codex_home

    @property
    def gemini_home(self) -> Path:
        return self._gemini_home

    def _isolated_home_for(self, provider: str) -> Path:
        if provider == PROVIDER_CODEX_CLI:
            return self._codex_home
        if provider == PROVIDER_GEMINI_CLI:
            return self._gemini_home
        raise ValueError(f"Provider '{provider}' does not have an isolated CLI home")

    def _detect_cli(self, provider: str, cfg: dict[str, Any]) -> DetectedCliBinary:
        override = (
            cfg.get("executable_path")
            if isinstance(cfg.get("executable_path"), str)
            and cfg.get("executable_path", "").strip()
            else None
        )
        if provider == PROVIDER_CODEX_CLI:
            return discover_codex_executable(configured_path=override)
        if provider == PROVIDER_GEMINI_CLI:
            return discover_gemini_executable(configured_path=override)
        return DetectedCliBinary(None, None, (0, 0, 0))

    def _check_cli_auth(self, provider: str) -> tuple[bool, str]:
        if provider == PROVIDER_CODEX_CLI:
            return _check_codex_isolated_auth(self._codex_home)
        if provider == PROVIDER_GEMINI_CLI:
            return _check_gemini_isolated_auth(self._gemini_home)
        return False, "Unsupported CLI provider"

    def get_providers_snapshot(self) -> dict[str, Any]:
        """Return sanitized runtime status for all 5 providers (never exposes raw secrets)."""
        with self._lock:
            stored = _read_providers_file(self._config_dir)
            items: list[dict[str, Any]] = []
            for provider in CONFIGURABLE_PROVIDERS:
                meta = PROVIDER_METADATA[provider]
                cfg = stored.get(provider, {})
                default_model = (
                    str(cfg["default_model"]).strip()
                    if isinstance(cfg.get("default_model"), str)
                    and cfg["default_model"].strip()
                    else str(meta["default_model"])
                )
                entry: dict[str, Any] = {
                    "provider": provider,
                    "label": meta["label"],
                    "kind": meta["kind"],
                    "default_model": default_model,
                    "suggested_models": list(meta["suggested_models"]),
                    "sandbox_backend": meta["sandbox_backend"],
                    "install_hint": meta["install_hint"],
                    "updated_at_ns": cfg.get("updated_at_ns"),
                }
                if meta["kind"] == "local_cli":
                    iso_home = self._isolated_home_for(provider)
                    detected = self._detect_cli(provider, cfg)
                    signed_in, detail = self._check_cli_auth(provider)
                    sess = self._login_sessions.get(provider)
                    pending_challenge: dict[str, Any] | None = None
                    if sess is not None and not sess.finished:
                        pending_challenge = {
                            "verification_url": sess.verification_url,
                            "user_code": sess.user_code,
                            "started_at_ns": sess.started_at_ns,
                            "status_text": sess.last_message,
                        }
                    if not detected.path:
                        auth_state = "not_installed"
                        detail = str(meta["install_hint"])
                    elif pending_challenge is not None and not signed_in:
                        auth_state = "login_pending"
                        detail = (
                            sess.last_message
                            if sess and sess.last_message
                            else "Waiting for fresh sign-in in Sourdough isolated environment"
                        )
                    elif signed_in:
                        auth_state = "signed_in"
                    else:
                        auth_state = "signed_out"
                    entry.update(
                        {
                            "isolated_home": str(iso_home),
                            "installed": bool(detected.path),
                            "executable_path": detected.path,
                            "executable_override": cfg.get("executable_path"),
                            "detected_version": detected.version_text,
                            "auth_state": auth_state,
                            "auth_detail": detail,
                            "login_challenge": pending_challenge,
                            "credential_handle_ref": None,
                            "key_hint": None,
                            "ready": bool(detected.path) and signed_in,
                        }
                    )
                else:
                    handle = KEYCHAIN_HANDLES[provider]
                    has_secret = bool(self._vault.has_secret(handle))
                    hint = cfg.get("key_hint") if has_secret else None
                    entry.update(
                        {
                            "isolated_home": None,
                            "installed": True,
                            "executable_path": None,
                            "executable_override": None,
                            "detected_version": None,
                            "auth_state": "configured"
                            if has_secret
                            else "unconfigured",
                            "auth_detail": (
                                f"API key stored in host Keychain ({hint or 'configured'})"
                                if has_secret
                                else "No API key stored in host Keychain"
                            ),
                            "login_challenge": None,
                            "credential_handle_ref": handle,
                            "key_hint": hint,
                            "ready": has_secret,
                        }
                    )
                items.append(entry)
            return {
                "isolation_policy": "sourdough_only_fresh_auth",
                "runtime_root": str(self._config_dir),
                "providers": items,
            }

    def update_provider(
        self,
        provider: str,
        *,
        default_model: str | None = None,
        executable_path: str | None = None,
        clear_executable_override: bool = False,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        if provider not in CONFIGURABLE_PROVIDERS:
            raise ValueError(f"Unsupported provider '{provider}'")
        meta = PROVIDER_METADATA[provider]
        with self._lock:
            stored = _read_providers_file(self._config_dir)
            entry = dict(stored.get(provider, {}))
            if default_model is not None:
                cleaned_model = default_model.strip()
                if not cleaned_model or _SAFE_MODEL_RE.fullmatch(cleaned_model) is None:
                    raise ValueError("Invalid default_model identifier")
                entry["default_model"] = cleaned_model
            if clear_executable_override:
                entry.pop("executable_path", None)
            elif executable_path is not None:
                if meta["kind"] != "local_cli":
                    raise ValueError(
                        f"Provider '{provider}' does not accept executable_path"
                    )
                validated = _validate_executable_override(executable_path)
                if validated is None:
                    entry.pop("executable_path", None)
                else:
                    entry["executable_path"] = validated
            if api_key is not None:
                if meta["kind"] != "remote_api":
                    raise ValueError(
                        f"Local CLI provider '{provider}' uses fresh isolated CLI sign-in, not API keys"
                    )
                cleaned_key = api_key.strip()
                if not cleaned_key or len(cleaned_key) < 8:
                    raise ValueError("API key must be at least 8 characters")
                if any(ch in cleaned_key for ch in ("\r", "\n", "\x00")):
                    raise ValueError("API key contains prohibited control characters")
                handle = KEYCHAIN_HANDLES[provider]
                try:
                    self._vault.put_secret(handle, cleaned_key)
                except CredentialRefused as error:
                    raise ValueError(str(error)) from error
                entry["key_hint"] = _mask_secret_hint(cleaned_key)
            entry["updated_at_ns"] = time_ns()
            stored[provider] = entry
            _write_providers_file(self._config_dir, stored)
        return self.get_providers_snapshot()

    def delete_provider_secret(self, provider: str) -> dict[str, Any]:
        if provider not in KEYCHAIN_HANDLES:
            raise ValueError(f"Provider '{provider}' does not store an API key")
        handle = KEYCHAIN_HANDLES[provider]
        with self._lock:
            try:
                self._vault.delete_secret(handle)
            except CredentialRefused as error:
                raise ValueError(str(error)) from error
            stored = _read_providers_file(self._config_dir)
            entry = dict(stored.get(provider, {}))
            entry.pop("key_hint", None)
            entry["updated_at_ns"] = time_ns()
            stored[provider] = entry
            _write_providers_file(self._config_dir, stored)
        return self.get_providers_snapshot()

    def _stop_login_session_locked(self, provider: str) -> None:
        sess = self._login_sessions.pop(provider, None)
        if sess is not None:
            if not sess.finished:
                try:
                    sess.proc.terminate()
                    sess.proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        sess.proc.kill()
                    except OSError:
                        pass
                sess.finished = True
            if sess.proc.stdout is not None:
                try:
                    sess.proc.stdout.close()
                except OSError:
                    pass

    def start_cli_login(self, provider: str) -> dict[str, Any]:
        """Start a fresh isolated CLI login strictly inside Sourdough's dedicated directory."""
        if provider not in (PROVIDER_CODEX_CLI, PROVIDER_GEMINI_CLI):
            raise ValueError(f"Provider '{provider}' does not support CLI login")
        with self._lock:
            stored = _read_providers_file(self._config_dir)
            cfg = stored.get(provider, {})
            detected = self._detect_cli(provider, cfg)
            if not detected.path:
                raise ValueError(
                    f"{PROVIDER_METADATA[provider]['label']} is not installed on this host"
                )
            iso_home = ensure_private_runtime_dir(self._isolated_home_for(provider))
            self._stop_login_session_locked(provider)

            env: dict[str, str] = {
                "PATH": os.environ.get(
                    "PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
                ),
                "HOME": str(iso_home),
                "TERM": "dumb",
                "NO_COLOR": "1",
            }
            if provider == PROVIDER_CODEX_CLI:
                env["CODEX_HOME"] = str(iso_home)
                cmd = [
                    detected.path,
                    "-c",
                    'cli_auth_credentials_store="file"',
                    "login",
                    "--device-auth",
                ]
            else:
                env["GEMINI_CLI_HOME"] = str(iso_home)
                env["XDG_CONFIG_HOME"] = str(iso_home / ".config")
                cmd = [detected.path, "auth", "login"]

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                cwd=str(iso_home),
                env=env,
            )
            sess = _LoginSession(
                provider=provider,
                proc=proc,
                started_at_ns=time_ns(),
                last_message="Starting fresh isolated sign-in...",
            )
            self._login_sessions[provider] = sess

            ready_evt = threading.Event()

            def _reader() -> None:
                try:
                    assert proc.stdout is not None
                    for raw_line in proc.stdout:
                        clean = _strip_ansi(raw_line).strip()
                        if not clean:
                            continue
                        with self._lock:
                            url_m = _URL_RE.search(clean)
                            if url_m and sess.verification_url is None:
                                sess.verification_url = url_m.group(0).rstrip(".,)")
                            code_m = _DEVICE_CODE_RE.search(clean)
                            if code_m and sess.user_code is None:
                                sess.user_code = code_m.group(0)
                            sess.last_message = clean[:240]
                            if sess.verification_url and sess.user_code:
                                ready_evt.set()
                    rc = proc.wait(timeout=5)
                except Exception:
                    rc = proc.poll()
                finally:
                    if proc.stdout is not None:
                        try:
                            proc.stdout.close()
                        except OSError:
                            pass
                    with self._lock:
                        sess.returncode = rc
                        sess.finished = True
                    ready_evt.set()

            thread = threading.Thread(
                target=_reader,
                name=f"sourdough-cli-login-{provider}",
                daemon=True,
            )
            thread.start()

        # Wait briefly (up to 3s) for device-auth URL + code to appear before returning HTTP response.
        ready_evt.wait(timeout=3.0)
        return self.get_providers_snapshot()

    def logout_cli(self, provider: str) -> dict[str, Any]:
        """Sign out and remove auth files strictly inside Sourdough's isolated directory."""
        if provider not in (PROVIDER_CODEX_CLI, PROVIDER_GEMINI_CLI):
            raise ValueError(f"Provider '{provider}' does not support CLI logout")
        with self._lock:
            self._stop_login_session_locked(provider)
            stored = _read_providers_file(self._config_dir)
            cfg = stored.get(provider, {})
            detected = self._detect_cli(provider, cfg)
            iso_home = self._isolated_home_for(provider)

            if provider == PROVIDER_CODEX_CLI:
                if detected.path and iso_home.is_dir():
                    try:
                        subprocess.run(
                            [
                                detected.path,
                                "-c",
                                'cli_auth_credentials_store="file"',
                                "logout",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=5,
                            env={
                                "PATH": os.environ.get(
                                    "PATH",
                                    "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                                ),
                                "HOME": str(iso_home),
                                "CODEX_HOME": str(iso_home),
                            },
                            check=False,
                        )
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                auth_file = iso_home / "auth.json"
                if auth_file.exists() and not auth_file.is_symlink():
                    try:
                        auth_file.unlink()
                    except OSError:
                        pass
            else:
                dot_gemini = iso_home / ".gemini"
                for filename in (
                    "oauth_creds.json",
                    "google_accounts.json",
                    "auth.json",
                ):
                    cand = dot_gemini / filename
                    if cand.exists() and not cand.is_symlink():
                        try:
                            cand.unlink()
                        except OSError:
                            pass

        return self.get_providers_snapshot()

    def close(self) -> None:
        with self._lock:
            for provider in list(self._login_sessions):
                self._stop_login_session_locked(provider)


def resolve_configured_cli_executable(
    provider: str, *, config_dir: Path | None = None
) -> str | None:
    cfg_dir = config_dir or default_runtime_config_dir()
    if provider == PROVIDER_CODEX_CLI:
        return discover_codex_executable(config_dir=cfg_dir).path
    if provider == PROVIDER_GEMINI_CLI:
        return discover_gemini_executable(config_dir=cfg_dir).path
    return None


__all__ = [
    "CONFIGURABLE_PROVIDERS",
    "DetectedCliBinary",
    "HostRuntimeManager",
    "KEYCHAIN_HANDLES",
    "PROVIDER_METADATA",
    "default_isolated_codex_home",
    "default_isolated_gemini_home",
    "default_runtime_config_dir",
    "default_sourdough_app_support",
    "discover_codex_executable",
    "discover_gemini_executable",
    "ensure_private_runtime_dir",
    "parse_semver_tuple",
    "resolve_configured_cli_executable",
]

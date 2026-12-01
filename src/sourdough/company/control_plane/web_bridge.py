"""Authenticated loopback HTTP-to-UDS bridge and static SPA host for the Board Client.

Binds strictly on 127.0.0.1, enforces Host/Origin/Sec-Fetch-Site DNS-rebinding
and CSRF defense, proxies /api/v1/* exclusively over ControlPlaneClient UDS,
and exposes host runtime provider settings via injected callbacks + CompanyVault.
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import pwd
import secrets
import stat
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from ...errors import AuthorizationRefused, DomainRefused
from ..vault import CompanyVault
from .client import ControlPlaneClient
from .protocol import MAX_BODY_BYTES, IpcRefused

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_MAX_PREFERENCES_BYTES = 4096
_STATIC_ASSET_EXTENSIONS = frozenset(
    {
        ".js",
        ".mjs",
        ".cjs",
        ".css",
        ".map",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".ico",
        ".avif",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".json",
        ".webmanifest",
        ".txt",
        ".xml",
        ".wasm",
    }
)
_ALLOWED_APPEARANCES = frozenset({"auto", "light", "dark"})
_ALLOWED_MATERIALS = frozenset({"neutral", "paper", "mist"})
_ALLOWED_PREFERENCE_KEYS = frozenset(
    {
        "appearance",
        "material",
        "lastSeenSeq",
        "lastMessagesSeq",
        "notificationsEnabled",
        "sinceLastVisitDismissedSeq",
    }
)
_API_KEY_ACCOUNTS: dict[str, str] = {
    "openai": "openai_api_key",
    "anthropic": "anthropic_api_key",
    "gemini": "gemini_api_key",
}


def _csp_header(style_nonce: str | None = None) -> str:
    style_src = (
        f"style-src 'self' 'nonce-{style_nonce}'" if style_nonce else "style-src 'self'"
    )
    return (
        "default-src 'self'; "
        "connect-src 'self'; "
        "font-src 'self'; "
        f"{style_src}; "
        "style-src-attr 'unsafe-inline'; "
        "script-src 'self'; "
        "img-src 'self' data:; "
        "base-uri 'none'; "
        "frame-ancestors 'none'; "
        "object-src 'none'"
    )


@dataclass(frozen=True)
class WebBridgeInfo:
    host: str
    port: int
    url: str
    bootstrap_url: str
    cookie_name: str
    session_token: str
    socket_path: str


def default_pending_dir() -> Path:
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    if sys.platform == "darwin":
        return home / "Library/Caches/Sourdough/board-pending"
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg_cache) if xdg_cache else (home / ".cache")
    return base / "sourdough/board-pending"


def default_preferences_dir() -> Path:
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    if sys.platform == "darwin":
        return home / "Library/Application Support/Sourdough/preferences"
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_cfg) if xdg_cfg else (home / ".config")
    return base / "sourdough/preferences"


def default_static_dir() -> Path:
    return Path(__file__).resolve().parents[4] / "apps" / "client" / "dist"


def _validate_preferences_patch(patch: Any) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValueError("Preferences payload must be a JSON object")
    unknown = set(patch) - _ALLOWED_PREFERENCE_KEYS
    if unknown:
        raise ValueError(f"Unsupported preference key(s): {', '.join(sorted(unknown))}")
    cleaned: dict[str, Any] = {}
    for key, val in patch.items():
        if key == "appearance":
            if not isinstance(val, str) or val not in _ALLOWED_APPEARANCES:
                raise ValueError("appearance must be 'auto', 'light', or 'dark'")
            cleaned[key] = val
        elif key == "material":
            if not isinstance(val, str) or val not in _ALLOWED_MATERIALS:
                raise ValueError("material must be 'neutral', 'paper', or 'mist'")
            cleaned[key] = val
        elif key in ("lastSeenSeq", "lastMessagesSeq", "sinceLastVisitDismissedSeq"):
            if type(val) is not int or val < 0 or val > 2**63 - 1:
                raise ValueError(f"{key} must be a non-negative integer")
            cleaned[key] = val
        elif key == "notificationsEnabled":
            if type(val) is not bool:
                raise ValueError("notificationsEnabled must be a boolean")
            cleaned[key] = val
    return cleaned


_PREFERENCES_LOCK = threading.RLock()


def _open_existing_private_dir(path: Path) -> int | None:
    path = path.absolute()
    try:
        dir_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise IpcRefused("local storage directory failed verification") from error
    try:
        info = os.fstat(dir_fd)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or (info.st_mode & 0o077) != 0
        ):
            raise IpcRefused("local storage directory must be 0700 user-owned")
        return dir_fd
    except BaseException:
        os.close(dir_fd)
        raise


def _ensure_private_dir(path: Path) -> int:
    path = path.absolute()
    existing = _open_existing_private_dir(path)
    if existing is not None:
        return existing
    if os.path.lexists(path):
        raise IpcRefused("local storage path is not a private directory")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    dir_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _O_NOFOLLOW)
    try:
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise IpcRefused("local storage directory must be user-owned")
        if (info.st_mode & 0o077) != 0:
            os.fchmod(dir_fd, 0o700)
        return dir_fd
    except BaseException:
        os.close(dir_fd)
        raise


def _pending_target(
    base_dir: Path, company_id: str, principal_id: str
) -> tuple[Path, str]:
    co_hash = sha256(company_id.encode("utf-8")).hexdigest()[:24]
    pr_hash = sha256(principal_id.encode("utf-8")).hexdigest()[:24]
    return base_dir / co_hash, f"{pr_hash}.json"


def write_pending_intent(
    base_dir: Path,
    *,
    company_id: str,
    principal_id: str,
    intent: dict[str, Any],
) -> None:
    base_fd = _ensure_private_dir(base_dir)
    os.close(base_fd)
    parent, filename = _pending_target(base_dir, company_id, principal_id)
    dir_fd = _ensure_private_dir(parent)
    try:
        tmp_name = f".tmp-{uuid4().hex}-{filename}"
        data = json.dumps(intent, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(data) > MAX_BODY_BYTES:
            raise IpcRefused("Pending intent exceeds maximum allowed size")
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_pending_intent(
    base_dir: Path,
    *,
    company_id: str,
    principal_id: str,
) -> dict[str, Any] | None:
    parent, filename = _pending_target(base_dir, company_id, principal_id)
    dir_fd = _open_existing_private_dir(parent)
    if dir_fd is None:
        return None
    try:
        try:
            info = os.lstat(filename, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or (info.st_mode & 0o077) != 0
        ):
            raise IpcRefused("local storage file failed privacy verification")
        fd = os.open(filename, os.O_RDONLY | _O_NOFOLLOW, dir_fd=dir_fd)
        try:
            raw = os.read(fd, MAX_BODY_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) > MAX_BODY_BYTES:
            raise IpcRefused("local storage file exceeds maximum size")
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise IpcRefused("local storage file is corrupted")
        return parsed
    finally:
        os.close(dir_fd)


def delete_pending_intent(
    base_dir: Path,
    *,
    company_id: str,
    principal_id: str,
) -> bool:
    parent, filename = _pending_target(base_dir, company_id, principal_id)
    dir_fd = _open_existing_private_dir(parent)
    if dir_fd is None:
        return False
    try:
        try:
            info = os.lstat(filename, dir_fd=dir_fd)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise IpcRefused("Refusing to remove non-regular local storage path")
        os.unlink(filename, dir_fd=dir_fd)
        os.fsync(dir_fd)
        return True
    finally:
        os.close(dir_fd)


def read_local_preferences(
    base_dir: Path, *, company_id: str, principal_id: str
) -> dict[str, Any]:
    with _PREFERENCES_LOCK:
        raw = read_pending_intent(
            base_dir, company_id=company_id, principal_id=principal_id
        )
        if raw is None:
            return {}
        return {k: v for k, v in raw.items() if k in _ALLOWED_PREFERENCE_KEYS}


def write_local_preferences(
    base_dir: Path,
    *,
    company_id: str,
    principal_id: str,
    preferences: dict[str, Any],
) -> dict[str, Any]:
    validated = _validate_preferences_patch(preferences)
    with _PREFERENCES_LOCK:
        existing = read_local_preferences(
            base_dir, company_id=company_id, principal_id=principal_id
        )
        merged = existing | validated
        encoded = json.dumps(merged, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        if len(encoded) > _MAX_PREFERENCES_BYTES:
            raise IpcRefused("Preferences payload exceeds maximum allowed size")
        write_pending_intent(
            base_dir, company_id=company_id, principal_id=principal_id, intent=merged
        )
        return merged


class _LoopbackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


class ClientWebBridge:
    """Loopback HTTP-to-UDS bridge serving the React Yogurt Board Client UI."""

    def __init__(
        self,
        socket_path: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        static_dir: Path | None = None,
        pending_dir: Path | None = None,
        preferences_dir: Path | None = None,
        principal: str | None = None,
        timeout_seconds: float = 10.0,
        vault: CompanyVault | None = None,
        host_runtime_probe: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> None:
        if host != "127.0.0.1":
            raise IpcRefused("client-web bridge must bind strictly to 127.0.0.1")
        if type(port) is not int or not 0 <= port <= 65535:
            raise IpcRefused("Invalid loopback TCP port")
        self._socket_path = socket_path.absolute()
        self._host = host
        self._requested_port = port
        self._static_dir = (static_dir or default_static_dir()).resolve(strict=False)
        self._pending_dir = (pending_dir or default_pending_dir()).absolute()
        self._preferences_dir = (
            preferences_dir
            or (
                pending_dir.parent / "preferences"
                if pending_dir is not None
                else default_preferences_dir()
            )
        ).absolute()
        self._principal = principal
        self._client = ControlPlaneClient(
            self._socket_path, timeout_seconds=timeout_seconds
        )
        self._vault = vault
        self._host_runtime_probe = host_runtime_probe
        self._bearer_token = secrets.token_urlsafe(32)
        self._cookie_secret = secrets.token_urlsafe(32)
        self._bootstrap_code = secrets.token_urlsafe(32)
        self._bootstrap_consumed = False
        self._bootstrap_lock = threading.Lock()
        self._instance_id = secrets.token_hex(6)
        self._server: _LoopbackHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._bound_port: int | None = None
        self._cookie_name: str | None = None

    @property
    def info(self) -> WebBridgeInfo:
        if self._bound_port is None or self._cookie_name is None:
            raise IpcRefused("ClientWebBridge is not running")
        base_url = f"http://{self._host}:{self._bound_port}/"
        return WebBridgeInfo(
            host=self._host,
            port=self._bound_port,
            url=base_url,
            bootstrap_url=f"{base_url}auth/bootstrap/{self._bootstrap_code}",
            cookie_name=self._cookie_name,
            session_token=self._bearer_token,
            socket_path=str(self._socket_path),
        )

    def _consume_bootstrap_code(self, candidate: str) -> bool:
        clean = (candidate or "").strip()
        if not clean:
            return False
        with self._bootstrap_lock:
            if self._bootstrap_consumed:
                return False
            if not hmac.compare_digest(clean, self._bootstrap_code):
                return False
            self._bootstrap_consumed = True
            return True

    def _host_runtime_providers_payload(self) -> dict[str, Any]:
        cli_items = self._host_runtime_probe() if self._host_runtime_probe else []
        api_items = []
        for provider, account in _API_KEY_ACCOUNTS.items():
            configured = False
            if self._vault is not None:
                configured = self._vault.has_secret(
                    f"keychain:{account}"
                ) or self._vault.has_secret(f"envref:{account.upper()}")
            api_items.append(
                {
                    "provider": provider,
                    "adapter": "company_proxy",
                    "configured": configured,
                    "storage": "company_vault",
                    "vault_key_ref": f"keychain:{account}",
                }
            )
        return {"cli_runtimes": cli_items, "api_providers": api_items}

    def start(self) -> WebBridgeInfo:
        if self._server is not None:
            return self.info
        bridge = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = (format, args)

            def finish(self) -> None:
                try:
                    super().finish()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _send_bytes(
                self,
                status: int,
                body: bytes,
                *,
                content_type: str = "application/json",
                extra_headers: dict[str, str] | None = None,
                no_store: bool = True,
                style_nonce: str | None = None,
            ) -> None:
                self.close_connection = True
                try:
                    self.send_response(status)
                    self.send_header("Connection", "close")
                    self.send_header("Content-Length", str(len(body)))
                    if status != 304:
                        self.send_header("Content-Type", content_type)
                    self.send_header(
                        "Content-Security-Policy", _csp_header(style_nonce)
                    )
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Referrer-Policy", "no-referrer")
                    if no_store:
                        self.send_header("Cache-Control", "no-store")
                    if extra_headers:
                        for key, value in extra_headers.items():
                            self.send_header(key, value)
                    self.end_headers()
                    if body and status != 304 and self.command != "HEAD":
                        self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True

            def _send_json(
                self,
                status: int,
                payload: Any,
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                body = json.dumps(
                    payload, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
                self._send_bytes(
                    status,
                    body,
                    content_type="application/json",
                    extra_headers=extra_headers,
                )

            def _check_transport_guards(self) -> tuple[bool, str]:
                if self.headers.get("Transfer-Encoding") is not None:
                    self._send_json(
                        400, {"error": "Transfer-Encoding is not supported"}
                    )
                    return False, ""
                parsed = urlsplit(self.path)
                qs = parse_qs(parsed.query, keep_blank_values=True)
                if any(k.lower() == "token" for k in qs):
                    self._send_json(400, {"error": "Query-string tokens are forbidden"})
                    return False, ""
                host = (self.headers.get("Host") or "").strip().lower()
                port = bridge._bound_port
                if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                    self._send_json(403, {"error": "Host header rejected"})
                    return False, ""
                origin = (self.headers.get("Origin") or "").strip().lower()
                if origin and origin != f"http://{host}":
                    self._send_json(403, {"error": "Cross-origin request rejected"})
                    return False, ""
                fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if fetch_site and fetch_site not in ("same-origin", "none"):
                    self._send_json(403, {"error": "Cross-site fetch rejected"})
                    return False, ""
                return True, host

            def _auth_kind(self) -> str | None:
                auth = (self.headers.get("Authorization") or "").strip()
                if auth.startswith("Bearer "):
                    if hmac.compare_digest(
                        auth[len("Bearer ") :].strip(), bridge._bearer_token
                    ):
                        return "bearer"
                cookie_header = self.headers.get("Cookie")
                if cookie_header and bridge._cookie_name:
                    jar = SimpleCookie()
                    try:
                        jar.load(cookie_header)
                    except Exception:
                        return None
                    morsel = jar.get(bridge._cookie_name)
                    if morsel is not None and hmac.compare_digest(
                        morsel.value, bridge._cookie_secret
                    ):
                        return "cookie"
                return None

            def _read_body(self) -> bytes | None:
                raw_len = (self.headers.get("Content-Length") or "0").strip()
                if not raw_len.isdigit():
                    self._send_json(400, {"error": "Invalid Content-Length"})
                    return None
                length = int(raw_len)
                if length > MAX_BODY_BYTES:
                    self._send_json(413, {"error": "Request body too large"})
                    return None
                return self.rfile.read(length) if length > 0 else b""

            def _resolve_scope(self) -> tuple[str, str]:
                meta = bridge._client.meta(principal=bridge._principal)
                company_id = str(meta["company_id"])
                access_info = meta.get("board_access") or {}
                principal_id = (
                    bridge._principal
                    or access_info.get("principal_id")
                    or "board-owner"
                )
                return company_id, str(principal_id)

            def _handle_host_runtime(self, method: str, path: str) -> None:
                if path == "/api/host-runtime/providers" and method == "GET":
                    self._send_json(200, bridge._host_runtime_providers_payload())
                    return
                if path == "/api/host-runtime/providers/api-key":
                    if bridge._vault is None:
                        self._send_json(503, {"error": "CompanyVault unavailable"})
                        return
                    body = self._read_body()
                    if body is None:
                        return
                    try:
                        parsed = json.loads(body.decode("utf-8")) if body else {}
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send_json(400, {"error": "Expected JSON object"})
                        return
                    if not isinstance(parsed, dict):
                        self._send_json(400, {"error": "Expected JSON object"})
                        return
                    provider = str(parsed.get("provider") or "").strip().lower()
                    account = _API_KEY_ACCOUNTS.get(provider)
                    if not account:
                        self._send_json(
                            400, {"error": f"Unsupported provider: {provider}"}
                        )
                        return
                    try:
                        if method == "POST":
                            api_key = str(parsed.get("api_key") or "").strip()
                            if not api_key:
                                self._send_json(400, {"error": "api_key is required"})
                                return
                            ref = bridge._vault.store_keychain_secret(account, api_key)
                            self._send_json(200, {"stored": True, "vault_key_ref": ref})
                            return
                        if method == "DELETE":
                            removed = bridge._vault.delete_keychain_secret(account)
                            self._send_json(200, {"deleted": removed})
                            return
                    except (DomainRefused, AuthorizationRefused) as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    except OSError:
                        self._send_json(503, {"error": "Keychain unavailable"})
                        return
                self._send_json(405, {"error": "Method not allowed"})

            def _handle_pending(self, method: str) -> None:
                try:
                    company_id, principal_id = self._resolve_scope()
                except IpcRefused as error:
                    self._send_json(503, {"error": str(error)})
                    return
                if method == "GET":
                    intent = read_pending_intent(
                        bridge._pending_dir,
                        company_id=company_id,
                        principal_id=principal_id,
                    )
                    self._send_json(200, {"pending": intent})
                    return
                if method in ("POST", "PUT"):
                    body = self._read_body()
                    if body is None:
                        return
                    try:
                        parsed = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send_json(400, {"error": "Expected JSON object"})
                        return
                    if not isinstance(parsed, dict):
                        self._send_json(400, {"error": "Expected JSON object"})
                        return
                    try:
                        write_pending_intent(
                            bridge._pending_dir,
                            company_id=company_id,
                            principal_id=principal_id,
                            intent=parsed
                            | {"company_id": company_id, "principal_id": principal_id},
                        )
                    except IpcRefused as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    self._send_json(200, {"stored": True, "pending": parsed})
                    return
                if method == "DELETE":
                    cleared = delete_pending_intent(
                        bridge._pending_dir,
                        company_id=company_id,
                        principal_id=principal_id,
                    )
                    self._send_json(200, {"cleared": cleared})
                    return
                self._send_json(405, {"error": "Method not allowed"})

            def _handle_preferences(self, method: str) -> None:
                try:
                    company_id, principal_id = self._resolve_scope()
                except IpcRefused as error:
                    self._send_json(503, {"error": str(error)})
                    return
                if method == "GET":
                    prefs = read_local_preferences(
                        bridge._preferences_dir,
                        company_id=company_id,
                        principal_id=principal_id,
                    )
                    self._send_json(200, {"preferences": prefs})
                    return
                if method == "PUT":
                    body = self._read_body()
                    if body is None:
                        return
                    try:
                        parsed = json.loads(body.decode("utf-8"))
                        updated = write_local_preferences(
                            bridge._preferences_dir,
                            company_id=company_id,
                            principal_id=principal_id,
                            preferences=parsed,
                        )
                    except (ValueError, json.JSONDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    self._send_json(200, {"stored": True, "preferences": updated})
                    return
                self._send_json(405, {"error": "Method not allowed"})

            def _proxy_uds(self, method: str) -> None:
                parsed = urlsplit(self.path)
                uds_path = parsed.path[len("/api") :]
                if not uds_path.startswith("/v1/"):
                    self._send_json(404, {"error": "API endpoint not found"})
                    return
                target = f"{uds_path}?{parsed.query}" if parsed.query else uds_path
                body = b""
                if method == "POST":
                    raw = self._read_body()
                    if raw is None:
                        return
                    body = raw
                fwd_headers: dict[str, str] = {}
                for h_name in ("If-None-Match", "Idempotency-Key", "Content-Type"):
                    val = self.headers.get(h_name)
                    if val:
                        fwd_headers[h_name] = val
                if bridge._principal:
                    fwd_headers["X-Sourdough-Principal"] = bridge._principal
                try:
                    resp = bridge._client.raw_request(
                        method, target, headers=fwd_headers or None, body=body
                    )
                except IpcRefused as error:
                    self._send_json(503, {"error": str(error)})
                    return
                out_headers = {
                    h: resp.headers[h]
                    for h in ("etag", "x-sourdough-event-seq", "x-sourdough-company-id")
                    if h in resp.headers
                }
                self._send_bytes(
                    resp.status,
                    resp.body,
                    content_type=resp.headers.get("content-type", "application/json"),
                    extra_headers=out_headers,
                )

            def _safe_static_file(self, static_root: Path, rel: str) -> Path | None:
                if "\x00" in rel:
                    return None
                parts = [p for p in Path(rel).parts if p not in ("", ".")]
                if any(p == ".." or "/" in p or "\\" in p for p in parts):
                    return None
                cur = static_root
                for part in parts:
                    cur = cur / part
                    if not os.path.lexists(cur) or stat.S_ISLNK(os.lstat(cur).st_mode):
                        return None
                return cur if cur.is_file() else None

            def _session_cookie_header(self) -> str:
                return (
                    f"{bridge._cookie_name}={bridge._cookie_secret}; "
                    "HttpOnly; SameSite=Strict; Path=/"
                )

            def _handle_bootstrap_redirect(self, code: str) -> None:
                if not bridge._consume_bootstrap_code(code):
                    self._send_json(
                        401, {"error": "Invalid or already consumed bootstrap code"}
                    )
                    return
                self._send_bytes(
                    303,
                    b"",
                    content_type="text/plain; charset=utf-8",
                    extra_headers={
                        "Location": "/",
                        "Set-Cookie": self._session_cookie_header(),
                    },
                    no_store=True,
                )

            def _serve_static(self) -> None:
                parsed = urlsplit(self.path)
                rel = unquote(parsed.path).lstrip("/")
                static_root = bridge._static_dir
                if not static_root.is_dir():
                    html = (
                        "<!doctype html><html><head><meta charset='utf-8'>"
                        "<title>Sourdough Board Client</title></head>"
                        "<body><h1>Sourdough Board Client</h1></body></html>"
                    ).encode("utf-8")
                    self._send_bytes(
                        200,
                        html,
                        content_type="text/html; charset=utf-8",
                    )
                    return

                candidate = self._safe_static_file(static_root, rel or "index.html")
                if candidate is None:
                    if (
                        rel.startswith("assets/")
                        or Path(rel).suffix.lower() in _STATIC_ASSET_EXTENSIONS
                    ):
                        self._send_json(404, {"error": "Asset not found"})
                        return
                    candidate = self._safe_static_file(static_root, "index.html")
                    if candidate is None:
                        self._send_json(404, {"error": "Client bundle not found"})
                        return

                data = candidate.read_bytes()
                guessed, _ = mimetypes.guess_type(str(candidate))
                ctype = guessed or "application/octet-stream"
                if ctype.startswith("text/") or ctype == "application/javascript":
                    ctype = f"{ctype}; charset=utf-8"
                is_html = candidate.name == "index.html"
                nonce: str | None = None
                if is_html:
                    nonce = secrets.token_urlsafe(16)
                    html_text = data.decode("utf-8", errors="replace")
                    if "</head>" in html_text:
                        html_text = html_text.replace(
                            "</head>",
                            f'  <meta property="csp-nonce" content="{nonce}" />\n  </head>',
                            1,
                        )
                    data = html_text.encode("utf-8")
                self._send_bytes(
                    200,
                    data,
                    content_type=ctype,
                    no_store=is_html,
                    style_nonce=nonce,
                )

            def _route(self, method: str) -> None:
                ok, host = self._check_transport_guards()
                if not ok:
                    return
                parsed = urlsplit(self.path)
                if parsed.path.startswith("/auth/bootstrap/"):
                    if method != "GET":
                        self._send_json(405, {"error": "Method not allowed"})
                        return
                    code = unquote(parsed.path[len("/auth/bootstrap/") :])
                    self._handle_bootstrap_redirect(code)
                    return
                if parsed.path.startswith("/api/"):
                    auth_kind = self._auth_kind()
                    if auth_kind is None:
                        self._send_json(
                            401, {"error": "Session authentication required"}
                        )
                        return
                    if parsed.path in ("/api/session", "/api/v1/session"):
                        if method != "POST":
                            self._send_json(405, {"error": "Method not allowed"})
                            return
                        if auth_kind != "bearer":
                            self._send_json(
                                401,
                                {
                                    "error": "Bearer authentication required to issue session cookie"
                                },
                            )
                            return
                        self._send_json(
                            200,
                            {"ok": True, "cookie_name": bridge._cookie_name},
                            extra_headers={"Set-Cookie": self._session_cookie_header()},
                        )
                        return
                    if auth_kind == "cookie" and method in ("POST", "PUT", "DELETE"):
                        origin = (self.headers.get("Origin") or "").strip().lower()
                        fetch_site = (
                            (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                        )
                        if origin != f"http://{host}" and fetch_site != "same-origin":
                            self._send_json(
                                403,
                                {
                                    "error": "Cookie-authenticated mutation requires same-origin header"
                                },
                            )
                            return
                    if parsed.path.startswith("/api/host-runtime/"):
                        self._handle_host_runtime(method, parsed.path)
                        return
                    if parsed.path == "/api/local/pending":
                        self._handle_pending(method)
                        return
                    if parsed.path == "/api/local/preferences":
                        self._handle_preferences(method)
                        return
                    if method not in ("GET", "POST"):
                        self._send_json(405, {"error": "Method not allowed"})
                        return
                    self._proxy_uds(method)
                    return
                if method not in ("GET", "HEAD"):
                    self._send_json(405, {"error": "Method not allowed"})
                    return
                self._serve_static()

            def do_GET(self) -> None:  # noqa: N802
                self._route("GET")

            def do_HEAD(self) -> None:  # noqa: N802
                self._route("HEAD")

            def do_POST(self) -> None:  # noqa: N802
                self._route("POST")

            def do_PUT(self) -> None:  # noqa: N802
                self._route("PUT")

            def do_DELETE(self) -> None:  # noqa: N802
                self._route("DELETE")

        server = _LoopbackHTTPServer((self._host, self._requested_port), _Handler)
        self._bound_port = int(server.server_address[1])
        self._cookie_name = f"sd_sess_{self._bound_port}_{self._instance_id}"
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="sourdough-client-web",
            daemon=True,
        )
        self._thread.start()
        return self.info

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        self._bound_port = None
        self._cookie_name = None

    def __enter__(self) -> ClientWebBridge:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


__all__ = [
    "ClientWebBridge",
    "WebBridgeInfo",
    "default_pending_dir",
    "default_preferences_dir",
    "default_static_dir",
    "delete_pending_intent",
    "read_local_preferences",
    "read_pending_intent",
    "write_local_preferences",
    "write_pending_intent",
]

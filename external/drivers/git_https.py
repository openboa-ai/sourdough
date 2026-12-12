"""L6 HTTPS Git smart-HTTP connector driver with SSRF pinning and server-only auth injection."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from external.drivers.http_connector import HttpConnectorDriver
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)

if TYPE_CHECKING:
    import httpx

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.security.gateway import DnsResolver

_HEX_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_PKT_LEN_RE = re.compile(r"^[0-9a-fA-F]{4}\Z")
_ZERO_SHA1 = "0" * 40
_ZERO_SHA256 = "0" * 64


@dataclass(frozen=True, slots=True)
class GitRemoteRefs:
    """Advertised refs returned by a remote HTTPS Git repository."""

    remote_url: str
    refs: dict[str, str]


def _normalize_git_https_url(remote_url: str) -> tuple[str, str]:
    clean = remote_url.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise ValidationError("invalid_git_url", "Git remote URL contains control characters.")
    parsed = urlsplit(clean)
    if parsed.scheme.lower() != "https":
        raise ValidationError(
            "git_https_required",
            "External Git connector strictly requires an https:// repository URL.",
        )
    if parsed.username is not None or parsed.password is not None:
        raise AuthorizationError("ssrf_userinfo_denied", "URL userinfo credentials are forbidden.")
    if parsed.query or parsed.fragment:
        raise ValidationError(
            "invalid_git_url",
            "Git remote URL must not contain query parameters or fragments.",
        )
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValidationError("invalid_git_url", "Git remote URL must include a hostname.")
    raw_path = parsed.path.rstrip("/")
    segments = [seg for seg in raw_path.split("/") if seg]
    if any(seg in {".", ".."} for seg in segments):
        raise ValidationError("invalid_git_url", "Git remote URL path traversal is forbidden.")
    port = parsed.port
    host_part = f"[{host}]" if ":" in host else host
    netloc = host_part if (port is None or port == 443) else f"{host_part}:{port}"
    canonical_remote = urlunsplit(("https", netloc, raw_path, "", ""))
    info_url = urlunsplit(("https", netloc, f"{raw_path}/info/refs", "service=git-upload-pack", ""))
    return canonical_remote, info_url


def _check_git_http_status(status_code: int, content_type: str) -> None:
    if 300 <= status_code < 400:
        raise AuthorizationError("git_redirect_denied", "Git smart-HTTP redirects are forbidden.")
    if status_code == 401:
        raise AuthenticationError("git_auth_failed", "Remote Git authentication failed (401).")
    if status_code == 403:
        raise AuthorizationError("git_access_denied", "Remote Git access denied (403).")
    if status_code == 404:
        raise NotFoundError("git_remote_not_found", "Remote Git repository not found (404).")
    if status_code != 200:
        raise ServiceUnavailableError(
            "git_upstream_error",
            f"Remote Git endpoint returned HTTP {status_code}.",
            retryable=status_code in {408, 429} or status_code >= 500,
        )
    ct_base = content_type.split(";", 1)[0].strip().lower()
    if ct_base != "application/x-git-upload-pack-advertisement":
        raise ValidationError(
            "git_invalid_content_type",
            f"Unexpected Git smart-HTTP content-type '{ct_base}'.",
        )


def _iter_pkt_lines(raw: bytes) -> tuple[list[bytes | None], bool]:
    packets: list[bytes | None] = []
    pos = 0
    total = len(raw)
    while pos < total:
        if pos + 4 > total:
            raise ValidationError("git_invalid_pktline", "Truncated Git pkt-line length prefix.")
        hdr = raw[pos : pos + 4].decode("ascii", errors="replace")
        if _PKT_LEN_RE.fullmatch(hdr) is None:
            raise ValidationError("git_invalid_pktline", "Malformed Git pkt-line length header.")
        pkt_len = int(hdr, 16)
        pos += 4
        if pkt_len == 0:
            packets.append(None)
            continue
        if pkt_len < 4 or pos + (pkt_len - 4) > total:
            raise ValidationError("git_invalid_pktline", "Truncated or invalid Git pkt-line body.")
        packets.append(raw[pos : pos + pkt_len - 4])
        pos += pkt_len - 4
    ended_with_flush = bool(packets) and packets[-1] is None
    return packets, ended_with_flush


def _parse_upload_pack_refs(raw: bytes) -> dict[str, str]:
    packets, ended_with_flush = _iter_pkt_lines(raw)
    if not ended_with_flush or not packets:
        raise ValidationError("git_invalid_pktline", "Git ref advertisement missing closing flush.")
    header = packets[0]
    if header is None or header.rstrip(b"\n") != b"# service=git-upload-pack":
        raise ValidationError(
            "git_invalid_advertisement",
            "Git smart-HTTP response missing '# service=git-upload-pack' header.",
        )
    refs: dict[str, str] = {}
    for pkt in packets[1:]:
        if pkt is None:
            continue
        line = pkt.decode("utf-8", errors="replace").rstrip("\n")
        if line.startswith("ERR "):
            err_msg = line[4:].strip() or "remote repository error"
            raise ServiceUnavailableError(
                "git_remote_error",
                f"Remote Git server returned ERR pkt-line: {err_msg}",
            )
        left = line.split("\x00", 1)[0]
        parts = left.split(" ", 1)
        if len(parts) != 2:
            raise ValidationError(
                "git_invalid_ref_record",
                "Malformed Git smart-HTTP ref advertisement record.",
            )
        oid, ref_name = parts[0].lower(), parts[1].strip()
        if not ref_name or _HEX_OID_RE.fullmatch(oid) is None:
            raise ValidationError(
                "git_invalid_ref_record",
                "Invalid object ID or ref name in Git smart-HTTP advertisement.",
            )
        if ref_name == "capabilities^{}" and oid in {_ZERO_SHA1, _ZERO_SHA256}:
            continue
        refs[ref_name] = oid
    return refs


class GitHttpsDriver:
    """Zero-trust HTTPS Git discovery driver rejecting SSH/file/non-HTTPS remotes."""

    def __init__(
        self,
        *,
        config: RuntimeConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: DnsResolver | None = None,
    ) -> None:
        """Initialize HTTPS Git driver over SSRF-pinned `HttpConnectorDriver`."""
        self._http = HttpConnectorDriver(config=config, transport=transport, resolver=resolver)

    async def discover_refs(
        self,
        *,
        remote_url: str,
        username: str = "x-access-token",
        token: str | None = None,
    ) -> GitRemoteRefs:
        """List refs via Git Smart HTTP `info/refs?service=git-upload-pack` without shelling out."""
        canonical_remote, info_url = _normalize_git_https_url(remote_url)
        headers: dict[str, str] = {}
        if token is not None:
            if ":" in username or any(ord(ch) < 32 or ord(ch) == 127 for ch in username):
                raise ValidationError("invalid_git_username", "Invalid Git Basic auth username.")
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
                raise ValidationError("invalid_git_token", "Git token contains control characters.")
            raw = f"{username}:{token}".encode()
            headers["Authorization"] = f"Basic {base64.b64encode(raw).decode('ascii')}"
        resp = await self._http.request(
            method="GET",
            url=info_url,
            secret_headers=headers,
            allow_loopback_http=False,
        )
        _check_git_http_status(resp.status_code, resp.content_type)
        refs = _parse_upload_pack_refs(resp.body_bytes)
        return GitRemoteRefs(remote_url=canonical_remote, refs=refs)

"""Control-plane `host.token` (`0600`), strict loopback `Host`, and CORS boundary guards."""

from __future__ import annotations

import secrets
import urllib.parse
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, UnauthorizedError
from sourdough.domain.ids import new_ephemeral_token
from sourdough.platform.host_files import atomic_write_bytes

if TYPE_CHECKING:
    import pathlib

    from starlette.requests import Request

_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "[::1]"})


def load_or_create_host_token(company_dir: pathlib.Path) -> str:
    """Read `<company_dir>/host.token` (enforcing `0600`) or atomically create a `0600` token."""
    token_path = company_dir / "host.token"
    if token_path.is_file():
        token_path.chmod(0o600)
        existing = token_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    company_dir.mkdir(parents=True, exist_ok=True)
    token = new_ephemeral_token()
    atomic_write_bytes(token_path, f"{token}\n".encode(), mode=0o600)
    return token


def extract_bearer_token(authorization_header: str | None) -> str:
    """Extract Bearer token from `Authorization` header or raise `401`."""
    if not authorization_header:
        raise UnauthorizedError("missing_auth_token", "Authorization Bearer token is required.")
    scheme, _, token = authorization_header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise UnauthorizedError("invalid_auth_header", "Authorization must use Bearer scheme.")
    return token.strip()


def verify_host_bearer(request: Request, *, expected_token: str) -> None:
    """Verify `Authorization: Bearer <host.token>` in constant time."""
    provided = extract_bearer_token(request.headers.get("authorization"))
    if not secrets.compare_digest(provided, expected_token):
        raise UnauthorizedError("invalid_host_token", "Invalid Control Plane Bearer token.")


def _extract_host_only(host_header: str) -> str:
    raw = host_header.strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        return raw[: end + 1] if end != -1 else raw
    return raw.partition(":")[0]


def validate_loopback_host_and_origin(request: Request) -> None:
    """Enforce strict loopback `Host` header and reject any non-loopback `Origin` (`403`)."""
    host_hdr = request.headers.get("host", "")
    host_only = _extract_host_only(host_hdr)
    if host_only not in _LOOPBACK_HOSTS:
        raise ForbiddenError(
            "non_loopback_host_denied",
            f"Control Plane accepts loopback Host headers only (got {host_hdr!r}).",
        )
    origin = request.headers.get("origin")
    if origin:
        parsed = urllib.parse.urlsplit(origin.strip())
        origin_host = (parsed.hostname or "").lower()
        if origin_host not in {"127.0.0.1", "localhost", "::1"}:
            raise ForbiddenError(
                "cross_origin_denied",
                f"Non-loopback Origin header rejected: {origin!r}.",
            )

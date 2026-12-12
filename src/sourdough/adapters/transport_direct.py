"""Local / direct HTTPS `RemoteTransport` adapter with strict loopback Host allowlisting."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sourdough.foundation.errors import AuthorizationError

if TYPE_CHECKING:
    from sourdough.foundation.ports import PushWakeSignal

_ALLOWED_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "[::1]"})


def _validate_optional_port(port_text: str, host_header: str) -> None:
    if not port_text or not port_text.isdigit():
        raise AuthorizationError(
            "invalid_host_header",
            f"Malformed port in Host header '{host_header}'.",
        )
    port = int(port_text)
    if not (1 <= port <= 65535):
        raise AuthorizationError(
            "invalid_host_header",
            f"Out-of-range port in Host header '{host_header}'.",
        )


def validate_loopback_host_header(host_header: str | None) -> None:
    """Enforce strict loopback `Host` header allowlisting to block DNS rebinding."""
    if not host_header:
        raise AuthorizationError("invalid_host_header", "Missing Host header.")
    raw = host_header.strip().lower()
    if raw.startswith("["):
        end_idx = raw.find("]")
        if end_idx == -1:
            raise AuthorizationError("invalid_host_header", "Unclosed IPv6 Host header.")
        hostname = raw[: end_idx + 1]
        rest = raw[end_idx + 1 :]
        if rest:
            if not rest.startswith(":"):
                raise AuthorizationError(
                    "loopback_host_rejected",
                    f"Non-loopback Host header '{host_header}' rejected on loopback listener.",
                )
            _validate_optional_port(rest[1:], host_header)
    else:
        hostname, sep, port_text = raw.partition(":")
        if sep:
            _validate_optional_port(port_text, host_header)
    if hostname not in _ALLOWED_LOOPBACK_HOSTS:
        raise AuthorizationError(
            "loopback_host_rejected",
            f"Non-loopback Host header '{host_header}' rejected on loopback listener.",
        )


class DirectTransport:
    """Zero-dependency direct loopback / HTTPS `RemoteTransport` adapter."""

    def __init__(self, *, bind_host: str = "127.0.0.1", bind_port: int = 4310) -> None:
        """Initialize direct transport state."""
        self.bind_host = bind_host
        self.bind_port = bind_port
        self._started = False
        self.emitted_wakes: list[PushWakeSignal] = []

    async def start(self) -> None:
        """Mark direct transport ready."""
        self._started = True

    async def stop(self, *, drain_seconds: float = 30.0) -> None:
        """Drain and close direct transport cleanly."""
        _ = drain_seconds
        self._started = False

    async def emit_push_wake(self, signal: PushWakeSignal) -> bool:
        """Record wake signal locally (direct mode delivers live SSE directly)."""
        if not self._started:
            return False
        self.emitted_wakes.append(signal)
        return True

    @property
    def is_connected(self) -> bool:
        """Return whether direct listener is active."""
        return self._started

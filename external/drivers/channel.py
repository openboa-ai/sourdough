"""L6 Channel connector driver: constant-time HMAC inbound verification & outbound escalation."""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import TYPE_CHECKING

from external.drivers.http_connector import HttpConnectorDriver
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    PayloadTooLargeError,
    ValidationError,
)

if TYPE_CHECKING:
    from collections.abc import Collection

    import httpx

    from sourdough.foundation.clock import Clock
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.types import JsonObject
    from sourdough.security.gateway import DnsResolver

_WEBHOOK_MAX_SKEW_SECONDS = 300
_ASCII_EPOCH_RE = re.compile(r"^[0-9]{1,12}\Z")
_SUPPORTED_OUTBOUND_EVENTS: frozenset[str] = frozenset({"waiting_on_you", "periodic_briefing"})
_DEFAULT_OUTBOUND_EVENTS: frozenset[str] = frozenset({"waiting_on_you"})


def verify_channel_webhook_signature(
    *,
    raw_body: bytes,
    timestamp_header: str | None,
    signature_header: str | None,
    shared_secret: str,
    max_body_bytes: int,
    clock: Clock,
) -> str:
    """Verify webhook size, `+-300s` timestamp skew, and constant-time HMAC-SHA256 uniformly."""
    if len(raw_body) > max_body_bytes:
        raise PayloadTooLargeError(
            "webhook_payload_too_large",
            f"Inbound webhook body exceeds {max_body_bytes} bytes.",
        )
    if not timestamp_header or not signature_header or not shared_secret:
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
    clean_ts = timestamp_header.strip()
    if _ASCII_EPOCH_RE.fullmatch(clean_ts) is None:
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
    ts_val = int(clean_ts)

    now_epoch = int(clock.now_utc().timestamp())
    if abs(now_epoch - ts_val) > _WEBHOOK_MAX_SKEW_SECONDS:
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")

    signed_payload = f"{ts_val}.".encode("ascii") + raw_body
    expected_hex = hmac.new(
        shared_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    provided_lower = signature_header.strip().lower()
    provided_hex = provided_lower.removeprefix("sha256=")
    if not hmac.compare_digest(expected_hex.encode("ascii"), provided_hex.encode("utf-8")):
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
    return hashlib.sha256(signed_payload).hexdigest()


def _validate_outbound_events(events: Collection[str]) -> frozenset[str]:
    normalized = frozenset(e.strip() for e in events if e.strip())
    unknown = normalized - _SUPPORTED_OUTBOUND_EVENTS
    if unknown:
        raise ValidationError(
            "unsupported_channel_event",
            f"Unsupported outbound channel event(s): {', '.join(sorted(unknown))}.",
        )
    if not normalized:
        raise ValidationError(
            "empty_channel_outbound_events",
            "At least one supported outbound channel event must be configured.",
        )
    return normalized


class ChannelConnectorDriver:
    """Outbound `waiting_on_you` and optional `periodic_briefing` channel dispatcher."""

    def __init__(
        self,
        *,
        config: RuntimeConfig,
        outbound_events: Collection[str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: DnsResolver | None = None,
    ) -> None:
        """Initialize channel notification dispatcher over SSRF-pinned HTTP."""
        self._http = HttpConnectorDriver(config=config, transport=transport, resolver=resolver)
        self._outbound_events = (
            _DEFAULT_OUTBOUND_EVENTS
            if outbound_events is None
            else _validate_outbound_events(outbound_events)
        )

    async def send_notification(
        self,
        *,
        webhook_url: str,
        event_kind: str,
        payload: JsonObject,
        bearer_token: str | None = None,
        outbound_events: Collection[str] | None = None,
    ) -> int:
        """Deliver one calm outbound notification strictly within configured `outbound_events`."""
        clean_event = event_kind.strip()
        if clean_event not in _SUPPORTED_OUTBOUND_EVENTS:
            raise ValidationError(
                "unsupported_channel_event",
                f"Channel event '{event_kind}' is forbidden; only waiting_on_you and "
                "opted-in periodic_briefing are permitted.",
            )
        allowed = (
            self._outbound_events
            if outbound_events is None
            else _validate_outbound_events(outbound_events)
        )
        if clean_event not in allowed:
            raise AuthorizationError(
                "channel_event_not_opted_in",
                f"Channel event '{clean_event}' is not enabled in connector outbound_events.",
            )
        secret_headers = {"Authorization": f"Bearer {bearer_token}"} if bearer_token else {}
        body: JsonObject = {"event": clean_event, "payload": dict(payload)}
        res = await self._http.request(
            method="POST",
            url=webhook_url,
            secret_headers=secret_headers,
            json_body=body,
        )
        return res.status_code

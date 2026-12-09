"""Shared pure raw-body webhook HMAC signature & replay-window verification for external/."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Literal, TypedDict, Unpack

from sourdough.foundation.contracts.connector import AuthContext, RawWebhookRequest
from sourdough.foundation.errors import UnauthorizedError

WebhookPreset = Literal[
    "standard_webhooks",
    "stripe_v1",
    "github_sha256",
    "hmac_sha256_header",
]


class WebhookSignatureOptions(TypedDict, total=False):
    """Optional header and replay-window overrides for webhook signature checks."""

    signature_header: str
    timestamp_header: str
    replay_window_seconds: int


def header_get(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive HTTP header lookup returning empty string if absent."""
    low = name.lower()
    for key, val in headers.items():
        if key.lower() == low:
            return val
    return ""


def check_replay_window(ts_raw: str, received_at_ns: int, window_seconds: int) -> str:
    """Validate Unix-second webhook timestamp against replay window (<= window_seconds)."""
    cleaned = ts_raw.strip()
    if not cleaned or not cleaned.lstrip("-").isdigit():
        raise UnauthorizedError("Missing or invalid webhook timestamp header.")
    ts_s = int(cleaned)
    now_s = received_at_ns // 1_000_000_000
    if abs(now_s - ts_s) > window_seconds:
        raise UnauthorizedError(f"Webhook timestamp outside {window_seconds}s replay window.")
    return str(ts_s)


def _verify_standard_webhooks(
    raw_request: RawWebhookRequest, auth: AuthContext, window: int
) -> str:
    wid = header_get(raw_request.headers, "webhook-id")
    ts = check_replay_window(
        header_get(raw_request.headers, "webhook-timestamp"),
        raw_request.received_at_ns,
        window,
    )
    sigs = [
        s.split(",", 1)[1]
        for s in header_get(raw_request.headers, "webhook-signature").split()
        if s.startswith("v1,")
    ]
    signed = f"{wid}.{ts}.".encode() + raw_request.raw_body
    if not wid or not any(auth.verify_hmac_sha256(signed, sig) for sig in sigs):
        raise UnauthorizedError("Invalid standard_webhooks signature.")
    return wid


def _verify_stripe_v1(raw_request: RawWebhookRequest, auth: AuthContext, window: int) -> str:
    ts_raw = ""
    v1_sigs: list[str] = []
    for item in header_get(raw_request.headers, "stripe-signature").split(","):
        if "=" not in item:
            continue
        key, val = item.split("=", 1)
        clean_k = key.strip()
        clean_v = val.strip()
        if clean_k == "t" and not ts_raw:
            ts_raw = clean_v
        elif clean_k == "v1" and clean_v:
            v1_sigs.append(clean_v)
    ts = check_replay_window(ts_raw, raw_request.received_at_ns, window)
    signed = f"{ts}.".encode() + raw_request.raw_body
    if not v1_sigs or not any(auth.verify_hmac_sha256(signed, sig) for sig in v1_sigs):
        raise UnauthorizedError("Invalid stripe_v1 webhook signature.")
    return f"stripe:{ts}:{hashlib.sha256(raw_request.raw_body).hexdigest()[:16]}"


def verify_webhook_signature(
    *,
    preset: WebhookPreset,
    raw_request: RawWebhookRequest,
    auth: AuthContext,
    **options: Unpack[WebhookSignatureOptions],
) -> str:
    """Verify raw-body HMAC webhook signature and return a deterministic dedupe key."""
    signature_header = options.get("signature_header", "x-signature-256")
    timestamp_header = options.get("timestamp_header", "x-timestamp")
    replay_window_seconds = options.get("replay_window_seconds", 300)

    if preset == "standard_webhooks":
        return _verify_standard_webhooks(raw_request, auth, replay_window_seconds)

    if preset == "stripe_v1":
        return _verify_stripe_v1(raw_request, auth, replay_window_seconds)

    if preset == "github_sha256":
        sig = header_get(raw_request.headers, "x-hub-signature-256").removeprefix("sha256=")
        if not auth.verify_hmac_sha256(raw_request.raw_body, sig):
            raise UnauthorizedError("Invalid github_sha256 webhook signature.")
        return (
            header_get(raw_request.headers, "x-github-delivery")
            or hashlib.sha256(raw_request.raw_body).hexdigest()
        )

    sig = header_get(raw_request.headers, signature_header).removeprefix("sha256=")
    ts_raw = header_get(raw_request.headers, timestamp_header)
    if ts_raw:
        checked_ts = check_replay_window(ts_raw, raw_request.received_at_ns, replay_window_seconds)
        signed = f"{checked_ts}.".encode() + raw_request.raw_body
    else:
        signed = raw_request.raw_body
    if not auth.verify_hmac_sha256(signed, sig):
        raise UnauthorizedError("Invalid hmac_sha256_header webhook signature.")
    return hashlib.sha256(raw_request.raw_body).hexdigest()


__all__ = [
    "WebhookPreset",
    "WebhookSignatureOptions",
    "check_replay_window",
    "header_get",
    "verify_webhook_signature",
]

"""Unit tests for L5 FastAPI app shell, auth middleware, host routes, and body/host guards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from fastapi.testclient import TestClient

from sourdough.api import create_app
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.types import CompanyPolicy, DeviceKind, StepUpCredentialKind, sha256_hex
from sourdough.platform.sovereignty import HostOperatorStore
from sourdough.security.crypto import (
    canonical_http_signing_payload,
    generate_ed25519_keypair,
    sign_ed25519,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sourdough.api.context import MountedCompany
    from sourdough.platform.sovereignty import CompanyRecord, DeviceRecord


class _StubNode:
    def __init__(self, tmp_path: Path) -> None:
        self._config = RuntimeConfig(host="127.0.0.1")
        self._clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
        self._host_store = HostOperatorStore(tmp_path / "host.json")
        self._ready = True

    @property
    def config(self) -> RuntimeConfig:
        return self._config

    @property
    def clock(self) -> FixedClock:
        return self._clock

    @property
    def host_store(self) -> HostOperatorStore:
        return self._host_store

    def list_mounted_companies(self) -> tuple[MountedCompany, ...]:
        return ()

    def get_mounted_company(self, company_id: str) -> MountedCompany | None:
        _ = company_id
        return None

    def all_active_device_pubkeys(self) -> tuple[str, ...]:
        return ()

    def readiness_checks(self) -> tuple[bool, dict[str, str]]:
        return self._ready, {"sqlite": "ok" if self._ready else "degraded"}

    def create_company(
        self,
        *,
        slug: str,
        name: str,
        owner_display_name: str,
        owner_device_name: str,
        owner_device_kind: DeviceKind,
        owner_public_key_ed25519: str,
        step_up_credential_kind: StepUpCredentialKind,
        step_up_credential_id: str | None,
        step_up_public_key_cose: str | None,
        policy: CompanyPolicy | None,
        trace_id: str,
    ) -> tuple[MountedCompany, CompanyRecord, str, DeviceRecord, str, str]:
        _ = (
            slug,
            name,
            owner_display_name,
            owner_device_name,
            owner_device_kind,
            owner_public_key_ed25519,
            step_up_credential_kind,
            step_up_credential_id,
            step_up_public_key_cose,
            policy,
            trace_id,
        )
        raise NotImplementedError

    def import_company_bundle(
        self, *, bundle_bytes: bytes, caller_public_key_ed25519: str, trace_id: str
    ) -> dict[str, object]:
        _ = (bundle_bytes, caller_public_key_ed25519, trace_id)
        return {}

    def schedule_company_purge(self, company_id: str) -> None:
        _ = company_id

    async def destroy_sandboxes(self, company_id: str, sandbox_ids: tuple[str, ...]) -> None:
        _ = (company_id, sandbox_ids)

    async def configure_company_relay(self, company_id: str, relay_url: str | None) -> None:
        _ = (company_id, relay_url)

    def try_acquire_export_slot(self) -> bool:
        return True

    def release_export_slot(self) -> None:
        return None

    def try_acquire_blob_download_slot(self) -> bool:
        return True

    def release_blob_download_slot(self) -> None:
        return None

    def acquire_sse_slot(self, *, company_id: str, device_key: str) -> None:
        _ = (company_id, device_key)

    def release_sse_slot(self, *, company_id: str, device_key: str) -> None:
        _ = (company_id, device_key)


def _signed_headers(
    *,
    method: str,
    path_and_query: str,
    body: bytes,
    priv_b64u: str,
    pub_b64u: str,
    ts_s: str,
    nonce: str,
) -> dict[str, str]:
    payload = canonical_http_signing_payload(
        scope="host",
        method=method,
        path_and_query=path_and_query,
        timestamp_s=ts_s,
        nonce=nonce,
        body_sha256=sha256_hex(body),
    )
    return {
        "X-Sourdough-Key-Fingerprint": sha256_hex(pub_b64u),
        "X-Sourdough-Timestamp": ts_s,
        "X-Sourdough-Nonce": nonce,
        "X-Sourdough-Signature": sign_ed25519(priv_b64u, payload),
    }


def test_host_app_health_ready_host_header_bootstrap_and_signed_openapi(tmp_path: Path) -> None:
    """Verify security headers, DNS-rebinding Host guard, bootstrap pair, and signed host reads."""
    node = _StubNode(tmp_path)
    app = create_app(node)
    client = TestClient(app)

    r_health = client.get("/healthz")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"
    assert r_health.headers["X-Content-Type-Options"] == "nosniff"
    assert r_health.headers["X-Frame-Options"] == "DENY"

    # DNS-rebinding non-loopback Host header rejected with 403!
    r_evil = client.get("/healthz", headers={"Host": "evil.attacker.com"})
    assert r_evil.status_code == 403
    assert r_evil.json()["error"]["code"] == "invalid_loopback_host"

    # Readiness fail-closed 503 when checks degrade!
    assert client.get("/readyz").status_code == 200
    node._ready = False
    assert client.get("/readyz").status_code == 503

    # Unauthenticated /api/v1/openapi.json fails closed with 401 and propagates one trace ID!
    r_unauth = client.get("/api/v1/openapi.json")
    assert r_unauth.status_code == 401
    assert r_unauth.headers["X-Trace-Id"] == r_unauth.json()["error"]["trace_id"]

    # Invalid X-Trace-Id is sanitized once and matches between header and error body!
    r_bad_trace = client.get("/api/v1/openapi.json", headers={"X-Trace-Id": "bad\x00trace id!"})
    assert r_bad_trace.status_code == 401
    assert r_bad_trace.headers["X-Trace-Id"] == r_bad_trace.json()["error"]["trace_id"]
    assert len(r_bad_trace.headers["X-Trace-Id"]) == 32

    # Loopback bootstrap pairing enrolls a device key once, then rejects replay!
    kp = generate_ed25519_keypair()
    token = "boot_tok_secret_123"
    node.host_store.mint_bootstrap_token(
        sha256_hex(token),
        expires_iso=format_utc(node.clock.now_utc() + timedelta(seconds=60)),
    )
    r_pair = client.post(
        "/api/v1/host/bootstrap-pair",
        json={"token": token, "device_public_key_ed25519": kp.public_key_b64u},
    )
    assert r_pair.status_code == 200
    assert r_pair.json()["key_fingerprint_sha256"] == sha256_hex(kp.public_key_b64u)
    assert (
        client.post(
            "/api/v1/host/bootstrap-pair",
            json={"token": token, "device_public_key_ed25519": kp.public_key_b64u},
        ).status_code
        == 401
    )

    # Signed host request retrieves OpenAPI 3.1 schema and companies list!
    ts_s = str(int(node.clock.now_utc().timestamp()))
    hdrs = _signed_headers(
        method="GET",
        path_and_query="/api/v1/openapi.json",
        body=b"",
        priv_b64u=kp.private_key_b64u,
        pub_b64u=kp.public_key_b64u,
        ts_s=ts_s,
        nonce="n1",
    )
    r_oa = client.get("/api/v1/openapi.json", headers=hdrs)
    assert r_oa.status_code == 200
    oa_paths = r_oa.json()["paths"]
    for expected_path in (
        "/api/v1/companies",
        "/api/v1/companies/{company_id}/briefing",
        "/api/v1/companies/{company_id}/tasks",
        "/api/v1/companies/{company_id}/proposals",
        "/api/v1/companies/{company_id}/workspace/file",
        "/api/v1/companies/{company_id}/policy",
        "/api/v1/companies/{company_id}/audit",
        "/api/v1/companies/{company_id}/connectors",
        "/api/v1/companies/{company_id}/secrets",
        "/api/v1/companies/{company_id}/metrics",
    ):
        assert expected_path in oa_paths

    # Oversized Content-Length rejected with 413 before buffering!
    r_big = client.post(
        "/api/v1/companies",
        content=b"{}",
        headers={"Content-Length": str(10 * 1024 * 1024)},
    )
    assert r_big.status_code == 413
    assert r_big.json()["error"]["code"] == "request_body_too_large"
    assert r_big.headers["X-Content-Type-Options"] == "nosniff"

    # Malformed Content-Length values rejected with 400!
    for bad_cl in ("-1", "+10", "1_000", "abc"):
        r_bad = client.post("/api/v1/companies", content=b"{}", headers={"Content-Length": bad_cl})
        assert r_bad.status_code == 400
        assert r_bad.json()["error"]["code"] == "invalid_content_length"

    # Streaming chunked body exceeding limit rejected with 413 cleanly!
    def _oversized_chunks() -> Iterator[bytes]:
        chunk = b"a" * (512 * 1024)
        for _ in range(6):
            yield chunk

    r_stream_big = client.post("/api/v1/companies", content=_oversized_chunks())
    assert r_stream_big.status_code == 413
    assert r_stream_big.json()["error"]["code"] == "request_body_too_large"
    assert r_stream_big.headers["X-Frame-Options"] == "DENY"

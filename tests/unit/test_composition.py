"""Unit tests for L6 Composition Root: SourdoughNode, bundle import, and relay ASGI tunnel."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import tarfile
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.api import create_app
from sourdough.company.export_bundle import export_company_bundle_to_file
from sourdough.composition import SourdoughNode
from sourdough.composition.dispatch import (
    decode_relay_tunnel_body,
    dispatch_tunnel_request,
    is_relay_streaming_route,
    validate_relay_tunnel_path,
)
from sourdough.composition.imports import safe_extract_tar_members
from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import AuthorizationError, RateLimitError, ValidationError
from sourdough.security.crypto import generate_ed25519_keypair
from tests.fakes.llm import ScriptedLlmGateway
from tests.fakes.sandbox import InProcessSandboxProvider

if TYPE_CHECKING:
    from pathlib import Path


def _build_node(tmp_path: Path) -> SourdoughNode:
    cfg = RuntimeConfig(data_dir=str(tmp_path / "data"), host="127.0.0.1")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    return SourdoughNode(
        cfg,
        clock=clock,
        sandbox_provider=InProcessSandboxProvider(tmp_path / "sbx"),
        llm_gateway=ScriptedLlmGateway(),
    )


def test_sourdough_node_create_readiness_sse_slots_and_bundle_roundtrip(tmp_path: Path) -> None:
    """Verify isolated company provisioning, readiness, SSE limits, and export/import roundtrip."""
    node = _build_node(tmp_path)
    owner_kp = generate_ed25519_keypair()
    mounted, comp, _mid, _dev, _rec_priv, _rec_pub = node.create_company(
        slug="bakery",
        name="Bakery Co",
        owner_display_name="Founder",
        owner_device_name="MacBook",
        owner_device_kind="cli",
        owner_public_key_ed25519=owner_kp.public_key_b64u,
        step_up_credential_kind="none",
        step_up_credential_id=None,
        step_up_public_key_cose=None,
        policy=None,
        trace_id="tr_boot",
    )
    assert node.get_mounted_company(comp.company_id) is mounted
    assert owner_kp.public_key_b64u in node.all_active_device_pubkeys()
    ready, checks = node.readiness_checks()
    assert ready is True
    assert checks["sqlite_wal"] == "ok"

    # SSE per-device concurrency slots enforce ceilings and release cleanly!
    for _ in range(node.config.max_sse_streams_per_device):
        node.acquire_sse_slot(company_id=comp.company_id, device_key=owner_kp.public_key_b64u)
    with pytest.raises(RateLimitError):
        node.acquire_sse_slot(company_id=comp.company_id, device_key=owner_kp.public_key_b64u)
    for _ in range(node.config.max_sse_streams_per_device):
        node.release_sse_slot(company_id=comp.company_id, device_key=owner_kp.public_key_b64u)

    # Export declarative bundle and import onto a fresh node -> paused with fresh node key!
    out_bundle = export_company_bundle_to_file(
        company_id=comp.company_id,
        db=mounted.db,
        git=mounted.git,
        blob_store=mounted.blob_store,
        mode="declarative",
        tmp_dir=tmp_path / "exp_decl",
        clock=node.clock,
    )
    node2 = _build_node(tmp_path / "node2")
    imp = node2.import_company_bundle(
        bundle_bytes=out_bundle.read_bytes(),
        caller_public_key_ed25519=owner_kp.public_key_b64u,
        trace_id="tr_imp",
    )
    assert imp["mode"] == "declarative"
    assert imp["paused"] is True
    assert imp["new_node_public_key_ed25519"] != mounted.node_public_key_ed25519

    # Pause company before snapshot export, then verify non-owner caller is rejected on import!
    with mounted.db.write_tx() as tx:
        tx.execute("UPDATE company SET paused = 1 WHERE singleton = 1;")
    snap_bundle = export_company_bundle_to_file(
        company_id=comp.company_id,
        db=mounted.db,
        git=mounted.git,
        blob_store=mounted.blob_store,
        mode="snapshot",
        tmp_dir=tmp_path / "exp_snap",
        clock=node.clock,
    )
    stranger = generate_ed25519_keypair()
    node3 = _build_node(tmp_path / "node3")
    with pytest.raises(AuthorizationError):
        node3.import_company_bundle(
            bundle_bytes=snap_bundle.read_bytes(),
            caller_public_key_ed25519=stranger.public_key_b64u,
            trace_id="tr_snap_bad",
        )
    snap_ok = node3.import_company_bundle(
        bundle_bytes=snap_bundle.read_bytes(),
        caller_public_key_ed25519=owner_kp.public_key_b64u,
        trace_id="tr_snap_ok",
    )
    assert snap_ok["mode"] == "snapshot"
    assert snap_ok["paused"] is True

    async def _shutdown() -> None:
        await node.graceful_shutdown()
        await node2.graceful_shutdown()
        await node3.graceful_shutdown()

    asyncio.run(_shutdown())


def test_tar_extraction_rejects_symlinks_and_relay_tunnel_enforces_scope(tmp_path: Path) -> None:
    """Verify tar symlink rejection and bounded Noise_NK ASGI relay tunnel dispatch."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        sym = tarfile.TarInfo("evil_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)
    with pytest.raises(ValidationError):
        safe_extract_tar_members(buf.getvalue(), max_total_bytes=1024 * 1024)

    cid = "cmp_01900000000070008000000000000001"
    assert validate_relay_tunnel_path(cid, "/healthz") == "/healthz"
    assert validate_relay_tunnel_path(cid, f"/api/v1/companies/{cid}/briefing?x=1") is not None
    assert validate_relay_tunnel_path(cid, "/api/v1/companies/cmp_other/briefing") is None
    assert validate_relay_tunnel_path(cid, f"/api/v1/companies/{cid}/../other") is None
    assert is_relay_streaming_route(cid, f"/api/v1/companies/{cid}/events") is True
    assert decode_relay_tunnel_body({"body_b64": "not-valid!!!"})[0] is None

    node = _build_node(tmp_path)
    app = create_app(node)
    node.set_asgi_app(app)

    async def _run() -> None:
        req = json.dumps({"method": "GET", "path": "/healthz", "headers": {}}).encode("utf-8")
        resp_bytes = await dispatch_tunnel_request(
            asgi_app=app,
            max_response_bytes=node.config.max_response_bytes,
            company_id=cid,
            request_bytes=req,
            handshake_hash="h" * 64,
        )
        env = json.loads(resp_bytes.decode("utf-8"))
        assert env["status_code"] == 200
        body = json.loads(base64.b64decode(env["body_b64"]).decode("utf-8"))
        assert body["status"] == "ok"
        await node.graceful_shutdown()

    asyncio.run(_run())

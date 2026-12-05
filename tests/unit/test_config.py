"""Unit tests for RuntimeConfig CAS, RFC 7396 Merge Patch, SecretRef, and atomic persistence."""

from __future__ import annotations

import pathlib
import stat

import pytest

from sourdough.foundation.config import (
    BackendHealthEntry,
    BackendHealthReport,
    ConfigManager,
    RuntimeConfig,
)
from sourdough.foundation.errors import ValidationFailedError, VersionConflictError
from sourdough.foundation.scrubbing import REDACTED_SENTINEL


def test_config_get_returns_schema_hash_and_env_overrides(tmp_path: pathlib.Path) -> None:
    mgr = ConfigManager(
        tmp_path / "config.json",
        environ={"SOURDOUGH_INSTANCE_ID": "override-inst"},
    )
    health = BackendHealthReport(
        entries={"sandbox": BackendHealthEntry(backend="docker", available=True)}
    )
    snap = mgr.get(backend_health=health)
    assert snap.config.instance_id == "override-inst"
    assert snap.env_overrides == {"instance_id": "override-inst"}
    assert len(snap.base_hash) == 64
    assert "properties" in snap.json_schema
    assert snap.backend_health == health


def test_config_patch_enforces_cas_and_rfc7396_array_shrink_guard(
    tmp_path: pathlib.Path,
) -> None:
    cfg_path = tmp_path / "config.json"
    mgr = ConfigManager(cfg_path, environ={})
    snap1 = mgr.get()

    # Grow array succeeds without replace_paths.
    snap2 = mgr.patch(
        {"company": {"admin_ids": ["board:owner", "board:auditor"], "max_parallel_agents": 8}},
        base_hash=snap1.base_hash,
    )
    assert snap2.config.company.admin_ids == ["board:owner", "board:auditor"]
    assert snap2.config.company.max_parallel_agents == 8
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    # Stale base_hash fails with 409 VersionConflictError.
    with pytest.raises(VersionConflictError):
        mgr.patch({"company": {"max_parallel_agents": 2}}, base_hash=snap1.base_hash)

    # Shrinking array without replace_paths fails closed.
    with pytest.raises(ValidationFailedError, match="replace_paths"):
        mgr.patch({"company": {"admin_ids": ["board:owner"]}}, base_hash=snap2.base_hash)

    # Explicit replace_paths permits shrinking array cleanly.
    snap3 = mgr.patch(
        {"company": {"admin_ids": ["board:owner"]}},
        base_hash=snap2.base_hash,
        replace_paths=["company.admin_ids"],
    )
    assert snap3.config.company.admin_ids == ["board:owner"]


def test_config_rejects_redacted_sentinel_raw_secrets_and_remote_plaintext_http(
    tmp_path: pathlib.Path,
) -> None:
    cfg_path = tmp_path / "config.json"
    mgr = ConfigManager(cfg_path, environ={})
    snap = mgr.get()

    with pytest.raises(ValidationFailedError, match="redaction sentinel"):
        mgr.patch(
            {"execution_profiles": {"default": {"secret_ref": REDACTED_SENTINEL}}},
            base_hash=snap.base_hash,
        )

    raw_secret = "sk" + "-live-" + "0" * 24
    with pytest.raises(ValidationFailedError):
        mgr.patch(
            {"execution_profiles": {"default": {"secret_ref": raw_secret}}},
            base_hash=snap.base_hash,
        )

    with pytest.raises(ValidationFailedError):
        mgr.patch(
            {"sandbox_proxy": {"advertised_url": "http://proxy.example.com:8000"}},
            base_hash=snap.base_hash,
        )

    # Remote https:// is accepted; invalid previous patches never corrupted last-known-good state.
    updated = mgr.patch(
        {"sandbox_proxy": {"advertised_url": "https://proxy.example.com:8443"}},
        base_hash=snap.base_hash,
    )
    assert updated.config.sandbox_proxy.advertised_url == "https://proxy.example.com:8443"
    assert RuntimeConfig.model_validate_json(cfg_path.read_text(encoding="utf-8")) == updated.config

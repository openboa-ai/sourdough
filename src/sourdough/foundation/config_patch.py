"""Pure RFC 7396 Merge Patch, array-shrink guard, canonical SHA-256 hash, and SecretRef checks."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.scrubbing import contains_raw_secret, contains_redacted_sentinel

SECRET_REF_RE = re.compile(r"^(?:file|envref|keychain|kms):[A-Za-z0-9._/@:-]{1,128}$")
LOCAL_PROXY_HOSTS = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "::1",
        "control-plane",
        "host.docker.internal",
        "host.openshell.internal",
    }
)


def canonical_json_bytes(data: Mapping[str, Any]) -> bytes:
    """Serialize a mapping deterministically for SHA-256 CAS hashing."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def compute_config_hash(data: Mapping[str, Any]) -> str:
    """Return the canonical SHA-256 hex digest for base_hash CAS checks."""
    return hashlib.sha256(canonical_json_bytes(data)).hexdigest()


def validate_secret_ref(value: str, *, allow_empty: bool = False) -> str:
    """Validate opaque SecretRef format and reject raw secrets or redacted sentinels."""
    if not value:
        if allow_empty:
            return value
        raise ValueError("Secret reference must be non-empty.")
    if contains_redacted_sentinel(value):
        raise ValueError("Reserved redaction sentinel cannot be persisted as a secret reference.")
    if contains_raw_secret(value) or not SECRET_REF_RE.fullmatch(value):
        raise ValueError(
            "Invalid SecretRef format; expected one of file:*, envref:*, keychain:*, kms:*."
        )
    return value


def _check_array_shrink(
    current: list[object],
    proposed: object,
    path: str,
    replace_set: frozenset[str],
) -> None:
    if path in replace_set:
        return
    if proposed is None:
        raise ValidationFailedError(
            f"Deleting array field '{path}' requires listing '{path}' in replace_paths.",
            hint=f"Pass replace_paths=['{path}'] to explicitly replace or clear this array.",
        )
    if isinstance(proposed, list) and len(proposed) < len(current):
        raise ValidationFailedError(
            f"Shrinking array field '{path}' requires listing '{path}' in replace_paths.",
            hint=f"Pass replace_paths=['{path}'] to explicitly shrink this array.",
        )


def apply_rfc7396_patch(
    current: Mapping[str, Any],
    patch: Mapping[str, Any],
    *,
    replace_paths: Sequence[str] = (),
    _prefix: str = "",
) -> dict[str, Any]:
    """Apply RFC 7396 Merge Patch while protecting arrays from silent shrinkage/deletion."""
    if contains_redacted_sentinel(patch):
        raise ValidationFailedError(
            "Configuration patch contains the reserved redaction sentinel.",
            hint="Omit unchanged secret fields instead of sending '__SOURDOUGH_REDACTED__'.",
        )
    replace_set = frozenset(replace_paths)
    merged: dict[str, Any] = dict(current)
    for key, patch_val in patch.items():
        path = f"{_prefix}.{key}" if _prefix else key
        cur_val = merged.get(key)
        if isinstance(cur_val, list):
            _check_array_shrink(cur_val, patch_val, path, replace_set)
        if patch_val is None:
            merged.pop(key, None)
        elif isinstance(patch_val, Mapping) and isinstance(cur_val, Mapping):
            merged[key] = apply_rfc7396_patch(
                cur_val,
                patch_val,
                replace_paths=replace_paths,
                _prefix=path,
            )
        else:
            merged[key] = patch_val
    return merged


_ENV_OVERRIDE_MAP: dict[str, str] = {
    "SOURDOUGH_INSTANCE_ID": "instance_id",
    "SOURDOUGH_SANDBOX_RUNTIME": "sandbox.runtime",
    "SOURDOUGH_SANDBOX_IMAGE": "sandbox.image",
    "SOURDOUGH_DOCKER_PROXY_URL": "sandbox.docker.socket_proxy_url",
    "SOURDOUGH_DOCKER_NETWORK": "sandbox.docker.network_name",
    "SOURDOUGH_SECRETS_BACKEND": "secrets.backend",
    "SOURDOUGH_SANDBOX_PROXY_BIND_HOST": "sandbox_proxy.bind_host",
    "SOURDOUGH_SANDBOX_PROXY_BIND_PORT": "sandbox_proxy.bind_port",
    "SOURDOUGH_SANDBOX_PROXY_ADVERTISED_URL": "sandbox_proxy.advertised_url",
    "SOURDOUGH_ADMIN_BIND_HOST": "admin_ingress.bind_host",
    "SOURDOUGH_ADMIN_BIND_PORT": "admin_ingress.bind_port",
    "NATS_URL": "events.nats.url",
}


def collect_env_overrides(environ: Mapping[str, str]) -> dict[str, str]:
    """Collect active SOURDOUGH_* environment overrides mapped to config dot-paths."""
    return {path: environ[var] for var, path in _ENV_OVERRIDE_MAP.items() if environ.get(var)}


def apply_env_overrides(raw: dict[str, Any], overrides: Mapping[str, str]) -> dict[str, Any]:
    """Return a deep copy of raw with dot-path environment overrides applied."""
    if not overrides:
        return dict(raw)
    merged: dict[str, Any] = json.loads(json.dumps(raw))
    for path, val in overrides.items():
        parts = path.split(".")
        cursor = merged
        for part in parts[:-1]:
            nxt = cursor.setdefault(part, {})
            if not isinstance(nxt, dict):
                nxt = {}
                cursor[part] = nxt
            cursor = nxt
        cursor[parts[-1]] = val
    return merged

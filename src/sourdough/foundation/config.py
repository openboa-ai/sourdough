"""Immutable RuntimeConfig with fail-closed ENV=production startup invariants."""

from __future__ import annotations

import ipaddress
import pathlib
import re
import urllib.parse
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sourdough.foundation.types import validate_sandbox_image_ref

EnvKind = Literal["development", "test", "production"]
SandboxRuntimeKind = Literal["local_oci", "microvm", "gvisor", "in_memory_test"]

_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}\Z)[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*\Z"
)
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::"})


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    ip = _parse_ip(host)
    return ip is not None and ip.is_loopback


def _format_url_host(host: str) -> str:
    ip = _parse_ip(host)
    if isinstance(ip, ipaddress.IPv6Address):
        return f"[{ip.compressed}]"
    return host.lower()


def _validate_origin_entry(origin: str, *, require_https_non_loopback: bool) -> str:
    if not origin or origin != origin.strip():
        raise ValueError(f"WebAuthn origin must be trimmed and non-empty: {origin!r}")
    parsed = urllib.parse.urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Invalid WebAuthn origin URL: {origin!r}")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(f"WebAuthn origin must not include path, query, or fragment: {origin!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"WebAuthn origin must not contain credentials: {origin!r}")
    if (
        require_https_non_loopback
        and parsed.scheme != "https"
        and not _is_loopback_host(parsed.hostname)
    ):
        raise ValueError(f"Non-loopback WebAuthn origin must use https://: {origin!r}")
    return origin.rstrip("/")


def _validate_relay_url(url: str, *, env: EnvKind) -> None:
    if not url or url != url.strip():
        raise ValueError(f"Relay URL must be trimmed and non-empty: {url!r}")
    parsed = urllib.parse.urlsplit(url)
    allowed_schemes = {"wss"} if env == "production" else {"ws", "wss"}
    if parsed.scheme not in allowed_schemes or not parsed.hostname:
        raise ValueError(f"Relay URL {url!r} requires scheme in {sorted(allowed_schemes)}.")


class RuntimeConfig(BaseModel):
    """Authoritative internal engine bounds and startup configuration (deployment.md §4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Deployment & Host Topology
    env: EnvKind = "development"
    host: str = "127.0.0.1"
    port: int = Field(default=4310, ge=0, le=65535)
    data_dir: pathlib.Path = Field(default_factory=lambda: pathlib.Path.home() / ".sourdough")
    single_company: bool = False
    execution_suspended: bool = False
    host_operator_public_keys: tuple[str, ...] = ()
    host_bootstrap_relay_url: str | None = None
    default_relay_url: str | None = None

    # Security Fail-Closed Flags (unconditionally rejected in ENV=production or non-loopback)
    allow_plain_http_loopback_connectors: bool = False
    allow_local_dev_stepup: bool = True
    allow_local_cli_llm: bool = False
    tls_certfile: pathlib.Path | None = None
    tls_keyfile: pathlib.Path | None = None
    trusted_tls_proxy_ips: tuple[str, ...] = ()
    webauthn_rp_id: str | None = None
    webauthn_allowed_origins: tuple[str, ...] = ()
    sandbox_runtime_kind: SandboxRuntimeKind = "local_oci"
    default_sandbox_image: str = "sourdough-sandbox:local"

    # Lease, Drain & Turn Ceilings (deployment.md §4)
    lease_ttl_seconds: int = Field(default=60, ge=5, le=600)
    graceful_drain_seconds: int = Field(default=30, ge=1, le=300)
    max_turns_per_session: int = Field(default=50, ge=1, le=500)
    max_wall_clock_seconds: int = Field(default=1800, ge=30, le=86400)
    max_session_cost_micros: int = Field(default=10_000_000, ge=0)
    max_rollovers_per_task: int = Field(default=3, ge=0, le=20)
    max_child_depth: int = Field(default=2, ge=1, le=5)
    max_children_per_session: int = Field(default=8, ge=1, le=64)
    max_parallel_tool_calls: int = Field(default=8, ge=1, le=32)

    # Task Fan-Out, Timers, Strategic Choice & Waits
    max_child_tasks_per_task: int = Field(default=8, ge=1, le=64)
    max_spinoff_tasks_per_session: int = Field(default=4, ge=0, le=32)
    max_spinoff_depth: int = Field(default=3, ge=0, le=5)
    max_agent_spinoffs_per_day: int = Field(default=20, ge=0, le=200)
    max_active_tasks_per_company: int = Field(default=64, ge=1, le=1024)
    max_active_timers_per_agent: int = Field(default=16, ge=1, le=128)
    max_timers_scheduled_per_session: int = Field(default=4, ge=1, le=32)
    min_timer_delay_seconds: int = Field(default=60, ge=1, le=3600)
    max_strategic_choice_per_task: int = Field(default=1, ge=0, le=10)
    max_pending_strategic_choices_per_company: int = Field(default=3, ge=0, le=20)
    max_task_wait_seconds: int = Field(default=604_800, ge=60, le=2_592_000)
    max_child_session_wait_seconds: int = Field(default=7_200, ge=60, le=86_400)

    # Context, Output, Git & Blob Size Bounds (deployment.md §4)
    max_child_result_bytes: int = Field(default=8192, ge=512, le=131_072)
    max_inline_tool_result_bytes: int = Field(default=32_768, ge=1024, le=262_144)
    max_agent_memory_bytes: int = Field(default=8192, ge=512, le=65_536)
    max_charter_bytes: int = Field(default=4096, ge=512, le=32_768)
    max_memory_index_bytes: int = Field(default=2048, ge=256, le=16_384)
    max_skill_index_bytes: int = Field(default=4096, ge=512, le=32_768)
    max_recent_proposals: int = Field(default=10, ge=1, le=50)
    max_recent_proposals_bytes: int = Field(default=4096, ge=512, le=32_768)
    max_file_bytes: int = Field(default=16 * 1024 * 1024, ge=1024)
    max_commit_diff_bytes: int = Field(default=32 * 1024 * 1024, ge=1024)
    max_commit_diff_entries: int = Field(default=2048, ge=1, le=50_000)
    max_sandbox_scan_entries: int = Field(default=10_000, ge=1, le=200_000)
    max_company_blob_bytes: int = Field(default=10 * 1024 * 1024 * 1024, ge=1024)
    max_blob_bytes: int = Field(default=128 * 1024 * 1024, ge=1024)
    max_sandbox_input_bytes: int = Field(default=256 * 1024 * 1024, ge=1024)
    max_import_bundle_bytes: int = Field(default=256 * 1024 * 1024, ge=1024)
    max_import_git_objects: int = Field(default=100_000, ge=100)
    max_webhook_body_bytes: int = Field(default=1024 * 1024, ge=1024)
    max_response_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)

    # Merge Gate, Sandbox & Proposal Defaults
    max_merge_rebase_attempts: int = Field(default=3, ge=1, le=10)
    max_cas_retries: int = Field(default=5, ge=1, le=20)
    sandbox_idle_ttl_seconds: int = Field(default=300, ge=10, le=3600)
    sandbox_compute_second_micros: int = Field(default=0, ge=0)
    max_vcpu: int = Field(default=2, ge=1, le=16)
    max_memory_bytes: int = Field(default=2 * 1024 * 1024 * 1024, ge=64 * 1024 * 1024)
    max_disk_bytes: int = Field(default=4 * 1024 * 1024 * 1024, ge=64 * 1024 * 1024)
    max_pids: int = Field(default=256, ge=16, le=4096)
    default_proposal_ttl_seconds: int = Field(default=86_400 * 7, ge=60, le=86_400 * 30)
    gateway_connect_timeout_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    gateway_read_timeout_seconds: float = Field(default=60.0, gt=0.0, le=600.0)
    gateway_total_timeout_seconds: float = Field(default=120.0, gt=0.0, le=900.0)

    # HTTP & SSE Connection Admission Ceilings
    max_sse_streams_per_device: int = Field(default=4, ge=1, le=64)
    max_sse_streams_per_company: int = Field(default=32, ge=1, le=512)
    max_sse_streams_per_node: int = Field(default=128, ge=1, le=2048)
    max_server_concurrent_connections: int = Field(default=256, ge=1, le=4096)

    @field_validator("tls_certfile", "tls_keyfile", mode="before")
    @classmethod
    def _reject_blank_tls_path(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            if not value.strip() or value.strip() in {".", ".."}:
                raise ValueError("TLS file path cannot be empty or relative directory '.'.")
            return value
        if isinstance(value, pathlib.Path) and str(value) in {"", ".", ".."}:
            raise ValueError("TLS file path cannot be empty or '.'.")
        return value

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        if not value or value != value.strip() or any(ord(c) < 32 for c in value):
            raise ValueError(f"Invalid bind host: {value!r}")
        if _parse_ip(value) is None and _HOSTNAME_RE.fullmatch(value) is None:
            raise ValueError(f"Host must be a valid IP address or hostname: {value!r}")
        return value

    @field_validator("trusted_tls_proxy_ips")
    @classmethod
    def _validate_trusted_proxy_ips(cls, entries: tuple[str, ...]) -> tuple[str, ...]:
        for entry in entries:
            if not entry or entry != entry.strip():
                raise ValueError(f"trusted_tls_proxy_ips entry must be non-blank: {entry!r}")
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid IP/CIDR in trusted_tls_proxy_ips: {entry!r}") from exc
        return entries

    @field_validator("webauthn_rp_id")
    @classmethod
    def _validate_webauthn_rp_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value or value != value.strip():
            raise ValueError("webauthn_rp_id cannot be blank or have surrounding whitespace.")
        low = value.lower()
        if low in _WILDCARD_HOSTS or (
            _parse_ip(low) is None and _HOSTNAME_RE.fullmatch(low) is None
        ):
            raise ValueError(f"Invalid webauthn_rp_id: {value!r}")
        return low

    @property
    def is_loopback_bind(self) -> bool:
        """Return whether server host binds strictly to loopback."""
        return _is_loopback_host(self.host)

    @property
    def has_direct_tls(self) -> bool:
        """Return whether both TLS certificate and private key paths are configured."""
        return self.tls_certfile is not None and self.tls_keyfile is not None

    @property
    def resolved_webauthn_rp_ids(self) -> frozenset[str]:
        """Return authoritative server-owned WebAuthn RP IDs (never client Host header)."""
        if self.webauthn_rp_id is not None:
            return frozenset({self.webauthn_rp_id})
        if self.is_loopback_bind:
            return frozenset({"localhost", "127.0.0.1"})
        return frozenset({self.host.lower()})

    @property
    def resolved_webauthn_allowed_origins(self) -> frozenset[str]:
        """Return authoritative server-owned WebAuthn origins (never client Origin header)."""
        if self.webauthn_allowed_origins:
            return frozenset(o.rstrip("/") for o in self.webauthn_allowed_origins)
        if self.is_loopback_bind:
            hosts = ("localhost", "127.0.0.1", "[::1]")
            origins: set[str] = set()
            for scheme in ("http", "https"):
                for h in hosts:
                    origins.add(f"{scheme}://{h}")
                    if self.port > 0:
                        origins.add(f"{scheme}://{h}:{self.port}")
            return frozenset(origins)
        rp = _format_url_host(self.webauthn_rp_id or self.host)
        if self.port > 0:
            return frozenset({f"https://{rp}", f"https://{rp}:{self.port}"})
        return frozenset({f"https://{rp}"})

    @model_validator(mode="after")
    def _enforce_fail_closed_security(self) -> RuntimeConfig:
        self._check_tls_and_dev_flags()
        self._check_origins_relays_and_bounds()
        validate_sandbox_image_ref(
            self.default_sandbox_image,
            require_digest=(self.env == "production"),
        )
        if self.env == "production" and self.sandbox_runtime_kind not in ("microvm", "gvisor"):
            raise ValueError(
                "ENV=production requires MicroVM or user-space-kernel (gvisor) sandbox "
                "isolation; shared-kernel containers fail closed."
            )
        return self

    def _check_tls_and_dev_flags(self) -> None:
        if (self.tls_certfile is None) != (self.tls_keyfile is None):
            raise ValueError("tls_certfile and tls_keyfile must both be configured together.")
        if not self.is_loopback_bind and not self.has_direct_tls and not self.trusted_tls_proxy_ips:
            raise ValueError(
                "Non-loopback binds require direct TLS (tls_certfile + tls_keyfile) "
                "or an explicit trusted_tls_proxy_ips TLS terminator."
            )
        if self.allow_plain_http_loopback_connectors and (
            self.env == "production" or not self.is_loopback_bind
        ):
            raise ValueError(
                "allow_plain_http_loopback_connectors is forbidden in ENV=production "
                "or on non-loopback binds."
            )
        if self.allow_local_dev_stepup and (self.env == "production" or not self.is_loopback_bind):
            raise ValueError(
                "allow_local_dev_stepup is forbidden in ENV=production or on non-loopback binds."
            )
        if self.allow_local_cli_llm and (self.env == "production" or not self.is_loopback_bind):
            raise ValueError(
                "allow_local_cli_llm is forbidden in ENV=production or on non-loopback binds."
            )

    def _check_origins_relays_and_bounds(self) -> None:
        require_https = self.env == "production" or not self.is_loopback_bind
        for origin in self.webauthn_allowed_origins:
            _validate_origin_entry(origin, require_https_non_loopback=require_https)
        for relay_url in (self.default_relay_url, self.host_bootstrap_relay_url):
            if relay_url is not None:
                _validate_relay_url(relay_url, env=self.env)
        if self.max_company_blob_bytes < self.max_blob_bytes:
            raise ValueError("max_company_blob_bytes cannot be smaller than max_blob_bytes.")
        min_total = max(self.gateway_connect_timeout_seconds, self.gateway_read_timeout_seconds)
        if self.gateway_total_timeout_seconds < min_total:
            raise ValueError("gateway_total_timeout_seconds must be >= max(connect, read) timeout.")

"""Schema-validated RuntimeConfig (<SOURDOUGH_DATA_DIR>/config.json) with CAS & atomic save."""

from __future__ import annotations

import json
import os
import pathlib
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from sourdough.foundation.config_patch import (
    LOCAL_PROXY_HOSTS,
    apply_env_overrides,
    apply_rfc7396_patch,
    collect_env_overrides,
    compute_config_hash,
    validate_secret_ref,
)
from sourdough.foundation.contracts.state_models import ExternalEffectDisposition
from sourdough.foundation.contracts.types import AGENT_ID_RE
from sourdough.foundation.errors import ValidationFailedError, VersionConflictError
from sourdough.foundation.scrubbing import contains_redacted_sentinel


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExternalEffectPolicyConfig(_StrictModel):
    """Top-Down Hard Control mapping per-action external effect classes to dispositions."""

    read: ExternalEffectDisposition = "allow"
    internal_write: ExternalEffectDisposition = "allow"
    external_commit: ExternalEffectDisposition = "require_approval"
    financial_commit: ExternalEffectDisposition = "deny"


class CompanyConfig(_StrictModel):
    name: str = Field(default="sourdough-main", json_schema_extra={"reload": "live"})
    admin_ids: list[str] = Field(
        default_factory=lambda: ["board:owner"], json_schema_extra={"reload": "live"}
    )
    max_parallel_agents: int = Field(default=4, ge=1, le=64, json_schema_extra={"reload": "live"})
    denied_actions: list[str] = Field(default_factory=list, json_schema_extra={"reload": "live"})
    external_effect_policy: ExternalEffectPolicyConfig = Field(
        default_factory=ExternalEffectPolicyConfig, json_schema_extra={"reload": "live"}
    )
    max_loop_depth: int = Field(default=12, ge=2, le=64, json_schema_extra={"reload": "live"})
    max_review_rounds: int = Field(default=3, ge=1, le=20, json_schema_extra={"reload": "live"})
    dispatch_coalesce_seconds: float = Field(
        default=2.0, ge=0.0, le=30.0, json_schema_extra={"reload": "live"}
    )
    dreaming_profile_ref: str | None = Field(default=None, json_schema_extra={"reload": "live"})
    executive_agent_id: str = Field(default="ceo", json_schema_extra={"reload": "live"})
    default_outcome_review_seconds: int = Field(
        default=86400, ge=0, le=31_536_000, json_schema_extra={"reload": "live"}
    )

    @field_validator("executive_agent_id")
    @classmethod
    def _check_executive_agent_id(cls, value: str) -> str:
        clean = value.strip()
        if not AGENT_ID_RE.fullmatch(clean):
            raise ValueError(
                f"Invalid company.executive_agent_id '{value}' (expected lowercase identifier)."
            )
        return clean


class RateCardConfig(_StrictModel):
    input_per_1m_minor: int = Field(ge=0)
    output_per_1m_minor: int = Field(ge=0)
    cached_per_1m_minor: int = Field(default=0, ge=0)
    currency: str = "USD"
    minor_exponent: int = Field(default=6, ge=0, le=9)


class ExecutionProfileConfig(_StrictModel):
    adapter: str = "acp"
    provider: Literal["openai_codex", "anthropic_claude", "google_gemini"] = "openai_codex"
    model: str = "gpt-6.1-terra"
    reasoning_effort: Literal["low", "medium", "high"] = "medium"
    auth_mode: Literal["subscription_oauth", "api_key"] = "subscription_oauth"
    secret_ref: str = "file:openai_codex_oauth"
    billing_mode: Literal["api_usage", "subscription"] = "subscription"
    context_window_tokens: int = Field(default=200_000, ge=8192, le=4_000_000)
    session_rollover_ratio: float = Field(default=0.25, ge=0.0, le=0.95)
    sandbox_image: str | None = None

    @field_validator("secret_ref")
    @classmethod
    def _check_secret_ref(cls, value: str) -> str:
        return validate_secret_ref(value)


def default_execution_profiles() -> dict[str, ExecutionProfileConfig]:
    """Return built-in role-tiered profiles: executive (`ceo`) + standard (`default`)."""
    return {
        "default": ExecutionProfileConfig(model="gpt-6.1-terra"),
        "ceo": ExecutionProfileConfig(model="gpt-6.2-sol"),
    }


class NatsConfig(_StrictModel):
    url: str = Field(default="nats://nats:4222", json_schema_extra={"reload": "restart_required"})
    stream_name: str = Field(
        default="SOURDOUGH_EVENTS", json_schema_extra={"reload": "restart_required"}
    )
    duplicate_window_seconds: int = Field(
        default=180, ge=10, le=86400, json_schema_extra={"reload": "restart_required"}
    )


class EventsConfig(_StrictModel):
    transport: Literal["sql", "nats"] = Field(
        default="sql", json_schema_extra={"reload": "restart_required"}
    )
    nats: NatsConfig = Field(default_factory=NatsConfig)


class OpenShellConfig(_StrictModel):
    cluster: str | None = None
    workspace: str = "sd-sourdough-main"
    landlock_compatibility: Literal["hard_requirement", "best_effort"] = "hard_requirement"


class DockerConfig(_StrictModel):
    socket_proxy_url: str = "http://docker-proxy:2375"
    network_name: str = "sourdough_sandbox_internal"


class SandboxPolicyConfig(_StrictModel):
    read_only_root: bool = True
    allow_network: bool = False
    memory_mb: int = Field(default=2048, ge=128)
    cpu_cores: float = Field(default=2.0, gt=0.0)
    pids_limit: int = Field(default=256, ge=32)
    disk_mb: int = Field(default=2048, ge=128)
    idle_timeout_seconds: int = Field(default=600, ge=30)
    shift_timeout_seconds: int = Field(default=300, ge=10)
    max_llm_requests_per_shift: int = Field(default=24, ge=0, le=500)
    event_turn_limits: dict[str, int] = Field(
        default_factory=lambda: {
            "work.input_requested": 8,
            "work.triaged_in": 8,
            "memory.consolidation_due": 14,
            "default": 20,
        }
    )
    frozen: bool = True


class SandboxConfig(_StrictModel):
    runtime: Literal["openshell", "docker"] = Field(
        default="openshell", json_schema_extra={"reload": "restart_required"}
    )
    image: str = Field(default="sourdough-agent:dev", json_schema_extra={"reload": "live"})
    openshell: OpenShellConfig = Field(default_factory=OpenShellConfig)
    docker: DockerConfig = Field(default_factory=DockerConfig)
    policy: SandboxPolicyConfig = Field(default_factory=SandboxPolicyConfig)


class GitHubRepoConfig(_StrictModel):
    org: str = ""
    repo: str = ""
    remote_url: str = ""
    auth_secret_ref: str = ""

    @field_validator("auth_secret_ref")
    @classmethod
    def _check_auth_ref(cls, value: str) -> str:
        return validate_secret_ref(value, allow_empty=True)


class RepoConfig(_StrictModel):
    backend: Literal["local", "github", "generic"] = Field(
        default="local", json_schema_extra={"reload": "restart_required"}
    )
    default_branch: str = Field(default="main", json_schema_extra={"reload": "restart_required"})
    github: GitHubRepoConfig = Field(default_factory=GitHubRepoConfig)


class SecretsConfig(_StrictModel):
    backend: Literal["file", "env", "keychain"] = Field(
        default="file", json_schema_extra={"reload": "restart_required"}
    )
    secrets_dir: str = Field(
        default="/run/secrets", json_schema_extra={"reload": "restart_required"}
    )
    keychain_service: str | None = Field(
        default=None, json_schema_extra={"reload": "restart_required"}
    )
    env_prefix: str = Field(
        default="SOURDOUGH_SECRET_", json_schema_extra={"reload": "restart_required"}
    )


class LlmOAuthConfig(_StrictModel):
    """Optional standard OAuth2 refresh configuration for an LLM provider endpoint."""

    token_url: str
    client_id: str = ""
    client_secret_ref: str | None = None
    body_format: Literal["form", "json"] = "form"
    proactive_skew_seconds: int = Field(default=300, ge=0, le=3600)

    @field_validator("client_secret_ref")
    @classmethod
    def _check_client_secret_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_secret_ref(value, allow_empty=True) or None


class LlmProviderEndpointConfig(_StrictModel):
    upstream_base_url: str
    secret_ref: str
    auth_header: str = "Authorization"
    auth_prefix: str = "Bearer "
    billing_mode: Literal["api_usage", "subscription"] = "api_usage"
    oauth: LlmOAuthConfig | None = None

    @field_validator("secret_ref")
    @classmethod
    def _check_secret_ref(cls, value: str) -> str:
        return validate_secret_ref(value)


class LlmConfig(_StrictModel):
    rate_cards: dict[str, RateCardConfig] = Field(
        default_factory=dict, json_schema_extra={"reload": "live"}
    )
    providers: dict[str, LlmProviderEndpointConfig] = Field(
        default_factory=dict, json_schema_extra={"reload": "live"}
    )


class SandboxProxyConfig(_StrictModel):
    bind_host: str = Field(default="0.0.0.0", json_schema_extra={"reload": "restart_required"})
    bind_port: int = Field(
        default=8000, ge=1, le=65535, json_schema_extra={"reload": "restart_required"}
    )
    advertised_url: str = Field(
        default="http://control-plane:8000", json_schema_extra={"reload": "restart_required"}
    )
    shift_token_ttl_seconds: int = Field(
        default=900, ge=60, le=86400, json_schema_extra={"reload": "live"}
    )

    @field_validator("advertised_url")
    @classmethod
    def _enforce_tls_for_non_local(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("advertised_url must be a valid http(s) URL with hostname.")
        if parsed.scheme == "http" and parsed.hostname.lower() not in LOCAL_PROXY_HOSTS:
            raise ValueError(
                "Plaintext http:// advertised_url is prohibited outside local container gateways; "
                "use https://."
            )
        return value.rstrip("/")


class AdminIngressConfig(_StrictModel):
    bind_host: str = Field(default="0.0.0.0", json_schema_extra={"reload": "restart_required"})
    bind_port: int = Field(
        default=8080, ge=1, le=65535, json_schema_extra={"reload": "restart_required"}
    )


class AgentBudgetOverride(_StrictModel):
    """Audited per-agent daily budget override bounded by company hard ceilings."""

    daily_usd_minor: int | None = Field(default=None, ge=0)
    daily_tokens: int | None = Field(default=None, ge=0)
    updated_by: str = ""
    reason: str = ""
    work_id: str | None = None
    updated_at_ns: int = Field(default=0, ge=0)


class BudgetConfig(_StrictModel):
    """Dual USD + Token daily budget thermostat with UTC auto-resume & overrides."""

    enabled: bool = Field(default=True, json_schema_extra={"reload": "live"})
    company_daily_usd_minor: int = Field(
        default=200_000_000, ge=0, json_schema_extra={"reload": "live"}
    )
    company_daily_tokens: int = Field(
        default=100_000_000, ge=0, json_schema_extra={"reload": "live"}
    )
    agent_daily_usd_minor: int = Field(
        default=50_000_000, ge=0, json_schema_extra={"reload": "live"}
    )
    agent_daily_tokens: int = Field(default=30_000_000, ge=0, json_schema_extra={"reload": "live"})
    agent_overrides: dict[str, AgentBudgetOverride] = Field(
        default_factory=dict, json_schema_extra={"reload": "live"}
    )


class RuntimeConfig(_StrictModel):
    """Authoritative non-secret Control Plane configuration (SPEC.md §7)."""

    instance_id: str = Field(
        default="sourdough-main", json_schema_extra={"reload": "restart_required"}
    )
    company: CompanyConfig = Field(default_factory=CompanyConfig)
    budgets: BudgetConfig = Field(default_factory=BudgetConfig)
    execution_profiles: dict[str, ExecutionProfileConfig] = Field(
        default_factory=default_execution_profiles,
        json_schema_extra={"reload": "live"},
    )
    events: EventsConfig = Field(default_factory=EventsConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    repo: RepoConfig = Field(default_factory=RepoConfig)
    secrets: SecretsConfig = Field(default_factory=SecretsConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    sandbox_proxy: SandboxProxyConfig = Field(default_factory=SandboxProxyConfig)
    admin_ingress: AdminIngressConfig = Field(default_factory=AdminIngressConfig)


@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    """Return payload for config.get."""

    config: RuntimeConfig
    base_hash: str
    json_schema: dict[str, Any]
    env_overrides: dict[str, str]


_RUNTIME_CONFIG_JSON_SCHEMA: dict[str, Any] = RuntimeConfig.model_json_schema()


@dataclass(frozen=True, slots=True)
class _CachedConfigState:
    mtime_ns: int
    size: int
    env_key: tuple[tuple[str, str], ...]
    authored: dict[str, Any]
    base_hash: str
    effective: RuntimeConfig


class ConfigManager:
    """Manages atomic persistence, stat-cached reads, CAS updates & env-override resolution."""

    def __init__(
        self,
        config_path: pathlib.Path,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._path = config_path
        self._environ = os.environ if environ is None else environ
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._cache: _CachedConfigState | None = None

    @property
    def config_path(self) -> pathlib.Path:
        return self._path

    def _stat_key(self) -> tuple[int, int]:
        try:
            st = self._path.stat()
        except FileNotFoundError:
            return (-1, -1)
        return (st.st_mtime_ns, st.st_size)

    def _normalize_legacy_authored(self, parsed: dict[str, Any]) -> dict[str, Any]:
        """Translate retired persisted company.allow_live_connectors before strict validation."""
        company_raw = parsed.get("company")
        if not isinstance(company_raw, dict) or "allow_live_connectors" not in company_raw:
            return parsed
        normalized = dict(parsed)
        company_copy = dict(company_raw)
        legacy_val = company_copy.pop("allow_live_connectors")
        if not bool(legacy_val):
            # Fail-closed migration: preserve legacy disabled-live denial across all effect
            # classes until the Board explicitly configures company.external_effect_policy.
            existing_eff = company_copy.get("external_effect_policy")
            eff_map = dict(existing_eff) if isinstance(existing_eff, dict) else {}
            for effect_class in ("read", "internal_write", "external_commit", "financial_commit"):
                eff_map.setdefault(effect_class, "deny")
            company_copy["external_effect_policy"] = eff_map
        normalized["company"] = company_copy
        structlog.get_logger("sourdough.config").warning(
            "legacy_config_field_migrated",
            field="company.allow_live_connectors",
            previous_value=legacy_val,
            translated_external_effect_policy=company_copy.get("external_effect_policy"),
        )
        return normalized

    def materialize_legacy_live_connector_guard(self) -> bool:
        """Fail-closed migration when legacy live connectors exist with omitted/false guard."""
        with self._write_lock:
            raw: dict[str, Any] = {}
            if self._path.exists():
                loaded = json.loads(self._path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    raise ValidationFailedError("config.json root must be a JSON object.")
                if contains_redacted_sentinel(loaded):
                    raise ValidationFailedError("config.json contains reserved redaction sentinel.")
                raw = loaded
            company_raw = raw.get("company")
            company_map = dict(company_raw) if isinstance(company_raw, dict) else {}
            if "external_effect_policy" in company_map:
                return False
            if "allow_live_connectors" in company_map and bool(
                company_map["allow_live_connectors"]
            ):
                return False
            company_map.pop("allow_live_connectors", None)
            company_map["external_effect_policy"] = {
                "read": "deny",
                "internal_write": "deny",
                "external_commit": "deny",
                "financial_commit": "deny",
            }
            updated = dict(raw)
            updated["company"] = company_map
            validated = RuntimeConfig.model_validate(updated).model_dump(mode="json")
            self._atomic_write(validated)
            with self._lock:
                self._cache = None
            structlog.get_logger("sourdough.config").warning(
                "legacy_live_connector_guard_materialized",
                reason="legacy_live_connectors_without_explicit_effect_policy",
                external_effect_policy=company_map["external_effect_policy"],
            )
            return True

    def read_authored(self) -> dict[str, Any]:
        """Load and validate authored config.json with legacy field normalization."""
        return self._read_authored()

    def _read_authored(self) -> dict[str, Any]:
        if not self._path.exists():
            return RuntimeConfig().model_dump(mode="json")
        parsed = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValidationFailedError("config.json root must be a JSON object.")
        if contains_redacted_sentinel(parsed):
            raise ValidationFailedError("config.json contains reserved redaction sentinel.")
        normalized = self._normalize_legacy_authored(parsed)
        return RuntimeConfig.model_validate(normalized).model_dump(mode="json")

    def _build_effective(
        self, authored: dict[str, Any], env_overrides: Mapping[str, str]
    ) -> RuntimeConfig:
        effective_raw = apply_env_overrides(authored, env_overrides)
        try:
            return RuntimeConfig.model_validate(effective_raw)
        except ValidationError as exc:
            raise ValidationFailedError(f"Invalid effective RuntimeConfig: {exc}") from None

    def _load_cached(self) -> tuple[_CachedConfigState, dict[str, str]]:
        env_overrides = collect_env_overrides(self._environ)
        env_key = tuple(sorted(env_overrides.items()))
        mtime_ns, size = self._stat_key()
        with self._lock:
            cached = self._cache
            if (
                cached is not None
                and cached.mtime_ns == mtime_ns
                and cached.size == size
                and cached.env_key == env_key
            ):
                return cached, env_overrides
        authored = self._read_authored()
        base_hash = compute_config_hash(authored)
        effective = self._build_effective(authored, env_overrides)
        mtime_after, size_after = self._stat_key()
        state = _CachedConfigState(
            mtime_ns=mtime_ns,
            size=size,
            env_key=env_key,
            authored=authored,
            base_hash=base_hash,
            effective=effective,
        )
        if mtime_after == mtime_ns and size_after == size:
            with self._lock:
                self._cache = state
        return state, env_overrides

    def _atomic_write(self, data: Mapping[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(dir=self._path.parent, prefix=".config-", suffix=".tmp")
        tmp = pathlib.Path(tmp_name)
        fd_owned = True
        try:
            os.fchmod(fd, 0o600)
            fd_owned = False
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True, ensure_ascii=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._path)
        except Exception:
            if fd_owned:
                os.close(fd)
            tmp.unlink(missing_ok=True)
            raise

    def current_config(self) -> RuntimeConfig:
        """Return stat-cached effective RuntimeConfig with zero disk reads on steady-state paths."""
        state, _ = self._load_cached()
        return state.effective

    def get(self) -> ConfigSnapshot:
        """Load effective RuntimeConfig alongside authored base_hash and precomputed JSON Schema."""
        state, env_overrides = self._load_cached()
        return ConfigSnapshot(
            config=state.effective,
            base_hash=state.base_hash,
            json_schema=_RUNTIME_CONFIG_JSON_SCHEMA,
            env_overrides=env_overrides,
        )

    def preview_effective(
        self,
        patch: Mapping[str, Any],
        *,
        base_hash: str,
        replace_paths: Sequence[str] = (),
    ) -> tuple[ConfigSnapshot, RuntimeConfig]:
        """Validate CAS + RFC 7396 patch and return (current_snapshot, proposed_effective)."""
        cur_snap = self.get()
        if base_hash != cur_snap.base_hash:
            raise VersionConflictError(
                "Configuration changed concurrently (stale base_hash).",
                hint="Call GET /v1/admin/config to refresh base_hash before retrying.",
            )
        authored = self._read_authored()
        if base_hash != compute_config_hash(authored):
            raise VersionConflictError(
                "Configuration changed concurrently (stale base_hash).",
                hint="Call GET /v1/admin/config to refresh base_hash before retrying.",
            )
        merged = apply_rfc7396_patch(authored, patch, replace_paths=replace_paths)
        try:
            validated = RuntimeConfig.model_validate(merged).model_dump(mode="json")
        except ValidationError as exc:
            raise ValidationFailedError(
                f"RuntimeConfig validation failed: {exc}",
                hint="Verify field types, SecretRef syntax, and values against json_schema.",
            ) from None
        effective = self._build_effective(validated, collect_env_overrides(self._environ))
        return cur_snap, effective

    def patch(
        self,
        patch: Mapping[str, Any],
        *,
        base_hash: str,
        replace_paths: Sequence[str] = (),
    ) -> ConfigSnapshot:
        """Apply CAS-guarded RFC 7396 Merge Patch, persist atomically, and refresh cache."""
        with self._write_lock:
            authored = self._read_authored()
            if base_hash != compute_config_hash(authored):
                raise VersionConflictError(
                    "Configuration changed concurrently (stale base_hash).",
                    hint="Call GET /v1/admin/config to refresh base_hash before retrying.",
                )
            merged = apply_rfc7396_patch(authored, patch, replace_paths=replace_paths)
            try:
                validated = RuntimeConfig.model_validate(merged).model_dump(mode="json")
            except ValidationError as exc:
                raise ValidationFailedError(
                    f"RuntimeConfig validation failed: {exc}",
                    hint="Verify field types, SecretRef syntax, and values against json_schema.",
                ) from None
            self._atomic_write(validated)
            env_overrides = collect_env_overrides(self._environ)
            env_key = tuple(sorted(env_overrides.items()))
            mtime_ns, size = self._stat_key()
            next_hash = compute_config_hash(validated)
            effective = self._build_effective(validated, env_overrides)
            state = _CachedConfigState(mtime_ns, size, env_key, validated, next_hash, effective)
            with self._lock:
                self._cache = state
            return ConfigSnapshot(effective, next_hash, _RUNTIME_CONFIG_JSON_SCHEMA, env_overrides)

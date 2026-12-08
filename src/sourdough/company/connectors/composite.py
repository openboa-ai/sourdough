"""Composable 3-Channel ConnectorAdapter unifying Outbound, Inbound & View drivers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from sourdough.foundation.contracts.connector import (
    MAX_AGENT_GUIDE_BYTES,
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorCapabilities,
    ConnectorCapabilityGuide,
    ConnectorViewSpec,
    HealthStatus,
    HttpClient,
    InboundDriver,
    InvokeFailed,
    InvokeOutcome,
    NormalizedInboundEvent,
    OAuthConfig,
    OAuthDiscoverableAdapter,
    OutboundDriver,
    OutboundSessionContext,
    PinnableConnectorAdapter,
    RawWebhookRequest,
    ReconcileOutcome,
    ReconcileUnsupported,
    SelfDescribingConnectorAdapter,
    StaticActionAdapter,
    StreamOpenSpec,
    ViewDriver,
    WebhookParseResult,
)
from sourdough.foundation.errors import NotFoundError, ValidationFailedError


class ChannelBindingConfig(BaseModel):
    """Single channel binding inside a v2 connector config."""

    model_config = ConfigDict(extra="forbid")
    driver: str = Field(min_length=1, max_length=80)
    config: dict[str, Any] = Field(default_factory=dict)


class ChannelsConfig(BaseModel):
    """Optional outbound, inbound, and views channel bindings under one connector row."""

    model_config = ConfigDict(extra="forbid")
    outbound: ChannelBindingConfig | None = None
    inbound: ChannelBindingConfig | None = None
    views: ChannelBindingConfig | None = None


class CompositeConnectorConfig(BaseModel):
    """Validated v2 multi-channel connector configuration."""

    model_config = ConfigDict(extra="forbid")
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    event_topics: list[str] = Field(default_factory=list)
    agent_guide: str = Field(default="", max_length=MAX_AGENT_GUIDE_BYTES)

    @field_validator("agent_guide")
    @classmethod
    def _check_guide_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_AGENT_GUIDE_BYTES:
            raise ValueError(f"agent_guide must be <= {MAX_AGENT_GUIDE_BYTES} UTF-8 bytes.")
        return value


def is_v2_channel_config(raw_config: Mapping[str, Any] | None) -> bool:
    """Return True when raw_config declares the v2 multi-channel 'channels' envelope."""
    return isinstance(raw_config, Mapping) and isinstance(raw_config.get("channels"), Mapping)


class CompositeConnectorAdapter:
    """Plane 1 composite adapter binding OutboundDriver + InboundDriver + ViewDriver."""

    adapter_type = "composite"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_webhook_inbound=True,
        supports_stream_inbound=True,
        supports_idempotency_key=True,
        supports_reconcile=True,
        supports_views=True,
        supports_pinning=True,
        requires_explicit_read_only_policy=True,
        supports_oauth_discovery=True,
    )

    def __init__(
        self,
        *,
        outbound_drivers: Mapping[str, OutboundDriver],
        inbound_drivers: Mapping[str, InboundDriver],
        view_drivers: Mapping[str, ViewDriver],
    ) -> None:
        self._outbound = dict(outbound_drivers)
        self._inbound = dict(inbound_drivers)
        self._views = dict(view_drivers)

    @property
    def outbound_drivers(self) -> Mapping[str, OutboundDriver]:
        return self._outbound

    @property
    def inbound_drivers(self) -> Mapping[str, InboundDriver]:
        return self._inbound

    @property
    def view_drivers(self) -> Mapping[str, ViewDriver]:
        return self._views

    def config_schema(self) -> type[BaseModel]:
        return CompositeConnectorConfig

    def _resolve_outbound(
        self, config: BaseModel | None
    ) -> tuple[OutboundDriver, BaseModel] | None:
        if not isinstance(config, CompositeConnectorConfig) or config.channels.outbound is None:
            return None
        binding = config.channels.outbound
        drv = self._outbound.get(binding.driver)
        if drv is None:
            raise ValidationFailedError(
                f"Unknown outbound channel driver '{binding.driver}' "
                f"(installed: {sorted(self._outbound)})."
            )
        try:
            sub_cfg = drv.config_schema().model_validate(dict(binding.config))
        except ValidationError as exc:
            raise ValidationFailedError(
                f"Invalid outbound driver '{binding.driver}' config: {exc}"
            ) from exc
        return drv, sub_cfg

    def _resolve_inbound(self, config: BaseModel | None) -> tuple[InboundDriver, BaseModel] | None:
        if not isinstance(config, CompositeConnectorConfig) or config.channels.inbound is None:
            return None
        binding = config.channels.inbound
        drv = self._inbound.get(binding.driver)
        if drv is None:
            raise ValidationFailedError(
                f"Unknown inbound channel driver '{binding.driver}' "
                f"(installed: {sorted(self._inbound)})."
            )
        try:
            sub_cfg = drv.config_schema().model_validate(dict(binding.config))
        except ValidationError as exc:
            raise ValidationFailedError(
                f"Invalid inbound driver '{binding.driver}' config: {exc}"
            ) from exc
        return drv, sub_cfg

    def _resolve_views(self, config: BaseModel | None) -> tuple[ViewDriver, BaseModel] | None:
        if not isinstance(config, CompositeConnectorConfig) or config.channels.views is None:
            return None
        binding = config.channels.views
        drv = self._views.get(binding.driver)
        if drv is None:
            raise ValidationFailedError(
                f"Unknown view channel driver '{binding.driver}' "
                f"(installed: {sorted(self._views)})."
            )
        try:
            sub_cfg = drv.config_schema().model_validate(dict(binding.config))
        except ValidationError as exc:
            raise ValidationFailedError(
                f"Invalid view driver '{binding.driver}' config: {exc}"
            ) from exc
        return drv, sub_cfg

    def validate_raw_config(self, raw_config: Mapping[str, Any]) -> str:
        """Validate envelope plus every declared channel driver config strictly."""
        try:
            top = CompositeConnectorConfig.model_validate(dict(raw_config))
        except ValidationError as exc:
            raise ValidationFailedError(f"Invalid composite connector config: {exc}") from exc
        normalized_channels: dict[str, Any] = {}
        out_res = self._resolve_outbound(top)
        if out_res is not None and top.channels.outbound is not None:
            normalized_channels["outbound"] = {
                "driver": top.channels.outbound.driver,
                "config": out_res[1].model_dump(mode="json"),
            }
        in_res = self._resolve_inbound(top)
        if in_res is not None and top.channels.inbound is not None:
            normalized_channels["inbound"] = {
                "driver": top.channels.inbound.driver,
                "config": in_res[1].model_dump(mode="json"),
            }
        view_res = self._resolve_views(top)
        if view_res is not None and top.channels.views is not None:
            normalized_channels["views"] = {
                "driver": top.channels.views.driver,
                "config": view_res[1].model_dump(mode="json"),
            }
        merged = CompositeConnectorConfig.model_validate(
            {
                "channels": normalized_channels,
                "event_topics": list(top.event_topics),
                "agent_guide": top.agent_guide,
            }
        )
        return merged.model_dump_json()

    def supports_pinning_for_raw(self, raw_config: Mapping[str, Any] | None) -> bool:
        if not isinstance(raw_config, Mapping):
            return False
        channels = raw_config.get("channels")
        if not isinstance(channels, Mapping):
            return False
        outbound = channels.get("outbound")
        if not isinstance(outbound, Mapping):
            return False
        drv = self._outbound.get(str(outbound.get("driver") or ""))
        if drv is None:
            return False
        return bool(drv.capabilities.supports_pinning or isinstance(drv, PinnableConnectorAdapter))

    def requires_explicit_read_only_for_config(self, config: BaseModel | None) -> bool:
        resolved = self._resolve_outbound(config)
        if resolved is None:
            return False
        return bool(resolved[0].capabilities.requires_explicit_read_only_policy)

    def pin_verify_ttl_for_config(self, config: BaseModel | None) -> int | None:
        resolved = self._resolve_outbound(config)
        if resolved is None:
            return None
        val = getattr(resolved[1], "pin_verify_ttl_seconds", None)
        return int(val) if isinstance(val, int) and not isinstance(val, bool) else None

    def describe_capabilities(self, config: BaseModel | None = None) -> ConnectorCapabilityGuide:
        if not isinstance(config, CompositeConnectorConfig):
            return ConnectorCapabilityGuide()
        topics: set[str] = {t.strip() for t in config.event_topics if t.strip()}
        guides: list[str] = [config.agent_guide] if config.agent_guide.strip() else []
        for pair in (self._resolve_outbound(config), self._resolve_inbound(config)):
            if pair is not None and isinstance(pair[0], SelfDescribingConnectorAdapter):
                g = pair[0].describe_capabilities(pair[1])
                topics.update(t.strip() for t in g.event_topics if t.strip())
                if g.agent_guide.strip():
                    guides.append(g.agent_guide.strip())
        return ConnectorCapabilityGuide(
            event_topics=tuple(sorted(topics)),
            agent_guide=guides[0] if guides else "",
        )

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None:
        resolved = self._resolve_outbound(config)
        if resolved is None:
            return None
        return resolved[0].oauth_config(resolved[1])

    def discovery_url(self, config: BaseModel) -> str | None:
        resolved = self._resolve_outbound(config)
        if resolved is None or not isinstance(resolved[0], OAuthDiscoverableAdapter):
            return None
        return resolved[0].discovery_url(resolved[1])

    def apply_discovered_oauth(
        self, raw_config: Mapping[str, Any], oauth: OAuthConfig
    ) -> Mapping[str, Any]:
        merged = dict(raw_config)
        channels = dict(merged.get("channels") or {})
        outbound = dict(channels.get("outbound") or {})
        drv = self._outbound.get(str(outbound.get("driver") or ""))
        if drv is not None and isinstance(drv, OAuthDiscoverableAdapter):
            outbound["config"] = dict(
                drv.apply_discovered_oauth(dict(outbound.get("config") or {}), oauth)
            )
            channels["outbound"] = outbound
            merged["channels"] = channels
        return merged

    def apply_approved_pins(
        self, raw_config: Mapping[str, Any], approved_pins: Mapping[str, str]
    ) -> Mapping[str, Any]:
        merged = dict(raw_config)
        channels = dict(merged.get("channels") or {})
        outbound = dict(channels.get("outbound") or {})
        drv = self._outbound.get(str(outbound.get("driver") or ""))
        if drv is not None and isinstance(drv, PinnableConnectorAdapter):
            outbound["config"] = dict(
                drv.apply_approved_pins(dict(outbound.get("config") or {}), approved_pins)
            )
            channels["outbound"] = outbound
            merged["channels"] = channels
        return merged

    def extract_pinned_hashes(self, raw_config: Mapping[str, Any]) -> Mapping[str, str]:
        channels = raw_config.get("channels")
        if not isinstance(channels, Mapping):
            return {}
        outbound = channels.get("outbound")
        if not isinstance(outbound, Mapping):
            return {}
        drv = self._outbound.get(str(outbound.get("driver") or ""))
        if drv is None or not isinstance(drv, PinnableConnectorAdapter):
            return {}
        sub_cfg = outbound.get("config")
        return drv.extract_pinned_hashes(sub_cfg if isinstance(sub_cfg, Mapping) else {})

    async def preview_tools(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[tuple[ConnectorActionSpec, str]]:
        resolved = self._resolve_outbound(config)
        if resolved is None or not isinstance(resolved[0], PinnableConnectorAdapter):
            return ()
        return await resolved[0].preview_tools(resolved[1], http=http, auth=auth)

    def static_actions(self, config: BaseModel) -> Sequence[ConnectorActionSpec]:
        resolved = self._resolve_outbound(config)
        if resolved is None or not isinstance(resolved[0], StaticActionAdapter):
            return ()
        return resolved[0].static_actions(resolved[1])

    def has_static_outbound(self, config: BaseModel) -> bool:
        resolved = self._resolve_outbound(config)
        return resolved is not None and isinstance(resolved[0], StaticActionAdapter)

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        resolved = self._resolve_outbound(config)
        if resolved is None:
            return HealthStatus(ok=True, detail="Composite connector ready (no outbound channel).")
        return await resolved[0].health_check(resolved[1], http=http, auth=auth)

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        resolved = self._resolve_outbound(config)
        if resolved is None:
            return ()
        return await resolved[0].list_actions(resolved[1], http=http, auth=auth)

    async def invoke_with_session(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        session_ctx: OutboundSessionContext | None = None,
    ) -> tuple[InvokeOutcome, str | None]:
        resolved = self._resolve_outbound(config)
        if resolved is None:
            return (
                InvokeFailed(
                    error_code="not_found",
                    message="Composite connector has no outbound channel configured.",
                ),
                None,
            )
        return await resolved[0].invoke(
            request, resolved[1], http=http, auth=auth, session_ctx=session_ctx
        )

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        outcome, _ = await self.invoke_with_session(config, request, http=http, auth=auth)
        return outcome

    async def reconcile(
        self, config: BaseModel, idempotency_key: str, *, http: HttpClient, auth: AuthContext | None
    ) -> ReconcileOutcome:
        resolved = self._resolve_outbound(config)
        if resolved is None:
            return ReconcileUnsupported(reason="Composite connector has no outbound channel.")
        return await resolved[0].reconcile(resolved[1], idempotency_key, http=http, auth=auth)

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent] | WebhookParseResult:
        resolved = self._resolve_inbound(config)
        if resolved is None or resolved[0].mode != "webhook":
            raise ValidationFailedError(
                "Composite connector does not have a webhook inbound channel configured."
            )
        return await resolved[0].parse_webhook(resolved[1], raw_request, webhook_auth=webhook_auth)

    async def prepare_stream(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        last_event_id: str | None = None,
    ) -> StreamOpenSpec | None:
        resolved = self._resolve_inbound(config)
        if resolved is None or resolved[0].mode != "stream":
            return None
        return await resolved[0].prepare_stream(
            resolved[1], http=http, auth=auth, last_event_id=last_event_id
        )

    def parse_stream_event(
        self,
        config: BaseModel,
        *,
        event_id: str | None,
        event_type: str,
        data: str,
        now_ns: int,
    ) -> NormalizedInboundEvent | None:
        resolved = self._resolve_inbound(config)
        if resolved is None or resolved[0].mode != "stream":
            return None
        return resolved[0].parse_stream_event(
            resolved[1], event_id=event_id, event_type=event_type, data=data, now_ns=now_ns
        )

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        resolved = self._resolve_views(config)
        if resolved is None:
            return ()
        return resolved[0].list_views(resolved[1])

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        resolved = self._resolve_views(config)
        if resolved is None:
            raise NotFoundError(f"Composite connector has no view channel for '{view_id}'.")
        return await resolved[0].fetch_view(resolved[1], view_id, params, http=http, auth=auth)


__all__ = [
    "ChannelBindingConfig",
    "ChannelsConfig",
    "CompositeConnectorAdapter",
    "CompositeConnectorConfig",
    "is_v2_channel_config",
]

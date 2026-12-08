"""Entry-point plugin registering HttpWebhookAdapter and composable HTTP/Webhook drivers."""

from __future__ import annotations

from collections.abc import Sequence

from external.drivers.http_webhook.adapter import HttpWebhookAdapter
from external.drivers.http_webhook.channels import (
    HttpJsonOutboundDriver,
    HttpViewDriver,
    SseGenericInboundDriver,
    WebhookInboundDriver,
)
from sourdough.foundation.contracts.connector import (
    ConnectorAdapter,
    ConnectorPresetManifest,
    InboundDriver,
    OutboundDriver,
    ViewDriver,
)


class HttpWebhookPlugin:
    """ConnectorPlugin & ChannelDriverPlugin exporting HTTP, Webhook, SSE & View drivers."""

    def get_adapters(self) -> Sequence[ConnectorAdapter]:
        return (HttpWebhookAdapter(),)

    def get_presets(self) -> Sequence[ConnectorPresetManifest]:
        return ()

    def get_outbound_drivers(self) -> Sequence[OutboundDriver]:
        return (HttpJsonOutboundDriver(),)

    def get_inbound_drivers(self) -> Sequence[InboundDriver]:
        return (WebhookInboundDriver(), SseGenericInboundDriver())

    def get_view_drivers(self) -> Sequence[ViewDriver]:
        return (HttpViewDriver(),)


__all__ = ["HttpWebhookPlugin"]

"""Entry-point plugin registering HttpWebhookAdapter under sourdough.connectors."""

from __future__ import annotations

from collections.abc import Sequence

from external.drivers.http_webhook.adapter import HttpWebhookAdapter
from sourdough.foundation.contracts.connector import ConnectorAdapter, ConnectorPresetManifest


class HttpWebhookPlugin:
    """ConnectorPlugin exporting the lean HTTP & Webhook protocol driver."""

    def get_adapters(self) -> Sequence[ConnectorAdapter]:
        return (HttpWebhookAdapter(),)

    def get_presets(self) -> Sequence[ConnectorPresetManifest]:
        return ()


__all__ = ["HttpWebhookPlugin"]

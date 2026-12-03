"""Direct OpenTelemetry API/SDK + structlog JSON bootstrap wired to scrubbing.py (ADR-14)."""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import MutableMapping
from dataclasses import dataclass
from typing import Any, cast

import structlog
from opentelemetry import trace
from opentelemetry.propagate import inject as otel_inject
from opentelemetry.trace import Tracer

from sourdough.foundation.scrubbing import scrub_value

# Standard OpenTelemetry GenAI Semantic Convention attribute keys (ADR-14).
GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_PROVIDER_NAME = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_INPUT_MESSAGES = "gen_ai.input.messages"
GEN_AI_OUTPUT_MESSAGES = "gen_ai.output.messages"
GEN_AI_SYSTEM_INSTRUCTIONS = "gen_ai.system_instructions"


@dataclass(frozen=True, slots=True)
class TelemetryConfig:
    """Explicit telemetry settings (content capture defaults strictly OFF)."""

    service_name: str = "sourdough-server"
    instance_id: str = "default"
    otlp_endpoint: str | None = None
    capture_content: bool = False


def current_trace_id() -> str:
    """Return the active W3C 32-hex trace_id, or empty string if no valid span is active."""
    span_ctx = trace.get_current_span().get_span_context()
    if not span_ctx.is_valid:
        return ""
    return f"{span_ctx.trace_id:032x}"


def current_span_id() -> str:
    """Return the active W3C 16-hex span_id, or empty string if no valid span is active."""
    span_ctx = trace.get_current_span().get_span_context()
    if not span_ctx.is_valid:
        return ""
    return f"{span_ctx.span_id:016x}"


def inject_traceparent(headers: MutableMapping[str, str]) -> None:
    """Inject W3C traceparent/tracestate headers into outbound HTTP requests."""
    otel_inject(headers)


def _scrub_structlog_event(
    _logger: Any,
    _method_name: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Mandatory scrubbing + active W3C trace correlation processor for structlog."""
    tid = current_trace_id()
    sid = current_span_id()
    if tid and "trace_id" not in event_dict:
        event_dict["trace_id"] = tid
    if sid and "span_id" not in event_dict:
        event_dict["span_id"] = sid
    scrubbed = scrub_value(dict(event_dict))
    return cast(MutableMapping[str, Any], scrubbed)


def _try_enable_otlp(config: TelemetryConfig) -> bool:
    """Lazily enable opentelemetry-sdk OTLP exporter only when endpoint and extra are present."""
    if not config.otlp_endpoint:
        return False
    try:
        sdk_resources = importlib.import_module("opentelemetry.sdk.resources")
        sdk_trace = importlib.import_module("opentelemetry.sdk.trace")
        sdk_export = importlib.import_module("opentelemetry.sdk.trace.export")
        otlp_mod = importlib.import_module("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    except ModuleNotFoundError:
        return False

    resource = sdk_resources.Resource.create(
        {"service.name": config.service_name, "sourdough.instance_id": config.instance_id}
    )
    provider = sdk_trace.TracerProvider(resource=resource)
    exporter = otlp_mod.OTLPSpanExporter(endpoint=config.otlp_endpoint)
    provider.add_span_processor(sdk_export.BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return True


def configure_telemetry(config: TelemetryConfig | None = None) -> bool:
    """Configure structlog JSON + scrubbing and optional OTLP tracing.

    Returns True if an OTLP exporter was activated, False for local zero-infra fallback.
    """
    resolved = config or TelemetryConfig(
        otlp_endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or None,
    )
    otlp_enabled = _try_enable_otlp(resolved)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _scrub_structlog_event,
            structlog.processors.JSONRenderer(),
        ],
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=False,
    )
    return otlp_enabled


def get_tracer(name: str = "sourdough") -> Tracer:
    """Return an OpenTelemetry Tracer directly from the standard API."""
    return trace.get_tracer(name)


def get_logger(name: str = "sourdough") -> structlog.stdlib.BoundLogger:
    """Return a structlog logger bound with component name."""
    return cast(structlog.stdlib.BoundLogger, structlog.get_logger(name))

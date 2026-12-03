"""Unit tests for zero-infra telemetry bootstrap and mandatory structlog scrubbing."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr

from sourdough.foundation.scrubbing import REDACTED_SENTINEL
from sourdough.foundation.telemetry import (
    GEN_AI_OPERATION_NAME,
    TelemetryConfig,
    configure_telemetry,
    current_trace_id,
    get_logger,
    get_tracer,
)


def test_telemetry_defaults_content_capture_off_and_falls_back_locally() -> None:
    cfg = TelemetryConfig()
    assert cfg.capture_content is False
    assert GEN_AI_OPERATION_NAME == "gen_ai.operation.name"
    assert configure_telemetry(cfg) is False
    assert get_tracer("sourdough.test") is not None
    assert current_trace_id() == ""


def test_structlog_processor_scrubs_secrets_before_json_output() -> None:
    fake_key = "sk" + "-" + "0" * 24
    buf = io.StringIO()
    with redirect_stderr(buf):
        configure_telemetry(TelemetryConfig(service_name="test-svc"))
        logger = get_logger("test")
        logger.info(
            "proxy_request",
            authorization="Bearer " + "x" * 20,
            msg=f"token {fake_key} leaked",
        )
    line = buf.getvalue().strip().splitlines()[-1]
    parsed = json.loads(line)
    assert parsed["event"] == "proxy_request"
    assert parsed["authorization"] == REDACTED_SENTINEL
    assert "x" * 20 not in line
    assert fake_key not in line
    assert REDACTED_SENTINEL in parsed["msg"]

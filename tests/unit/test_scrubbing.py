"""Unit tests for shared secret redaction and single-consumption MaskedSecret."""

from __future__ import annotations

import pytest

from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.foundation.scrubbing import (
    REDACTED_SENTINEL,
    contains_raw_secret,
    contains_redacted_sentinel,
    scrub_text,
    scrub_value,
)


def test_masked_secret_hides_value_and_reveals_once() -> None:
    secret = MaskedSecret("top-secret-token-value")
    assert "top-secret" not in repr(secret)
    assert "top-secret" not in str(secret)
    before = secret.consumed
    assert before is False
    assert secret.reveal() == "top-secret-token-value"
    assert secret.consumed is True
    with pytest.raises(RuntimeError, match="already been consumed"):
        secret.reveal()


def test_masked_secret_rejects_empty_value() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        MaskedSecret("")


def test_scrub_text_redacts_tokens_and_headers() -> None:
    raw_token = "sk" + "-proj-" + "0" * 24
    raw_gh = "ghp" + "_" + "A" * 36
    sample = f"Authorization: Bearer abcdef1234567890 key={raw_token} gh={raw_gh}"
    assert contains_raw_secret(sample)
    scrubbed = scrub_text(sample)
    assert raw_token not in scrubbed
    assert raw_gh not in scrubbed
    assert "abcdef1234567890" not in scrubbed
    assert REDACTED_SENTINEL in scrubbed


def test_scrub_value_redacts_sensitive_keys_and_nested_structures() -> None:
    payload = {
        "agent_id": "ceo",
        "headers": {"Authorization": "Bearer supersecretvalue123", "Accept": "application/json"},
        "nested": [{"api_key": "plain-secret", "note": "ok"}],
    }
    scrubbed = scrub_value(payload)
    assert scrubbed["agent_id"] == "ceo"
    headers = scrubbed["headers"]
    assert isinstance(headers, dict)
    assert headers["Authorization"] == REDACTED_SENTINEL
    assert headers["Accept"] == "application/json"
    nested = scrubbed["nested"]
    assert isinstance(nested, list)
    assert isinstance(nested[0], dict)
    assert nested[0]["api_key"] == REDACTED_SENTINEL
    assert nested[0]["note"] == "ok"


def test_contains_redacted_sentinel_detects_nested_literal() -> None:
    assert contains_redacted_sentinel({"a": [1, {"b": REDACTED_SENTINEL}]}) is True
    assert contains_redacted_sentinel({"a": [1, {"b": "clean"}]}) is False

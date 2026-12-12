"""Unit and property tests for L0 foundation primitives (IDs, UTC clock, errors, config)."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import pathlib
from datetime import UTC, datetime, timedelta, tzinfo
from types import MappingProxyType

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import (
    FixedClock,
    format_utc,
    is_canonical_utc_str,
    next_utc_midnight,
    next_utc_month_start,
    parse_utc,
    utc_date_str,
    utc_month_start_str,
)
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError, StepUpRequiredError
from sourdough.foundation.ids import (
    ENTITY_PREFIXES,
    SLUG_PATTERN,
    generate_uuidv7_str,
    is_valid_id,
    is_valid_slug,
    new_id,
)
from sourdough.foundation.scrubbing import SecretScrubber, StreamingScrubber
from sourdough.foundation.types import (
    ArtifactRef,
    CancellationToken,
    MergeReceipt,
    canonical_json_dumps,
    validate_sandbox_image_ref,
)


class _NullOffsetTz(tzinfo):
    def utcoffset(self, _dt: datetime | None) -> None:
        return None

    def dst(self, _dt: datetime | None) -> None:
        return None

    def tzname(self, _dt: datetime | None) -> str:
        return "NULL"


def test_canonical_ids_cover_all_14_entities_stay_immutable_and_thread_safe() -> None:
    """Entity prefixes are read-only, monotonic under concurrency, and isolated from explicit ms."""
    assert len(ENTITY_PREFIXES) == 14
    assert isinstance(ENTITY_PREFIXES, MappingProxyType)
    assert is_valid_id(new_id("company"), "company")

    assert is_valid_slug("acme-ops")
    assert not is_valid_slug("Acme_Ops")
    assert not is_valid_slug("-bad")
    assert SLUG_PATTERN.match("acme\n") is None

    # Explicit future/past timestamp_ms must validate 48-bit bounds and never poison global state.
    with pytest.raises(ValueError, match="timestamp_ms"):
        generate_uuidv7_str(timestamp_ms=1 << 48)
    with pytest.raises(ValueError, match="timestamp_ms"):
        generate_uuidv7_str(timestamp_ms=-1)
    future_id = generate_uuidv7_str(timestamp_ms=2_000_000_000_000)
    now_id = generate_uuidv7_str()
    assert now_id < future_id

    # Multi-thread stress test: zero duplicate UUIDv7s and within-thread strict monotonicity.
    def _worker() -> list[str]:
        batch = [new_id("task") for _ in range(400)]
        assert batch == sorted(batch)
        assert len(set(batch)) == len(batch)
        return batch

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: _worker(), range(6)))
    flat = [item for batch in results for item in batch]
    assert len(set(flat)) == len(flat)


def test_clock_utc_codec_rejects_naive_arabic_digits_and_invalid_dates() -> None:
    """UTC helpers reject naive/null-offset datetimes, non-RFC3339 strings, and reverse advance."""
    dt = datetime(2026, 12, 31, 23, 59, 59, 123456, tzinfo=UTC)
    iso = format_utc(dt)
    assert iso == "2026-12-31T23:59:59.123456Z"
    assert parse_utc(iso) == dt
    assert utc_date_str(dt) == "2026-12-31"
    assert utc_month_start_str(dt) == "2026-12-01"
    assert format_utc(next_utc_midnight(dt)) == "2027-01-01T00:00:00.000000Z"
    assert format_utc(next_utc_month_start(dt)) == "2027-01-01T00:00:00.000000Z"

    # Zero-padded year < 1000 formatting stability
    early = datetime(99, 1, 2, 3, 4, 5, 6, tzinfo=UTC)
    assert format_utc(early) == "0099-01-02T03:04:05.000006Z"
    assert utc_date_str(early) == "0099-01-02"

    # Reject naive and null-offset tzinfo across all helpers
    naive = datetime(2026, 1, 1, 2, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    null_tz = datetime(2026, 1, 1, 2, 0, 0, tzinfo=_NullOffsetTz())
    for bad_dt in (naive, null_tz):
        for fn in (
            format_utc,
            utc_date_str,
            utc_month_start_str,
            next_utc_midnight,
            next_utc_month_start,
        ):
            with pytest.raises(ValueError, match="Naive"):
                fn(bad_dt)

    # Reject non-RFC-3339, Arabic-Indic digits, and impossible calendar dates
    arabic_ts = (
        "\u0662\u0660\u0662\u0666-\u0660\u0661-\u0660\u0661T"
        "\u0660\u0660:\u0660\u0660:\u0660\u0660.\u0660\u0660\u0660\u0660\u0660\u0660Z"
    )
    assert not is_canonical_utc_str(arabic_ts)
    assert not is_canonical_utc_str("2026-02-30T99:99:99.000000Z")
    for bad_raw in ("2026-W01-1T00:00:00Z", "20260101T000000Z", "2026-01-01T00:00:00"):
        with pytest.raises(ValueError, match="RFC 3339"):
            parse_utc(bad_raw)

    clock = FixedClock(dt)
    clock.advance(timedelta(seconds=2))
    assert clock.now_utc() == datetime(2027, 1, 1, 0, 0, 1, 123456, tzinfo=UTC)
    with pytest.raises(ValueError, match="non-negative"):
        clock.advance(timedelta(seconds=-1))


def test_secret_scrubber_covers_variants_binary_and_split_streams() -> None:
    """Scrubber catches encoded variants, JSON headers, PEM/PGP keys, binary bytes, and splits."""
    sec = 'café/my+secret"val=123'
    scrubber = SecretScrubber([sec])
    assert sec not in scrubber.scrub_text(canonical_json_dumps({"k": sec}))
    assert "my%2f" not in scrubber.scrub_text("caf%c3%a9%2fmy%2bsecret%22val%3d123")
    b64url = base64.urlsafe_b64encode(sec.encode("utf-8")).decode("ascii")
    assert b64url not in scrubber.scrub_text(b64url)

    # Basic auth: unpadded base64 and API-key username
    basic_scrubber = SecretScrubber()
    basic_scrubber.register_basic_auth("sk_live_api_key_as_user_12345", "password123")
    unpadded = base64.b64encode(b"sk_live_api_key_as_user_12345:password123").decode().rstrip("=")
    assert unpadded not in basic_scrubber.scrub_text(f"hdr={unpadded}")
    assert "sk_live_api_key_as_user_12345" not in basic_scrubber.scrub_text(
        "user=sk_live_api_key_as_user_12345"
    )

    # Non-UTF-8 bytes still scrub registered secrets
    bin_scrubber = SecretScrubber(["SUPER_SECRET_TOKEN_999"])
    scrubbed_b = bin_scrubber.scrub_bytes(b"Caf\xe9 error: secret=SUPER_SECRET_TOKEN_999")
    assert b"SUPER_SECRET_TOKEN_999" not in scrubbed_b
    assert b"[REDACTED:secret]" in scrubbed_b

    # Static JSON headers, truncated PEM, PGP block, &amp; query, github_pat_
    static_scrubber = SecretScrubber()
    json_hdr = (
        '{"Authorization": "Basic dXNlcjpwYXNzd29yZA==", '
        '"Authorization": "Token tok_secret_987654321"}'
    )
    cleaned_hdr = static_scrubber.scrub_text(json_hdr)
    assert "dXNlcjpwYXNzd29yZA==" not in cleaned_hdr
    assert "tok_secret_987654321" not in cleaned_hdr
    pem_dash = "-" * 5
    pem_begin = f"{pem_dash}BEGIN PRIVATE KEY{pem_dash}"
    pem_end = f"{pem_dash}END PRIVATE KEY{pem_dash}"
    assert "MIIEvQIBADAN" not in static_scrubber.scrub_text(f"{pem_begin}\nMIIEvQIBADAN")
    pgp_block = (
        f"{pem_dash}BEGIN PGP PRIVATE KEY BLOCK{pem_dash}\n"
        "PGP_BODY_SECRET\n"
        f"{pem_dash}END PGP PRIVATE KEY BLOCK{pem_dash}"
    )
    assert "PGP_BODY_SECRET" not in static_scrubber.scrub_text(pgp_block)
    assert "SECRET123456" not in static_scrubber.scrub_text(
        "https://ex.com?a=1&amp;api_key=SECRET123456"
    )
    gh_pat = "github_pat_" + ("A" * 30)
    assert gh_pat not in static_scrubber.scrub_text(gh_pat)

    # Split static token & split PEM & long (>128 char) dynamic secret in StreamingScrubber
    st_split = StreamingScrubber(SecretScrubber())
    sk_prefix = "sk-" + "ant-" + "1234567890123456"
    out_sk = st_split.feed(sk_prefix) + st_split.feed("LEAKED_TAIL") + st_split.flush()
    assert "LEAKED_TAIL" not in out_sk

    st_bearer = StreamingScrubber(SecretScrubber())
    out_b = (
        st_bearer.feed("Bearer 123456789012")
        + st_bearer.feed("LEAKED_SECOND_HALF")
        + st_bearer.flush()
    )
    assert "LEAKED_SECOND_HALF" not in out_b

    pem_key = f"{pem_begin}\n" + ("MIIEvQIBADAN" * 30) + f"\n{pem_end}"
    st_pem = StreamingScrubber(SecretScrubber())
    out_pem = (
        "".join(st_pem.feed(pem_key[i : i + 64]) for i in range(0, len(pem_key), 64))
        + st_pem.flush()
    )
    assert "MIIEvQIBADAN" not in out_pem
    assert "[REDACTED:secret]" in out_pem

    long_sec = "S" * 160
    long_sc = SecretScrubber()
    st_long = StreamingScrubber(long_sc)
    long_sc.register(long_sec)  # post-creation registration still adjusts dynamic overlap!
    out_long = (
        st_long.feed("pre " + long_sec[:80])
        + st_long.feed(long_sec[80:] + " post")
        + st_long.flush()
    )
    assert long_sec[:50] not in out_long
    assert "[REDACTED:secret]" in out_long

    # Dynamic & static secrets straddling `emit_end` followed by non-token whitespace must not leak
    straddle_secret = "test-secret-12345"
    st_dyn_straddle = SecretScrubber([straddle_secret]).create_stream_scrubber()
    out_dyn_straddle = (
        st_dyn_straddle.feed(f"prefix {straddle_secret}" + (" " * 120)) + st_dyn_straddle.flush()
    )
    assert out_dyn_straddle == "prefix [REDACTED:secret]" + (" " * 120)

    # Secret at index 0 retracts to 0 safely and emits once subsequent data advances past it
    st_zero = SecretScrubber([straddle_secret]).create_stream_scrubber()
    first_chunk = st_zero.feed(straddle_secret + (" " * 120))
    second_chunk = st_zero.feed(" tail-payload-after-secret")
    final_out = first_chunk + second_chunk + st_zero.flush()
    assert straddle_secret not in final_out
    assert final_out == "[REDACTED:secret]" + (" " * 120) + " tail-payload-after-secret"

    # Static credentials (Bearer / provider API key) straddling `emit_end` followed by spaces
    api_prefix = "sk-" + "ant-"
    static_api_key = f"{api_prefix}1234567890abcdef1234"
    st_static = SecretScrubber().create_stream_scrubber()
    out_static = st_static.feed(f"prefix {static_api_key}" + (" " * 120)) + st_static.flush()
    assert static_api_key not in out_static
    assert out_static == "prefix [REDACTED:secret]" + (" " * 120)

    st_bearer_ws = SecretScrubber().create_stream_scrubber()
    out_bearer_ws = (
        st_bearer_ws.feed("prefix Bearer superSecretToken12345" + (" " * 120))
        + st_bearer_ws.flush()
    )
    assert "superSecretToken12345" not in out_bearer_ws
    assert out_bearer_ws == "prefix Bearer [REDACTED:secret]" + (" " * 120)


def test_production_config_and_boundary_models_fail_closed() -> None:
    """Config, OCI grammar, canonical JSON, ArtifactRef, and MergeReceipt all fail closed."""
    dev_cfg = RuntimeConfig(env="development")
    assert dev_cfg.is_loopback_bind is True
    assert dev_cfg.max_turns_per_session == 50
    assert dev_cfg.max_company_blob_bytes == 10 * 1024 * 1024 * 1024

    # Empty/dot TLS strings and blank/malformed proxy IPs fail closed
    with pytest.raises(PydanticValidationError):
        RuntimeConfig.model_validate(
            {
                "host": "0.0.0.0",
                "allow_local_dev_stepup": False,
                "tls_certfile": "",
                "tls_keyfile": "",
            }
        )
    with pytest.raises(PydanticValidationError):
        RuntimeConfig(
            env="development",
            host="0.0.0.0",
            allow_local_dev_stepup=False,
            trusted_tls_proxy_ips=("",),
        )
    with pytest.raises(PydanticValidationError):
        RuntimeConfig(
            env="development",
            host="0.0.0.0",
            allow_local_dev_stepup=False,
            trusted_tls_proxy_ips=("not-an-ip",),
        )

    # Half-configured TLS on loopback fails closed
    with pytest.raises(PydanticValidationError):
        RuntimeConfig(
            env="development", tls_certfile=pathlib.Path("/tmp/cert.pem"), tls_keyfile=None
        )
    with pytest.raises(PydanticValidationError):
        RuntimeConfig(
            env="development", tls_certfile=None, tls_keyfile=pathlib.Path("/tmp/key.pem")
        )

    # IPv6 loopback, non-loopback IPv6 bracketing, port=0, blank rp_id, ws:// in prod
    v6_loop = RuntimeConfig(env="development", host="::1", port=0)
    assert v6_loop.is_loopback_bind is True
    assert "http://[::1]" in v6_loop.resolved_webauthn_allowed_origins
    assert not any(":0" in o for o in v6_loop.resolved_webauthn_allowed_origins)

    v6_pub = RuntimeConfig(
        env="development",
        host="2001:db8::1",
        allow_local_dev_stepup=False,
        trusted_tls_proxy_ips=("10.0.0.1",),
    )
    assert "https://[2001:db8::1]" in v6_pub.resolved_webauthn_allowed_origins

    with pytest.raises(PydanticValidationError):
        RuntimeConfig(env="development", webauthn_rp_id="   ")
    with pytest.raises(PydanticValidationError):
        RuntimeConfig(env="development", host=" 127.0.0.1")
    with pytest.raises(PydanticValidationError):
        RuntimeConfig(
            env="production",
            sandbox_runtime_kind="gvisor",
            default_sandbox_image="ghcr.io/openboa-ai/sandbox@sha256:" + ("a" * 64),
            allow_local_dev_stepup=False,
            default_relay_url="ws://insecure.example.com",
        )
    with pytest.raises(PydanticValidationError):
        RuntimeConfig(max_company_blob_bytes=1024, max_blob_bytes=10_000_000)
    with pytest.raises(PydanticValidationError):
        RuntimeConfig(gateway_connect_timeout_seconds=60.0, gateway_total_timeout_seconds=5.0)

    # Strict OCI grammar, JSON NaN/bytes, MergeReceipt, ArtifactRef
    digest = "@sha256:" + ("a" * 64)
    with pytest.raises(ValueError, match="port"):
        validate_sandbox_image_ref(f"localhost:99999/repo{digest}", require_digest=True)
    with pytest.raises(ValueError, match="OCI"):
        validate_sandbox_image_ref(f"UPPERORG/repo{digest}", require_digest=True)

    with pytest.raises(ValueError, match="Non-finite"):
        canonical_json_dumps({"a": float("nan")})
    with pytest.raises(TypeError, match="bytes"):
        canonical_json_dumps(b"abc")
    assert canonical_json_dumps(MappingProxyType({"b": 1, "a": 2})) == '{"a":2,"b":1}'

    with pytest.raises(PydanticValidationError):
        MergeReceipt(checks_executed=1, checks_passed=5, coverage_complete=True)
    with pytest.raises(PydanticValidationError):
        ArtifactRef(path="../escape", title="x", kind="file")
    with pytest.raises(PydanticValidationError):
        ArtifactRef(path="ok.md", title="   ", kind="file")

    # Errors contract
    err = StepUpRequiredError()
    assert err.http_status == 403
    env = ConflictError("cas_conflict", "Stale version", details={"expected": 1}).to_envelope(
        trace_id="trc_1"
    )
    payload = env.to_payload()
    assert isinstance(payload["error"], dict)
    assert payload["error"]["code"] == "cas_conflict"


async def test_cancellation_token_empty_reason_and_concurrent_cancel() -> None:
    """CancellationToken wakes concurrent waiters without deadlocking and preserves empty reason."""
    tok = CancellationToken()
    waiter = asyncio.create_task(tok.wait())
    await asyncio.sleep(0)
    tok.cancel("")
    assert await waiter == ""
    assert await tok.wait() == ""


@settings(max_examples=40, deadline=None)
@given(
    offset_a=st.integers(min_value=0, max_value=3_155_759_999_999_999),
    offset_b=st.integers(min_value=0, max_value=3_155_759_999_999_999),
)
def test_property_utc_timestamps_roundtrip_and_preserve_order(
    offset_a: int,
    offset_b: int,
) -> None:
    """Any two UTC datetimes roundtrip losslessly and sort identically as canonical strings."""
    epoch = datetime(2000, 1, 1, tzinfo=UTC)
    dt1 = epoch + timedelta(microseconds=offset_a)
    dt2 = epoch + timedelta(microseconds=offset_b)
    s1 = format_utc(dt1)
    s2 = format_utc(dt2)
    assert is_canonical_utc_str(s1)
    assert parse_utc(s1) == dt1
    assert (dt1 < dt2) == (s1 < s2)
    assert (dt1 == dt2) == (s1 == s2)


@settings(max_examples=40, deadline=None)
@given(
    secret=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-",
        min_size=12,
        max_size=40,
    ),
    split_idx=st.integers(min_value=1, max_value=39),
)
def test_property_streaming_scrubber_never_leaks_split_secret(
    secret: str,
    split_idx: int,
) -> None:
    """StreamingScrubber redacts arbitrary secrets regardless of chunk boundary split point."""
    scrubber = SecretScrubber([secret])
    stream = StreamingScrubber(scrubber)
    cut = min(split_idx, len(secret) - 1)
    out = stream.feed("prefix " + secret[:cut]) + stream.feed(secret[cut:] + " suffix")
    out += stream.flush()
    assert secret not in out
    assert "[REDACTED:secret]" in out


@settings(max_examples=30, deadline=None)
@given(
    pairs=st.lists(
        st.tuples(
            st.text(alphabet="abcdef", min_size=1, max_size=6),
            st.integers(min_value=-1000, max_value=1000),
        ),
        min_size=1,
        max_size=8,
        unique_by=lambda item: item[0],
    )
)
def test_property_canonical_json_dumps_is_key_order_invariant(
    pairs: list[tuple[str, int]],
) -> None:
    """Canonical JSON encoding produces byte-identical output regardless of dict insertion order."""
    forward = dict(pairs)
    reverse = dict(reversed(pairs))
    assert canonical_json_dumps(forward) == canonical_json_dumps(reverse)

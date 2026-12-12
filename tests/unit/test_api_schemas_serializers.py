"""Unit tests for L5 API schemas and deterministic record serializers."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError as PydanticValidationError

from sourdough.api.schemas import CreateCompanyRequest, CreateSecretRequest, ErrorEnvelope
from sourdough.api.serializers import (
    company_to_summary_dto,
    invite_to_dict,
    secret_to_dict,
)
from sourdough.company.presence import PresenceSnapshot
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.types import CompanyPolicy, sha256_hex
from sourdough.platform.sovereignty import CompanyRecord, PairingInviteRecord
from sourdough.security.secrets import SecretRecord


def test_api_schemas_forbid_extra_fields() -> None:
    """Closed Pydantic v2 request/response DTOs reject undeclared extra keys."""
    req = CreateCompanyRequest(slug="acme", name="Acme")
    assert req.slug == "acme"
    with pytest.raises(PydanticValidationError):
        CreateSecretRequest.model_validate(
            {"name": "API_KEY", "value": "sec", "unexpected": "boom"}
        )
    env = ErrorEnvelope.model_validate(
        {
            "error": {
                "code": "not_found",
                "message": "missing",
                "retryable": False,
                "trace_id": "trc_1",
            }
        }
    )
    assert env.error.code == "not_found"


def test_api_serializers_omit_secrets_and_raw_tokens() -> None:
    """Serializers expose metadata only (never secret plaintext, vault paths, or invite tokens)."""
    now_iso = format_utc(FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC)).now_utc())
    comp = CompanyRecord(
        company_id="cmp_1",
        slug="acme",
        name="Acme",
        status="active",
        paused=False,
        policy=CompanyPolicy(),
        node_public_key_ed25519="node_pub",
        owner_recovery_key_sha256=sha256_hex("rec"),
        relay_url=None,
        version=1,
        created_at=now_iso,
        updated_at=now_iso,
    )
    dto = company_to_summary_dto(
        comp,
        PresenceSnapshot(
            presence="quiet",
            reasons=(),
            sovereign_queue=(),
            working_sessions_count=0,
            pending_fulfillments_count=0,
        ),
    )
    assert dto.presence == "quiet"
    assert dto.company_id == "cmp_1"

    sec = SecretRecord(
        secret_id="sec_1",
        name="OPENAI_API_KEY",
        connector_id=None,
        store_ref="vault/cmp_1/sec_1",
        superseded_refs=(),
        status="active",
        version=1,
        revoked_at=None,
        created_at=now_iso,
        updated_at=now_iso,
    )
    sec_dict = secret_to_dict(sec)
    assert "store_ref" not in sec_dict
    assert "value" not in sec_dict
    assert sec_dict["name"] == "OPENAI_API_KEY"

    inv = PairingInviteRecord(
        invite_id="inv_1",
        token_sha256=sha256_hex("raw-token"),
        target_member_id=None,
        invited_role="operator",
        invited_display_name="Ops",
        created_by_member_id="mem_1",
        expires_at=now_iso,
        consumed_at=None,
        revoked_at=None,
        created_at=now_iso,
    )
    inv_dict = invite_to_dict(inv)
    assert "token_sha256" not in inv_dict
    assert "token" not in inv_dict
    assert inv_dict["invite_id"] == "inv_1"

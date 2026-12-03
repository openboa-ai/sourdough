"""Domain-neutral connector.<name>.financial.settled schema & deterministic keys (REQ-CEXT-06)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class FinancialSettledEvent(BaseModel):
    """Domain-neutral settled external financial event validated before ledger posting."""

    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=1)
    external_ref: str = Field(min_length=1)
    kind: Literal["revenue", "fee", "transfer", "refund"]
    currency: str = Field(default="USD", min_length=3, max_length=8)
    minor_exponent: int = Field(default=6, ge=0, le=9)
    amount_minor: int = Field(gt=0)
    settled_at_ns: int = Field(ge=0)
    summary: str = Field(default="")


def deterministic_external_idempotency_key(connector_name: str, external_ref: str) -> str:
    """Deterministic double-booking-proof ledger idempotency key (ADR-27)."""
    return f"ext:{connector_name}:{external_ref}"

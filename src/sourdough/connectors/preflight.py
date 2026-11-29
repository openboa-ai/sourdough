"""Canonical ExecutionPreFlightGate for actor fencing, connector bindings, grants, and taint."""

from __future__ import annotations

import sqlite3
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, NoReturn

from ..storage.contracts import FlowGuardProtocol
from ..work.claims import DutyRefused, ExecutionClaim, RunAuthority, resolve_run
from ..work import RunFenced
from .protocol import (
    ConnectorAdapter,
    ConnectorBinding,
    ConnectorEnvironmentMismatch,
    ConnectorGrant,
    ConnectorRefused,
    ConnectorUnauthorized,
    OperationSpec,
    validate_payload_against_schema,
)
from .registry import (
    ConnectorAdapterRegistry,
    read_connector_binding,
    read_connector_grants,
    validate_endpoint_and_hosts,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class ValidatedConnectorCall:
    """Verified connector binding, operation specs, adapter, grant, and endpoint."""

    binding: ConnectorBinding
    binding_op: OperationSpec
    manifest_op: OperationSpec
    adapter: ConnectorAdapter
    grant: ConnectorGrant
    clean_url: str
    clean_hosts: tuple[str, ...]


@dataclass(frozen=True)
class PreflightDenial:
    """Structured denial emitted when a connector pre-flight check fails."""

    code: str
    message: str
    category: Literal["refused", "unauthorized", "environment_mismatch"]


def verify_fenced_actor(
    db: sqlite3.Connection,
    claim: ExecutionClaim,
    *,
    expected_company_id: str | None = None,
    error_cls: type[Exception] = ConnectorUnauthorized,
) -> RunAuthority:
    """Verify live WorkRunClaim fencing and active non-revoked standing_grant."""
    if expected_company_id is not None and claim.company_id != expected_company_id:
        raise error_cls("Execution claim company_id does not match writer company_id")
    try:
        authority = resolve_run(db, claim)
        authority.require_current(claim.purpose)
    except (DutyRefused, RunFenced) as error:
        raise error_cls(str(error)) from error
    if authority.current_scope == "revoked":
        raise error_cls("Agent standing grant is revoked")
    return authority


def raise_preflight_denial(denial: PreflightDenial) -> NoReturn:
    """Raise the canonical ConnectorError subclass for a PreflightDenial."""
    if denial.category == "unauthorized":
        raise ConnectorUnauthorized(denial.message)
    if denial.category == "environment_mismatch":
        raise ConnectorEnvironmentMismatch(denial.message)
    raise ConnectorRefused(denial.message)


def preflight_connector_call(
    db: sqlite3.Connection,
    *,
    company_id: str,
    claim: ExecutionClaim,
    adapters: ConnectorAdapterRegistry,
    binding_id: str,
    operation: str,
    payload: Mapping[str, Any],
    expected_environment: str | None = None,
    flow_guard: FlowGuardProtocol | None = None,
    loopback_only: bool = False,
    validate_endpoint: bool = True,
) -> tuple[ValidatedConnectorCall | None, PreflightDenial | None]:
    """Validate binding status, environment, endpoint, manifest/binding schemas, grant, and taint.

    Does NOT check `restriction_cause` so callers such as `ConnectorProxy.invoke` can
    evaluate restrictions exclusively on the `execute` branch (keeping `lookup`/`replay`
    reconciliation unblocked).
    """
    clean_binding_id = binding_id.strip()
    clean_op = operation.strip()

    binding = read_connector_binding(
        db, company_id=company_id, binding_id=clean_binding_id
    )
    if binding is None or binding.status != "active":
        return None, PreflightDenial(
            code=f"connector_binding_inactive:{binding_id}",
            message=f"Active connector binding '{binding_id}' not found",
            category="refused",
        )

    if expected_environment is not None and binding.environment != expected_environment:
        return None, PreflightDenial(
            code=f"connector_environment_mismatch:{binding.environment}",
            message=(
                f"Connector binding '{binding_id}' environment '{binding.environment}' "
                f"does not match expected '{expected_environment}'"
            ),
            category="environment_mismatch",
        )

    clean_url = binding.endpoint_url
    clean_hosts = binding.allowed_hosts
    if validate_endpoint:
        try:
            clean_url, clean_hosts = validate_endpoint_and_hosts(
                binding.endpoint_url,
                binding.allowed_hosts,
                allow_loopback=True,
            )
        except ConnectorRefused as error:
            return None, PreflightDenial(
                code=f"connector_endpoint_invalid:{binding.binding_id}",
                message=str(error),
                category="refused",
            )
        parsed_host = (urllib.parse.urlparse(clean_url).hostname or "").lower()
        if loopback_only and parsed_host not in _LOOPBACK_HOSTS:
            return None, PreflightDenial(
                code=f"connector_environment_mismatch:{parsed_host}",
                message=(
                    f"ConnectorProxy loopback_only mode refused non-loopback host "
                    f"'{parsed_host}'"
                ),
                category="environment_mismatch",
            )
        if not loopback_only and clean_url.startswith("http://"):
            if parsed_host not in _LOOPBACK_HOSTS:
                return None, PreflightDenial(
                    code=f"connector_environment_mismatch:{parsed_host}",
                    message=(
                        "Plaintext http:// connector target is prohibited for "
                        "non-loopback hosts"
                    ),
                    category="environment_mismatch",
                )

    binding_op = binding.operation(clean_op)
    if binding_op is None:
        return None, PreflightDenial(
            code=f"connector_operation_unregistered:{operation}",
            message=(
                f"Operation '{operation}' is not registered on connector '{binding_id}'"
            ),
            category="refused",
        )

    try:
        adapter = adapters.get(binding.connector_kind)
    except ConnectorRefused as error:
        return None, PreflightDenial(
            code=f"connector_payload_invalid:{operation}",
            message=str(error),
            category="refused",
        )

    manifest_op = adapter.manifest.operation(clean_op)
    if manifest_op is None:
        return None, PreflightDenial(
            code=f"connector_operation_mismatch:{operation}",
            message=(
                f"Operation '{operation}' is not registered on connector '{binding_id}'"
            ),
            category="refused",
        )
    if binding_op.mode != manifest_op.mode:
        return None, PreflightDenial(
            code=f"connector_operation_mismatch:{operation}",
            message=(
                f"Operation '{operation}' mode mismatch between binding and "
                "adapter manifest"
            ),
            category="refused",
        )

    try:
        validate_payload_against_schema(payload, manifest_op.request_schema)
        validate_payload_against_schema(payload, binding_op.request_schema)
    except ConnectorRefused as error:
        return None, PreflightDenial(
            code=f"connector_payload_invalid:{operation}",
            message=str(error),
            category="refused",
        )

    agent_id = claim.founder_id
    grants = read_connector_grants(
        db,
        company_id=company_id,
        agent_id=agent_id,
        binding_id=binding.binding_id,
        active_only=True,
    )
    matching_grant = next(
        (
            g
            for g in grants
            if g.standing_grant_id == claim.grant_id
            and g.binding_revision == binding.revision
            and binding_op.name in g.allowed_operations
        ),
        None,
    )
    if matching_grant is None:
        return None, PreflightDenial(
            code=f"connector_grant_missing:{binding.binding_id}:{binding_op.name}",
            message=(
                f"Agent '{agent_id}' lacks an active connector_grant for "
                f"'{binding.binding_id}:r{binding.revision}' operation "
                f"'{binding_op.name}'"
            ),
            category="unauthorized",
        )

    if flow_guard is not None:
        if flow_guard.read_private_desk and binding.environment != "internal":
            return None, PreflightDenial(
                code="shift_flow_guard_private_desk_taint",
                message=(
                    "Cannot invoke external connector in the same shift after "
                    "reading private Desk data"
                ),
                category="unauthorized",
            )
        if flow_guard.read_peer_input and binding_op.mode in ("write", "effectful"):
            return None, PreflightDenial(
                code="shift_flow_guard_peer_input_taint",
                message=(
                    "Cannot invoke write or effectful connector in the same shift "
                    "after reading peer-authored messages, handoffs, or shared assets"
                ),
                category="unauthorized",
            )

    return (
        ValidatedConnectorCall(
            binding=binding,
            binding_op=binding_op,
            manifest_op=manifest_op,
            adapter=adapter,
            grant=matching_grant,
            clean_url=clean_url,
            clean_hosts=clean_hosts,
        ),
        None,
    )


def require_connector_preflight(
    db: sqlite3.Connection,
    *,
    company_id: str,
    claim: ExecutionClaim,
    adapters: ConnectorAdapterRegistry,
    binding_id: str,
    operation: str,
    payload: Mapping[str, Any],
    expected_environment: str | None = None,
    flow_guard: FlowGuardProtocol | None = None,
    loopback_only: bool = False,
    validate_endpoint: bool = True,
) -> ValidatedConnectorCall:
    """Run `preflight_connector_call` and raise the canonical ConnectorError on denial."""
    validated, denial = preflight_connector_call(
        db,
        company_id=company_id,
        claim=claim,
        adapters=adapters,
        binding_id=binding_id,
        operation=operation,
        payload=payload,
        expected_environment=expected_environment,
        flow_guard=flow_guard,
        loopback_only=loopback_only,
        validate_endpoint=validate_endpoint,
    )
    if denial is not None:
        raise_preflight_denial(denial)
    assert validated is not None
    return validated

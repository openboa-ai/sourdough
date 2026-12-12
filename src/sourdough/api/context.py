"""L5 NodeRuntime protocol and mounted per-company runtime container (decoupling L5 from L6)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from sourdough.company.merge_gate import MergeGateService
    from sourdough.company.monitor import CompanyEventBus, CompanyNodeSupervisor
    from sourdough.foundation.clock import Clock
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import (
        BlobStore,
        GitProvider,
        SandboxProvider,
        SecretStore,
    )
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import CompanyPolicy, DeviceKind, StepUpCredentialKind
    from sourdough.platform.db.runtime import CompanyDatabase
    from sourdough.platform.sovereignty import CompanyRecord, DeviceRecord, HostOperatorStore
    from sourdough.security.secrets import SecretService


@dataclass(slots=True)
class MountedCompany:
    """Live per-company isolated handles mounted inside one Sovereign Node process."""

    company_id: str
    db: CompanyDatabase
    git: GitProvider
    blob_store: BlobStore
    sandbox: SandboxProvider
    secret_store: SecretStore
    secret_service: SecretService
    merge_gate: MergeGateService
    event_bus: CompanyEventBus
    supervisor: CompanyNodeSupervisor
    scrubber: SecretScrubber
    node_private_key_ed25519: str
    node_public_key_ed25519: str


class NodeRuntime(Protocol):
    """L5 interface implemented by L6 `SourdoughNode` (and schema-only OpenAPI stub)."""

    @property
    def config(self) -> RuntimeConfig:
        """Return immutable startup `RuntimeConfig`."""

    @property
    def clock(self) -> Clock:
        """Return authoritative UTC clock."""

    @property
    def host_store(self) -> HostOperatorStore:
        """Return `<data_dir>/host.json` operator key & nonce store."""

    def list_mounted_companies(self) -> tuple[MountedCompany, ...]:
        """Return all currently mounted active companies."""

    def get_mounted_company(self, company_id: str) -> MountedCompany | None:
        """Lookup a mounted company by `company_id`."""

    def all_active_device_pubkeys(self) -> tuple[str, ...]:
        """Return all unrevoked device public keys across mounted companies for host reads."""

    def readiness_checks(self) -> tuple[bool, dict[str, str]]:
        """Execute fail-closed dependency & schema checks for `GET /readyz`."""

    def create_company(
        self,
        *,
        slug: str,
        name: str,
        owner_display_name: str,
        owner_device_name: str,
        owner_device_kind: DeviceKind,
        owner_public_key_ed25519: str,
        step_up_credential_kind: StepUpCredentialKind,
        step_up_credential_id: str | None,
        step_up_public_key_cose: str | None,
        policy: CompanyPolicy | None,
        trace_id: str,
    ) -> tuple[MountedCompany, CompanyRecord, str, DeviceRecord, str, str]:
        """Provision a physically isolated company and mount it live."""

    def import_company_bundle(
        self,
        *,
        bundle_bytes: bytes,
        caller_public_key_ed25519: str,
        trace_id: str,
    ) -> dict[str, object]:
        """Validate and import a declarative or snapshot `.tar.gz` bundle in paused state."""

    def schedule_company_purge(self, company_id: str) -> None:
        """Disconnect transport, unmount, and purge deleted company storage."""

    async def destroy_sandboxes(self, company_id: str, sandbox_ids: tuple[str, ...]) -> None:
        """Best-effort immediate teardown of active sandboxes (e.g. on 0ms Company Pause)."""

    async def configure_company_relay(self, company_id: str, relay_url: str | None) -> None:
        """Attach or detach outbound E2EE Relay transport for one company."""

    def try_acquire_export_slot(self) -> bool:
        """Non-blocking acquire of a per-node bounded export concurrency slot."""

    def release_export_slot(self) -> None:
        """Release a previously acquired per-node export concurrency slot."""

    def try_acquire_blob_download_slot(self) -> bool:
        """Non-blocking acquire of a per-node bounded blob download concurrency slot."""

    def release_blob_download_slot(self) -> None:
        """Release a previously acquired per-node blob download concurrency slot."""

    def acquire_sse_slot(self, *, company_id: str, device_key: str) -> None:
        """Atomically admit an SSE stream within per-device, company, and node ceilings."""

    def release_sse_slot(self, *, company_id: str, device_key: str) -> None:
        """Release a previously admitted SSE stream slot."""

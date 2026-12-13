"""L6 Composition Root (`SourdoughNode`): mounts isolated companies and wires all 6 Ports."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import pathlib
import shutil
import threading
import time
from typing import TYPE_CHECKING

import httpx

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.adapters.llm_cli import CliSubprocessLlmGateway, CompositeLlmGateway
from sourdough.adapters.llm_gateway import ProviderNativeLlmGateway
from sourdough.adapters.sandbox_local import LocalOciSandboxProvider
from sourdough.adapters.secret_vault import LocalAesGcmSecretStore
from sourdough.adapters.transport_relay import RelayDialer, websockets_relay_dialer
from sourdough.api.context import MountedCompany
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.monitor import CompanyEventBus, CompanyNodeSupervisor
from sourdough.company.tools import CompanyToolDependencies, build_company_tool_registry
from sourdough.company.triggers import (
    compute_next_cron_fire_for_trigger,
    get_trigger,
)
from sourdough.company.use_cases import purge_deleted_company_storage
from sourdough.composition.dispatch import ExternalDispatchHub
from sourdough.composition.imports import import_company_bundle
from sourdough.composition.relay_manager import (
    RelayLifecycleManager,
    load_or_create_ed25519_key,
)
from sourdough.foundation.clock import Clock, SystemClock, format_utc
from sourdough.foundation.errors import (
    ConflictError,
    RateLimitError,
    ServiceUnavailableError,
    SourdoughError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import ResolvedLlmTarget
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import (
    CompanyPolicy,
    DeviceKind,
    JsonObject,
    StepUpCredentialKind,
    cli_adapter_for_provider,
    provider_for_adapter_kind,
    sha256_hex,
)
from sourdough.platform.db.runtime import LATEST_SCHEMA_VERSION, CompanyDatabase
from sourdough.platform.llm_bindings import HostLlmBindingStore
from sourdough.platform.sovereignty import (
    CompanyRecord,
    DeviceRecord,
    HostOperatorStore,
    get_company,
    insert_company_bootstrap,
)
from sourdough.runtime.runner import SessionRunner
from sourdough.runtime.runner_helpers import infer_adapter_kind
from sourdough.security.crypto import generate_ed25519_keypair
from sourdough.security.gateway import OutboundTrafficGuard
from sourdough.security.secrets import (
    SecretService,
    get_active_secret_by_name,
    has_inactive_secret_by_name,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import (
        BlobStore,
        GitProvider,
        LlmGateway,
        SandboxProvider,
        SecretStore,
        ToolContext,
    )
    from sourdough.platform.db.runtime import SqlWriteHandle

_LOGGER = logging.getLogger(__name__)


_PROVIDER_API_KEY_ENV: dict[str, str] = {
    "anthropic-native": "ANTHROPIC_API_KEY",
    "openai-native": "OPENAI_API_KEY",
    "google-native": "GEMINI_API_KEY",
    "openai-compat": "OPENAI_API_KEY",
}
_PROVIDER_BASE_URL_ENV: dict[str, str] = {
    "anthropic-native": "ANTHROPIC_BASE_URL",
    "openai-native": "OPENAI_BASE_URL",
    "google-native": "GEMINI_BASE_URL",
    "openai-compat": "OPENAI_BASE_URL",
}


def _load_or_create_node_key(company_dir: pathlib.Path) -> tuple[str, str]:
    kp = load_or_create_ed25519_key(company_dir / "node.key")
    return kp.private_key_b64u, kp.public_key_b64u


def _resolve_and_verify_sandbox_provider(
    *,
    config: RuntimeConfig,
    work_root: pathlib.Path,
    injected: SandboxProvider | None,
) -> SandboxProvider:
    """Instantiate and fail-closed verify the sandbox backend requested by `config`."""
    kind = config.sandbox_runtime_kind
    if injected is not None:
        if isinstance(injected, LocalOciSandboxProvider):
            if kind == "microvm":
                raise ValidationError(
                    "sandbox_backend_mismatch",
                    "sandbox_runtime_kind='microvm' cannot use LocalOciSandboxProvider.",
                )
            if kind == "gvisor" and injected.isolation_mode != "gvisor":
                raise ValidationError(
                    "sandbox_backend_mismatch",
                    "sandbox_runtime_kind='gvisor' requires isolation_mode='gvisor' (runsc).",
                )
        return injected

    if kind == "local_oci":
        return LocalOciSandboxProvider(
            work_root=work_root,
            isolation_mode="local_oci",
            require_hard_disk_quota=(config.env == "production"),
            require_digest_pinned_image=(config.env == "production"),
        )
    if kind == "gvisor":
        provider = LocalOciSandboxProvider(
            work_root=work_root,
            isolation_mode="gvisor",
            oci_runtime_flag="runsc",
            require_hard_disk_quota=True,
            require_digest_pinned_image=(config.env == "production"),
        )
        if config.env == "production":
            ready, detail = provider.verify_backend_ready()
            if not ready:
                raise ServiceUnavailableError(
                    "sandbox_backend_unavailable",
                    f"ENV=production gvisor sandbox backend unavailable: {detail}.",
                    remediation="Install and configure Docker + gVisor runsc before startup.",
                )
        return provider
    raise ValidationError(
        "sandbox_backend_not_configured",
        f"sandbox_runtime_kind='{kind}' requires an explicitly wired SandboxProvider backend.",
    )


class SourdoughNode:
    """Authoritative L6 Composition Root managing physically isolated mounted companies."""

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        clock: Clock | None = None,
        git_provider: GitProvider | None = None,
        blob_store: BlobStore | None = None,
        sandbox_provider: SandboxProvider | None = None,
        secret_store: SecretStore | None = None,
        llm_gateway: LlmGateway | None = None,
        relay_dialer: RelayDialer | None = None,
    ) -> None:
        """Initialize node directories, host store, and all 6 swappable ports."""
        self._config = config
        self._clock: Clock = clock or SystemClock()
        self._data_dir = pathlib.Path(config.data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        (self._data_dir / "companies").mkdir(parents=True, exist_ok=True)

        self._host_store = HostOperatorStore(
            self._data_dir,
            initial_public_keys=config.host_operator_public_keys,
        )
        self._llm_bindings = HostLlmBindingStore(self._data_dir)
        self._git: GitProvider = git_provider or DulwichGitProvider(
            self._data_dir,
            max_import_bytes=config.max_import_bundle_bytes,
            max_import_git_objects=config.max_import_git_objects,
        )
        self._blobs: BlobStore = blob_store or LocalBlobStore(self._data_dir)
        self._sandbox: SandboxProvider = _resolve_and_verify_sandbox_provider(
            config=config,
            work_root=self._data_dir / "sandboxes",
            injected=sandbox_provider,
        )
        self._secret_store: SecretStore = secret_store or LocalAesGcmSecretStore(self._data_dir)
        if llm_gateway is not None:
            self._llm: LlmGateway = llm_gateway
        else:
            http_gw = ProviderNativeLlmGateway(max_response_bytes=config.max_response_bytes)
            self._llm = (
                CompositeLlmGateway(
                    http_gateway=http_gw,
                    cli_gateway=CliSubprocessLlmGateway(
                        data_dir=self._data_dir,
                        allow_local_cli_llm=True,
                        max_response_bytes=config.max_response_bytes,
                    ),
                )
                if config.allow_local_cli_llm
                else http_gw
            )
        self._relay_dialer: RelayDialer = relay_dialer or websockets_relay_dialer
        self._mounted: dict[str, MountedCompany] = {}
        self._bg_task: asyncio.Task[None] | None = None
        self._purge_tasks: set[asyncio.Task[None]] = set()
        self._stop_event = asyncio.Event()
        self._dispatch_hub = ExternalDispatchHub(
            config=config,
            clock=self._clock,
            llm=self._llm,
            llm_base_url_resolver=self._resolve_default_llm_base_url,
        )
        self._asgi_app: ASGIApp | None = None
        self._relays = RelayLifecycleManager(
            data_dir=self._data_dir,
            config=config,
            clock=self._clock,
            dialer=self._relay_dialer,
            mounted=self._mounted,
            asgi_app_getter=lambda: self._asgi_app,
            stop_event=self._stop_event,
        )
        self._export_semaphore = threading.BoundedSemaphore(2)
        self._blob_download_semaphore = threading.BoundedSemaphore(4)
        self._sse_lock = threading.Lock()
        self._sse_total = 0
        self._sse_by_company: dict[str, int] = {}
        self._sse_by_device: dict[str, int] = {}
        self._mount_existing_companies()

    def try_acquire_export_slot(self) -> bool:
        """Non-blocking acquire of a node-wide company export concurrency slot."""
        return self._export_semaphore.acquire(blocking=False)

    def release_export_slot(self) -> None:
        """Release a previously acquired node-wide company export concurrency slot."""
        self._export_semaphore.release()

    def try_acquire_blob_download_slot(self) -> bool:
        """Non-blocking acquire of a node-wide blob download concurrency slot."""
        return self._blob_download_semaphore.acquire(blocking=False)

    def release_blob_download_slot(self) -> None:
        """Release a previously acquired node-wide blob download concurrency slot."""
        self._blob_download_semaphore.release()

    def acquire_sse_slot(self, *, company_id: str, device_key: str) -> None:
        """Atomically admit an SSE stream within per-device, company, and node ceilings."""
        with self._sse_lock:
            cfg = self._config
            c_act = self._sse_by_company.get(company_id, 0)
            d_act = self._sse_by_device.get(device_key, 0)
            for active, limit, scope in (
                (self._sse_total, cfg.max_sse_streams_per_node, "node"),
                (c_act, cfg.max_sse_streams_per_company, "company"),
                (d_act, cfg.max_sse_streams_per_device, "device"),
            ):
                if active >= limit:
                    raise RateLimitError(
                        f"sse_{scope}_limit_exceeded",
                        f"Maximum concurrent SSE streams for this {scope} reached.",
                        remediation="Close existing SSE streams before opening new subscriptions.",
                    )
            self._sse_total += 1
            self._sse_by_company[company_id] = c_act + 1
            self._sse_by_device[device_key] = d_act + 1

    def release_sse_slot(self, *, company_id: str, device_key: str) -> None:
        """Release a previously admitted SSE stream slot."""
        with self._sse_lock:
            if self._sse_total > 0:
                self._sse_total -= 1
            c_left = self._sse_by_company.get(company_id, 0) - 1
            if c_left > 0:
                self._sse_by_company[company_id] = c_left
            else:
                self._sse_by_company.pop(company_id, None)
            d_left = self._sse_by_device.get(device_key, 0) - 1
            if d_left > 0:
                self._sse_by_device[device_key] = d_left
            else:
                self._sse_by_device.pop(device_key, None)

    def set_asgi_app(self, app: ASGIApp) -> None:
        """Bind ASGI app so Noise_NK E2EE relay tunnels dispatch directly into `/api/v1`."""
        self._asgi_app = app

    @property
    def config(self) -> RuntimeConfig:
        """Return immutable startup `RuntimeConfig`."""
        return self._config

    @property
    def clock(self) -> Clock:
        """Return authoritative UTC clock."""
        return self._clock

    @property
    def host_store(self) -> HostOperatorStore:
        """Return `<data_dir>/host.json` operator key & nonce store."""
        return self._host_store

    def list_mounted_companies(self) -> tuple[MountedCompany, ...]:
        """Return all currently mounted companies."""
        return tuple(self._mounted.values())

    def get_mounted_company(self, company_id: str) -> MountedCompany | None:
        """Return mounted company by ID if present."""
        return self._mounted.get(company_id)

    def all_active_device_pubkeys(self) -> tuple[str, ...]:
        """Collect all active unrevoked device Ed25519 public keys across mounted companies."""
        keys: list[str] = []
        for mounted in self._mounted.values():
            with mounted.db.read_conn() as ro:
                after_id = ""
                while True:
                    page = ro.fetch_bounded(
                        "SELECT d.device_id, d.public_key_ed25519 FROM member_devices d "
                        "JOIN members m ON m.member_id = d.member_id "
                        "WHERE d.revoked_at IS NULL AND m.status = 'active' AND d.device_id > ? "
                        "ORDER BY d.device_id ASC;",
                        (after_id,),
                        max_rows=500,
                    )
                    keys.extend(str(r["public_key_ed25519"]) for r in page.items)
                    if not page.has_more or not page.items:
                        break
                    after_id = str(page.items[-1]["device_id"])
        return tuple(dict.fromkeys(keys))

    def _check_company_readiness(
        self, cid: str, mounted: MountedCompany, checks: dict[str, str]
    ) -> bool:
        ok = True
        try:
            db_ok, schema_ver = mounted.db.check_readiness()
            if schema_ver != LATEST_SCHEMA_VERSION:
                checks["schema_version"] = f"mismatch:{cid}:{schema_ver}"
                ok = False
            if not db_ok:
                checks["sqlite_wal"] = f"unhealthy:{cid}"
                ok = False
            with mounted.db.read_conn() as ro:
                get_company(ro)
            if mounted.git.head_sha(cid, "main") is None:
                checks["git_provider"] = f"missing_main:{cid}"
                ok = False
        except SourdoughError, OSError:
            checks["sqlite_wal"] = f"error:{cid}"
            ok = False
        return ok

    def readiness_checks(self) -> tuple[bool, dict[str, str]]:
        """Execute fail-closed dependency & schema checks (`GET /readyz`)."""
        checks: dict[str, str] = {
            "sqlite_wal": "ok",
            "git_provider": "ok",
            "blob_store": "ok",
            "remote_transport": "ok",
            "schema_version": "ok",
            "sandbox_provider": "ok",
        }
        ready = True
        for cid, mounted in self._mounted.items():
            if not self._check_company_readiness(cid, mounted, checks):
                ready = False
        if isinstance(self._sandbox, LocalOciSandboxProvider):
            if self._config.sandbox_runtime_kind == "microvm":
                checks["sandbox_provider"] = "microvm_backend_mismatch"
                ready = False
            elif (
                self._config.sandbox_runtime_kind == "gvisor"
                and self._sandbox.isolation_mode != "gvisor"
            ):
                checks["sandbox_provider"] = "gvisor_isolation_mismatch"
                ready = False
            elif self._config.env == "production" or self._config.sandbox_runtime_kind == "gvisor":
                sbx_ok, sbx_detail = self._sandbox.verify_backend_ready()
                checks["sandbox_provider"] = sbx_detail
                if not sbx_ok:
                    ready = False
        return ready, checks

    def _resolve_default_llm_key(self, provider: str) -> str | None:
        env_var = _PROVIDER_API_KEY_ENV.get(provider)
        return os.environ.get(env_var) if env_var else None

    def _resolve_default_llm_base_url(self, provider: str) -> str | None:
        env_var = _PROVIDER_BASE_URL_ENV.get(provider)
        return os.environ.get(env_var) if env_var else None

    def _advance_due_cron_triggers(self, tx: SqlWriteHandle) -> None:
        now = self._clock.now_utc()
        now_iso = format_utc(now)
        after_tid = ""
        while True:
            due_page = tx.fetch_bounded(
                "SELECT trigger_id FROM triggers WHERE kind = 'cron' "
                "AND status = 'active' AND next_fire_at IS NOT NULL "
                "AND next_fire_at <= ? AND trigger_id > ? ORDER BY trigger_id ASC;",
                (now_iso, after_tid),
                max_rows=500,
            )
            for row in due_page.items:
                tr = get_trigger(tx, str(row["trigger_id"]))
                next_cron = compute_next_cron_fire_for_trigger(tr, now)
                tx.execute(
                    "UPDATE triggers SET next_fire_at = ?, updated_at = ? WHERE trigger_id = ?;",
                    (next_cron, now_iso, tr.trigger_id),
                )
            if not due_page.has_more or not due_page.items:
                break
            after_tid = str(due_page.items[-1]["trigger_id"])

    def _mount_existing_companies(self) -> None:
        companies_root = self._data_dir / "companies"
        if not companies_root.is_dir():
            return
        for entry in sorted(companies_root.iterdir()):
            if not entry.is_dir() or not (entry / "state.db").is_file():
                continue
            company_id = entry.name
            mounted = self._build_mounted_company(company_id, entry)
            with mounted.db.read_conn() as ro:
                status = get_company(ro).status
            if status == "deleted":
                mounted.db.close()
                continue
            if self._config.single_company and self._mounted:
                mounted.db.close()
                raise ConflictError(
                    "single_company_host",
                    "Host runs in --single-company mode but multiple active companies exist.",
                )
            if not self._config.execution_suspended:
                with mounted.db.write_tx() as tx:
                    comp = get_company(tx)
                    if not comp.paused:
                        self._advance_due_cron_triggers(tx)
            self._mounted[company_id] = mounted

    def _resolve_company_secret_key(
        self,
        db: CompanyDatabase,
        secret_service: SecretService,
        scrubber: SecretScrubber,
        adapter_kind: str,
    ) -> tuple[str | None, bool]:
        sec_name = _PROVIDER_API_KEY_ENV.get(adapter_kind)
        if sec_name is None:
            return None, False
        with db.read_conn() as ro:
            sec = get_active_secret_by_name(ro, sec_name)
            if sec is not None:
                val = secret_service.resolve_active_plaintext(sec.secret_id)
                scrubber.register(val)
                return val, False
            if has_inactive_secret_by_name(ro, sec_name):
                return None, True
        return None, False

    def _resolve_company_llm_target(
        self,
        db: CompanyDatabase,
        secret_service: SecretService,
        scrubber: SecretScrubber,
        model: str,
    ) -> ResolvedLlmTarget:
        native = infer_adapter_kind(model)
        active_key, has_inactive = self._resolve_company_secret_key(
            db, secret_service, scrubber, native
        )
        if active_key is not None or has_inactive:
            return ResolvedLlmTarget(native, active_key, self._resolve_default_llm_base_url(native))
        provider = provider_for_adapter_kind(native)
        binding = self._llm_bindings.get(provider) if provider is not None else None
        if binding is not None and binding.method == "cli" and provider is not None:
            if not self._config.allow_local_cli_llm:
                raise ValidationError(
                    "local_cli_llm_disabled",
                    f"Provider '{provider}' is bound to local CLI in llm.json; "
                    "start on loopback non-production with --allow-local-cli-llm.",
                )
            return ResolvedLlmTarget(
                cli_adapter_for_provider(provider), None, None, "cli_subscription", binding.binary
            )
        env_val = self._resolve_default_llm_key(native)
        if env_val:
            scrubber.register(env_val)
        return ResolvedLlmTarget(native, env_val, self._resolve_default_llm_base_url(native))

    def _resolve_company_http_key(
        self,
        db: CompanyDatabase,
        secret_service: SecretService,
        scrubber: SecretScrubber,
        adapter_kind: str,
    ) -> str | None:
        active_key, has_inactive = self._resolve_company_secret_key(
            db, secret_service, scrubber, adapter_kind
        )
        if active_key is not None or has_inactive:
            return active_key
        provider = provider_for_adapter_kind(adapter_kind)
        binding = self._llm_bindings.get(provider) if provider is not None else None
        if binding is not None and binding.method == "cli":
            return None
        env_val = self._resolve_default_llm_key(adapter_kind)
        if env_val:
            scrubber.register(env_val)
        return env_val

    def _build_company_llm_resolvers(
        self,
        *,
        db: CompanyDatabase,
        secret_service: SecretService,
        scrubber: SecretScrubber,
    ) -> tuple[Callable[[str], ResolvedLlmTarget], Callable[[str], str | None]]:
        return (
            lambda model: self._resolve_company_llm_target(db, secret_service, scrubber, model),
            lambda kind: self._resolve_company_http_key(db, secret_service, scrubber, kind),
        )

    def _build_mounted_company(
        self,
        company_id: str,
        company_dir: pathlib.Path,
    ) -> MountedCompany:
        db = CompanyDatabase(company_dir)
        node_priv, node_pub = _load_or_create_node_key(company_dir)
        scrubber = SecretScrubber()
        secret_service = SecretService(
            company_id=company_id,
            db=db,
            secret_store=self._secret_store,
            clock=self._clock,
        )
        merge_gate = MergeGateService(
            company_id=company_id,
            db=db,
            git=self._git,
            sandbox=self._sandbox,
            config=self._config,
            clock=self._clock,
            blob_store=self._blobs,
            scrubber=scrubber,
        )
        event_bus = CompanyEventBus(
            scrubber=scrubber,
            max_subscribers=self._config.max_sse_streams_per_company,
        )
        traffic_guard = OutboundTrafficGuard()
        _resolve_company_llm_target, _resolve_company_http_key = self._build_company_llm_resolvers(
            db=db, secret_service=secret_service, scrubber=scrubber
        )

        async def _external_exec(
            ctx: ToolContext, tool_name: str, conn_slug: str, arguments: JsonObject
        ) -> JsonObject:
            return await self._dispatch_hub.dispatch_external_driver(
                db=db,
                secret_service=secret_service,
                scrubber=scrubber,
                llm_key_resolver=_resolve_company_http_key,
                llm_target_resolver=_resolve_company_llm_target,
                ctx=ctx,
                tool_name=tool_name,
                conn_slug=conn_slug,
                arguments=arguments,
            )

        tool_deps = CompanyToolDependencies(
            company_id=company_id,
            db=db,
            git=self._git,
            blob_store=self._blobs,
            sandbox=self._sandbox,
            merge_gate=merge_gate,
            config=self._config,
            clock=self._clock,
            scrubber=scrubber,
            traffic_guard=traffic_guard,
            external_executor=_external_exec,
        )
        tools = build_company_tool_registry(tool_deps)

        async def _evict_sandbox_handle(sbx_id: str) -> None:
            cache = tool_deps.active_sandboxes
            if cache is None:
                return
            for sid in [k for k, st in cache.items() if st.handle.sandbox_id == sbx_id]:
                cache.pop(sid, None)

        runner = SessionRunner(
            company_id=company_id,
            db=db,
            git=self._git,
            blob_store=self._blobs,
            llm=self._llm,
            sandbox=self._sandbox,
            recover_task_completion=merge_gate.recover_task_completion,
            company_sink=SqlCompanyLifecycleSink(),
            tools=tools,
            config=self._config,
            clock=self._clock,
            scrubber=scrubber,
            llm_target_resolver=_resolve_company_llm_target,
            llm_key_resolver=_resolve_company_http_key,
            llm_base_url_resolver=self._resolve_default_llm_base_url,
            external_dispatcher=_external_exec,
            on_sandbox_teardown=_evict_sandbox_handle,
        )
        supervisor = CompanyNodeSupervisor(
            scrubber=scrubber,
            company_id=company_id,
            db=db,
            git=self._git,
            blob_store=self._blobs,
            sandbox=self._sandbox,
            secret_service=secret_service,
            merge_gate=merge_gate,
            runner=runner,
            event_bus=event_bus,
            is_serving=lambda: not self._stop_event.is_set() and company_id in self._mounted,
            config=self._config,
            clock=self._clock,
        )
        return MountedCompany(
            company_id=company_id,
            db=db,
            git=self._git,
            blob_store=self._blobs,
            sandbox=self._sandbox,
            secret_store=self._secret_store,
            secret_service=secret_service,
            merge_gate=merge_gate,
            event_bus=event_bus,
            supervisor=supervisor,
            scrubber=scrubber,
            node_private_key_ed25519=node_priv,
            node_public_key_ed25519=node_pub,
        )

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
        """Provision a physically isolated company directory, Git repo, SQLite DB, and node.key."""
        if self._config.single_company and self._mounted:
            raise ConflictError(
                "single_company_host",
                "This host runs in --single-company mode and already mounts one company.",
            )
        for existing in self._mounted.values():
            with existing.db.read_conn() as ro:
                if get_company(ro).slug == slug:
                    raise ConflictError(
                        "company_exists", f"Company slug '{slug}' already exists on this node."
                    )
        company_id = new_id("company")
        company_dir = self._data_dir / "companies" / company_id
        mounted: MountedCompany | None = None
        created_dir = False
        try:
            company_dir.mkdir(parents=False, exist_ok=False)
            created_dir = True
            self._git.init_company_repo(company_id)
            mounted = self._build_mounted_company(company_id, company_dir)
            rec_kp = generate_ed25519_keypair()
            with mounted.db.write_tx() as tx:
                comp, owner_member, owner_device = insert_company_bootstrap(
                    tx,
                    company_id=company_id,
                    slug=slug,
                    name=name,
                    policy=policy
                    or CompanyPolicy(default_sandbox_image=self._config.default_sandbox_image),
                    node_public_key_ed25519=mounted.node_public_key_ed25519,
                    owner_recovery_key_sha256=sha256_hex(rec_kp.public_key_b64u),
                    owner_display_name=owner_display_name,
                    owner_device_name=owner_device_name,
                    owner_device_kind=owner_device_kind,
                    owner_public_key_ed25519=owner_public_key_ed25519,
                    relay_url=self._config.default_relay_url,
                    clock=self._clock,
                    step_up_credential_kind=step_up_credential_kind,
                    step_up_credential_id=step_up_credential_id,
                    step_up_public_key_cose=step_up_public_key_cose,
                )
        except Exception:
            if mounted is not None:
                mounted.db.close()
            if created_dir:
                with contextlib.suppress(SourdoughError, OSError):
                    self._git.delete_company_repo(company_id)
                shutil.rmtree(company_dir, ignore_errors=True)
            raise
        self._mounted[company_id] = mounted
        _ = trace_id
        return (
            mounted,
            comp,
            owner_member.member_id,
            owner_device,
            rec_kp.private_key_b64u,
            rec_kp.public_key_b64u,
        )

    def import_company_bundle(
        self,
        *,
        bundle_bytes: bytes,
        caller_public_key_ed25519: str,
        trace_id: str,
    ) -> dict[str, object]:
        """Import a declarative or snapshot `.tar.gz` bundle in paused state with fresh node.key."""
        return import_company_bundle(
            bundle_bytes=bundle_bytes,
            caller_public_key_ed25519=caller_public_key_ed25519,
            trace_id=trace_id,
            data_dir=self._data_dir,
            config=self._config,
            clock=self._clock,
            git=self._git,
            blobs=self._blobs,
            mounted_map=self._mounted,
            build_mounted=self._build_mounted_company,
        )

    def _finish_company_purge_sync(self, company_id: str, mounted: MountedCompany | None) -> None:
        if mounted is not None:
            mounted.db.close()
        purge_deleted_company_storage(
            company_id=company_id,
            git=self._git,
            blob_store=self._blobs,
            secret_store=self._secret_store,
        )
        shutil.rmtree(self._data_dir / "companies" / company_id, ignore_errors=True)

    async def _drain_and_purge_company(self, company_id: str, mounted: MountedCompany) -> None:
        try:
            await mounted.supervisor.drain_active_sessions(timeout_seconds=0.0)
        finally:
            self._finish_company_purge_sync(company_id, mounted)

    def schedule_company_purge(self, company_id: str) -> None:
        """Unmount, cancel company workers, detach relay, and purge deleted company storage."""
        self._relays.detach_company_for_purge(company_id)
        mounted = self._mounted.pop(company_id, None)
        if mounted is not None:
            mounted.supervisor.set_transport(None)
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self._finish_company_purge_sync(company_id, mounted)
                return
            task = loop.create_task(self._drain_and_purge_company(company_id, mounted))
            self._purge_tasks.add(task)
            task.add_done_callback(self._purge_tasks.discard)
            return
        self._finish_company_purge_sync(company_id, None)

    async def destroy_sandboxes(self, company_id: str, sandbox_ids: tuple[str, ...]) -> None:
        """Best-effort immediate teardown of active sandboxes (e.g. 0ms Company Pause)."""
        _ = company_id
        for sid in sandbox_ids:
            with contextlib.suppress(SourdoughError, OSError, RuntimeError):
                await self._sandbox.destroy(sid)

    async def configure_company_relay(self, company_id: str, relay_url: str | None) -> None:
        """Serialize & generation-fence live outbound `E2eeRelayTransport` attach/detach."""
        await self._relays.configure_company_relay(company_id, relay_url)

    def start_background_loop(self) -> None:
        """Start deterministic supervisor tick loop across all mounted companies."""
        if self._bg_task is not None:
            return
        self._stop_event.clear()
        self._bg_task = asyncio.create_task(self._run_supervisor_loop())

    def request_shutdown(self) -> None:
        """Halt supervisor admission immediately when termination signal arrives."""
        self._stop_event.set()

    async def _release_remaining_sessions_on_shutdown(self, mounted: MountedCompany) -> None:
        now_iso = format_utc(self._clock.now_utc())
        sbx_ids: list[str] = []
        with mounted.db.write_tx() as tx:
            cursor_sid = ""
            while True:
                page = tx.fetch_bounded(
                    "SELECT session_id, sandbox_id FROM sessions "
                    "WHERE status = 'running' AND sandbox_id IS NOT NULL AND session_id > ? "
                    "ORDER BY session_id ASC;",
                    (cursor_sid,),
                    max_rows=500,
                )
                for row in page.items:
                    cursor_sid = str(row["session_id"])
                    if row["sandbox_id"]:
                        sbx_ids.append(str(row["sandbox_id"]))
                if not page.has_more or not page.items:
                    break
            tx.execute(
                "UPDATE sessions SET status = 'queued', lease_holder = NULL, "
                "lease_expires_at = NULL, sandbox_id = NULL, sandbox_created_at = NULL, "
                "lease_epoch = lease_epoch + 1, updated_at = ? WHERE status = 'running';",
                (now_iso,),
            )
            tx.execute(
                "UPDATE proposals SET fulfillment_lease_holder = NULL, "
                "fulfillment_lease_expires_at = NULL, "
                "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
                "WHERE fulfillment_status = 'pending' AND fulfillment_lease_holder IS NOT NULL;",
            )
        if sbx_ids:
            await self.destroy_sandboxes(mounted.company_id, tuple(dict.fromkeys(sbx_ids)))

    async def _run_supervisor_loop(self) -> None:
        while not self._stop_event.is_set():
            self._relays.reconcile()
            if not self._config.execution_suspended:
                for cid, mounted in list(self._mounted.items()):
                    try:
                        await mounted.supervisor.tick(
                            worker_id="node-worker",
                            run_claimed=True,
                            wait_for_sessions=False,
                        )
                    except (SourdoughError, httpx.HTTPError, OSError, RuntimeError) as exc:
                        _LOGGER.warning("Supervisor tick failed for company %s: %s", cid, exc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=2.0)

    async def graceful_shutdown(self) -> None:
        """Stop claiming new work, drain gracefully, and close all isolated company databases."""
        self._stop_event.set()
        deadline = time.monotonic() + float(self._config.graceful_drain_seconds)
        if self._bg_task is not None:
            remaining_bg = max(0.0, deadline - time.monotonic())
            try:
                await asyncio.wait_for(self._bg_task, timeout=remaining_bg)
            except TimeoutError, asyncio.CancelledError:
                if not self._bg_task.done():
                    self._bg_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._bg_task
            self._bg_task = None
        mounted_list = list(self._mounted.values())
        if mounted_list:
            remaining_drain = max(0.0, deadline - time.monotonic())
            await asyncio.gather(
                *(
                    mounted.supervisor.drain_active_sessions(timeout_seconds=remaining_drain)
                    for mounted in mounted_list
                ),
                return_exceptions=True,
            )
            if not self._config.execution_suspended:
                for mounted in mounted_list:
                    await self._release_remaining_sessions_on_shutdown(mounted)
        if self._purge_tasks:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(
                    asyncio.gather(*list(self._purge_tasks), return_exceptions=True),
                    timeout=max(1.0, deadline - time.monotonic()),
                )
        await self._relays.shutdown(drain_seconds=float(self._config.graceful_drain_seconds))
        for mounted in list(self._mounted.values()):
            mounted.db.close()
        self._mounted.clear()

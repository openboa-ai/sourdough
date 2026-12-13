"""Six Swappable Infrastructure Port Protocols and canonical Tool contracts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from decimal import Decimal

    from sourdough.foundation.types import (
        ActionRisk,
        BlobTier,
        CancellationToken,
        CursorPage,
        IsolationScope,
        JsonObject,
        LlmAdapterKind,
        LlmCostBasis,
        Provenance,
        SearchMode,
    )

# ---------------------------------------------------------------------------
# Port 1: GitProvider (platform/workspace.md §4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SurgicalEdit:
    """Exact-match surgical patch replacing `old_text` with `new_text`."""

    old_text: str
    new_text: str


@dataclass(frozen=True, slots=True)
class FileChange:
    """Single atomic file mutation for `GitProvider.commit_tree`."""

    path: str
    content: bytes | None = None
    edits: tuple[SurgicalEdit, ...] = ()
    delete: bool = False
    executable: bool | None = None


@dataclass(frozen=True, slots=True)
class TreeEntry:
    """Single file entry in a Git tree manifest."""

    path: str
    mode: int
    blob_sha: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class DiffEntry:
    """Normalized three-dot diff entry for one path."""

    path: str
    mode: int
    base_blob_sha: str | None
    head_blob_sha: str | None
    status: str  # added | modified | deleted


@dataclass(frozen=True, slots=True)
class GitDiffResult:
    """Three-dot merge-base diff (`merge_base(base, head)..head`) and canonical digest."""

    base_ref: str
    head_ref: str
    merge_base_sha: str | None
    entries: tuple[DiffEntry, ...]
    diff_digest_sha256: str
    unified_diff: str

    @property
    def changed_paths(self) -> tuple[str, ...]:
        """Return sorted normalized changed file paths."""
        return tuple(entry.path for entry in self.entries)


@dataclass(frozen=True, slots=True)
class GitSearchHit:
    """One ranked or exact match from live Git search."""

    path: str
    line_number: int
    snippet: str
    score: float
    updated_at: str | None = None
    expires_at: str | None = None
    expired: bool = False


@dataclass(frozen=True, slots=True)
class GitSearchResult:
    """Bounded live Git search result carrying honest `coverage_complete`."""

    results: tuple[GitSearchHit, ...]
    ref: str
    head_commit_sha: str | None
    has_more: bool
    coverage_complete: bool


@dataclass(frozen=True, slots=True)
class GitTreeFileSummary:
    """Bounded file excerpt and optional Git last-commit UTC timestamp under a prefix."""

    path: str
    content_excerpt: bytes
    last_commit_at: str | None = None
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class GitPrefixReadResult:
    """Bounded bulk prefix read carrying pinned `commit_sha` and honest `coverage_complete`."""

    commit_sha: str
    items: tuple[GitTreeFileSummary, ...]
    coverage_complete: bool


@dataclass(frozen=True, slots=True)
class MergeCommitScan:
    """Paginated result from `GitProvider.find_merge_commit`."""

    commit_sha: str | None
    scan_complete: bool
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class MergeIntoBranchResult:
    """Outcome of non-force 3-way merge into a candidate branch."""

    merged_commit_sha: str | None
    conflicting_paths: tuple[str, ...] = ()

    @property
    def has_conflicts(self) -> bool:
        """Return whether textual merge conflicts occurred."""
        return bool(self.conflicting_paths)


class GitProvider(Protocol):
    """Port 1: Standard Git Workspace custody (`workspace.git/` or encrypted mirror)."""

    def init_company_repo(self, company_id: str, *, empty: bool = False) -> str | None:
        """Idempotently initialize starter repo (or empty repo) and return main HEAD SHA."""

    def head_sha(self, company_id: str, ref: str = "main") -> str | None:
        """Resolve authoritative commit SHA for `ref` (`None` if ref does not exist)."""

    def tree_manifest(self, company_id: str, ref: str = "main") -> tuple[TreeEntry, ...]:
        """Return sorted file manifest directly from Git `ref`."""

    def read_file(
        self,
        company_id: str,
        ref: str,
        path: str,
        *,
        now_utc_iso: str | None = None,
    ) -> bytes:
        """Read normalized file bytes from `ref` (stamping `[EXPIRED]` on expired memory)."""

    def list_tree(self, company_id: str, ref: str, path: str = "") -> tuple[TreeEntry, ...]:
        """List tree entries under `path` prefix at `ref`."""

    def read_prefix_summaries(
        self,
        company_id: str,
        ref: str,
        path_prefix: str,
        *,
        suffix: str = ".md",
        max_files: int = 200,
        max_bytes_per_file: int = 4096,
        include_last_commit_at: bool = False,
        max_commit_scan: int = 200,
    ) -> GitPrefixReadResult:
        """Read bounded file excerpts (and optional last-commit UTC timestamps) under a prefix."""

    def search(
        self,
        company_id: str,
        ref: str,
        query: str,
        *,
        path_prefix: str = "",
        mode: SearchMode = "ranked",
        limit: int = 20,
        max_files: int = 1000,
        max_bytes: int = 16 * 1024 * 1024,
        timeout_ms: int = 5000,
        now_utc_iso: str | None = None,
    ) -> GitSearchResult:
        """Execute bounded live ranked or exact search directly over Git ODB."""

    def create_branch(self, company_id: str, branch: str, base_ref: str = "main") -> str:
        """Create branch at `base_ref` and return its commit SHA."""

    def delete_branch(self, company_id: str, branch: str) -> bool:
        """Delete an ephemeral task branch idempotently."""

    def changed_paths(
        self, company_id: str, before: str, after: str, *, limit: int
    ) -> tuple[str, ...]:
        """List up to limit paths changed between snapshots, without rendering file bodies."""

    def diff(self, company_id: str, base_ref: str, head_ref: str) -> GitDiffResult:
        """Compute canonical three-dot merge-base diff and `diff_digest_sha256`."""

    def commit_tree(
        self,
        company_id: str,
        branch: str,
        expected_head_sha: str | None,
        changes: Sequence[FileChange],
        *,
        author_name: str,
        author_email: str,
        message: str,
        max_file_bytes: int = 16 * 1024 * 1024,
        max_commit_diff_bytes: int = 32 * 1024 * 1024,
    ) -> str:
        """Atomically commit surgical/upsert/delete changes with CAS on `expected_head_sha`."""

    def merge_into_branch(
        self,
        company_id: str,
        source_branch: str,
        target_branch: str,
        expected_target_sha: str,
        *,
        author_name: str,
        author_email: str,
    ) -> MergeIntoBranchResult:
        """Run non-force 3-way merge of `source_branch` into `target_branch`."""

    def merge_branch(
        self,
        company_id: str,
        branch: str,
        expected_main_sha: str,
        merge_id: str,
        *,
        author_name: str,
        author_email: str,
        message: str,
    ) -> str:
        """Atomically squash-merge `branch` onto `main` carrying `Sourdough-Merge-Id` trailer."""

    def find_merge_commit(
        self,
        company_id: str,
        merge_id: str,
        since_commit_sha: str | None,
        *,
        page_limit: int = 200,
        cursor: str | None = None,
    ) -> MergeCommitScan:
        """Paginate `main` first-parent history locating trailer `Sourdough-Merge-Id`."""

    def revert_commit(
        self,
        company_id: str,
        commit_sha: str,
        expected_main_sha: str,
        *,
        author_name: str,
        author_email: str,
        message: str,
        parent_number: int = 1,
        merge_id: str | None = None,
    ) -> str:
        """Non-destructively CAS-revert `commit_sha` on `main` (raising 409 on conflict)."""

    def restore_tree(
        self,
        company_id: str,
        target_commit_sha: str,
        expected_main_sha: str,
        *,
        author_name: str,
        author_email: str,
        message: str,
        merge_id: str | None = None,
    ) -> str:
        """Create non-force atomic CAS commit on `main` restoring `target_commit_sha`'s tree."""

    def export_archive(self, company_id: str, *, ref: str = "main") -> bytes:
        """Export portable tar/bundle archive of the Git repository."""

    def import_archive(self, company_id: str, archive_bytes: bytes) -> str | None:
        """Import portable Git archive into an empty company repository."""

    def delete_company_repo(self, company_id: str) -> None:
        """Irreversibly delete the company's Git repository."""


# ---------------------------------------------------------------------------
# Port 2: BlobStore (platform/storage.md)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BlobMetadata:
    """Metadata describing one stored company-scoped blob."""

    blob_id: str
    tier: BlobTier
    size_bytes: int
    sha256: str
    content_type: str
    provenance: Provenance
    created_at: str


class BlobStore(Protocol):
    """Port 2: Content-addressed company-scoped large artifact and ephemeral blob store."""

    def put(
        self,
        company_id: str,
        data: bytes,
        *,
        tier: BlobTier,
        content_type: str,
        provenance: Provenance,
        blob_id: str | None = None,
        created_at: str,
        max_blob_bytes: int,
        max_company_blob_bytes: int,
    ) -> BlobMetadata:
        """Store a bounded company-scoped blob and return its content metadata."""

    def get(self, company_id: str, blob_id: str) -> tuple[bytes, BlobMetadata]:
        """Retrieve exact bytes and metadata for a company-scoped blob."""

    def open_verified_stream(
        self,
        company_id: str,
        blob_id: str,
        *,
        chunk_size: int = 65_536,
    ) -> tuple[Iterator[bytes], BlobMetadata]:
        """Verify checksum in bounded chunks and return a streaming chunk iterator + metadata."""

    def delete(self, company_id: str, blob_id: str) -> bool:
        """Delete a blob idempotently."""

    def list_blobs(
        self,
        company_id: str,
        *,
        tier: BlobTier | None = None,
        limit: int = 200,
        cursor: str | None = None,
    ) -> CursorPage[BlobMetadata]:
        """List stored blobs for a company within `limit` with honest cursor pagination."""

    def reap_ephemeral(self, company_id: str, *, cutoff_utc_iso: str) -> int:
        """Delete ephemeral blobs older than `cutoff_utc_iso` and return count deleted."""

    def delete_company_blobs(self, company_id: str) -> None:
        """Irreversibly purge all blobs belonging to `company_id`."""


# ---------------------------------------------------------------------------
# Port 3: RemoteTransport (security/identity-and-secrets.md §2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PushWakeSignal:
    """Content-free / optional E2EE wake signal emitted on `Waiting on you`."""

    node_id: str
    urgency: str
    event_id: str
    encrypted_preview_b64: str | None = None


@dataclass(frozen=True, slots=True)
class WebhookIngressFrame:
    """Reassembled chunked `POST` webhook frame forwarded from a blind relay."""

    request_id: str
    webhook_route_id: str
    headers: Mapping[str, str]
    body: bytes


@dataclass(frozen=True, slots=True)
class WebhookResponseFrame:
    """Bounded `<= 64 KiB` response returned by the Sovereign Node for a webhook."""

    request_id: str
    status_code: int
    headers: Mapping[str, str]
    body: bytes


type UpgradeAuthHeaderProvider = Callable[[str], Awaitable[str | None]]
type WebhookIngressHandler = Callable[[WebhookIngressFrame], Awaitable[WebhookResponseFrame]]


class RemoteTransport(Protocol):
    """Port 3: Direct HTTPS or outbound-only E2EE Blind Relay connectivity."""

    async def start(self) -> None:
        """Start transport listener or outbound relay connection."""

    async def stop(self, *, drain_seconds: float = 30.0) -> None:
        """Gracefully drain and close transport connections."""

    async def emit_push_wake(self, signal: PushWakeSignal) -> bool:
        """Emit a content-free `Waiting on you` wake signal if connected."""

    @property
    def is_connected(self) -> bool:
        """Return live transport readiness."""


# ---------------------------------------------------------------------------
# Port 4: SandboxProvider (agent-runtime/sandbox.md §4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SandboxSpec:
    """Resource and OCI image specification for a lazy air-gapped Sandbox."""

    image: str
    max_vcpu: int = 2
    max_memory_bytes: int = 2 * 1024 * 1024 * 1024
    max_disk_bytes: int = 4 * 1024 * 1024 * 1024
    max_pids: int = 256


@dataclass(frozen=True, slots=True)
class SandboxHandle:
    """Handle to a provisioned air-gapped Sandbox."""

    sandbox_id: str
    company_id: str
    session_id: str
    spec: SandboxSpec


@dataclass(frozen=True, slots=True)
class BlobMount:
    """Read-only blob stream mounted under `/blobs/<blob_id>` inside a Sandbox."""

    blob_id: str
    data: bytes


@dataclass(frozen=True, slots=True)
class ExecResult:
    """Result of one `execve`-style command inside a Sandbox."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    cancelled: bool
    billed_compute_seconds: Decimal


@dataclass(frozen=True, slots=True)
class WorkspaceDiff:
    """CBSE-hardened regular-file diff captured after completed `sandbox_exec`."""

    changes: tuple[FileChange, ...]
    rejected_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ExportedFile:
    """Regular-file output exported from `/tmp` or `/workspace` into `BlobStore`."""

    path: str
    data: bytes
    size_bytes: int
    sha256: str


class SandboxProvider(Protocol):
    """Port 4: Lazy, air-gapped (`network = off`), zero-secret compute runtime."""

    def profile_billing_factor(self, spec: SandboxSpec) -> Decimal:
        """Return deterministic `>= 1` billing multiplier for `spec`."""

    async def create(
        self,
        sandbox_id: str,
        company_id: str,
        session_id: str,
        spec: SandboxSpec,
    ) -> SandboxHandle:
        """Provision a fresh air-gapped zero-secret sandbox."""

    async def sync_in(
        self,
        handle: SandboxHandle,
        files: Mapping[str, bytes],
        deleted_paths: Sequence[str],
        *,
        target_head_sha: str,
        readonly_blobs: Sequence[BlobMount] = (),
        file_modes: Mapping[str, int] | None = None,
    ) -> None:
        """Apply `.git`-free snapshot/delta preserving executable modes and `/blobs/<id>` mounts."""

    async def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        cwd: str = "/workspace",
        env_non_secret: Mapping[str, str] = ...,
        timeout_seconds: int = 120,
        max_output_bytes: int = 1024 * 1024,
        cancel_token: CancellationToken | None = None,
    ) -> ExecResult:
        """Run `argv` directly with mandatory post-exit process-group reaping."""

    async def capture_diff(
        self,
        handle: SandboxHandle,
        baseline_files: Mapping[str, str],
        *,
        baseline_modes: Mapping[str, int] | None = None,
        ignore_patterns: Sequence[str] = (),
        max_file_bytes: int = 16 * 1024 * 1024,
        max_commit_diff_bytes: int = 32 * 1024 * 1024,
        max_diff_entries: int = 2048,
        max_scan_entries: int = 10_000,
    ) -> WorkspaceDiff:
        """Capture regular-file diff inside `/workspace`, enforcing CBSE/symlink guards."""

    async def export_blobs(
        self,
        handle: SandboxHandle,
        paths: Sequence[str],
        *,
        max_blob_bytes: int = 128 * 1024 * 1024,
    ) -> tuple[ExportedFile, ...]:
        """Stream regular-file outputs from `/tmp` or `/workspace` for `BlobStore`."""

    async def destroy(self, sandbox_id: str) -> None:
        """Idempotently destroy sandbox container/MicroVM."""

    async def reap_orphans(
        self,
        *,
        batch_limit: int = 100,
        min_age_seconds: int = 60,
        is_active_fn: Callable[[str], bool],
        company_id: str | None = None,
    ) -> int:
        """Reap orphaned sandboxes older than `min_age_seconds` (scoped to `company_id` if set)."""


# ---------------------------------------------------------------------------
# Port 5: SecretStore (security/identity-and-secrets.md §4)
# ---------------------------------------------------------------------------


class SecretStore(Protocol):
    """Port 5: Server-only encrypted custody for company Secrets (never in SQL/Sandbox)."""

    def put(self, company_id: str, store_ref: str, plaintext: str) -> None:
        """Encrypt and persist `plaintext` under immutable versioned `store_ref`."""

    def get(self, company_id: str, store_ref: str) -> str:
        """Decrypt and return plaintext in memory strictly for Gateway/LlmGateway dispatch."""

    def delete(self, company_id: str, store_ref: str) -> bool:
        """Idempotently delete ciphertext at `store_ref`."""

    def delete_company_secrets(self, company_id: str) -> None:
        """Irreversibly purge all stored secrets for `company_id`."""


# ---------------------------------------------------------------------------
# Port 6: LlmGateway (agent-runtime/harness.md §4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LlmToolSchema:
    """JSON Schema tool declaration sent to an LLM provider."""

    name: str
    description: str
    input_schema: JsonObject


@dataclass(frozen=True, slots=True)
class LlmMessage:
    """Portable conversation message passed to `LlmGateway`."""

    role: str  # system | user | assistant | tool
    content: str
    tool_call_id: str | None = None
    tool_calls: tuple[LlmToolCall, ...] = ()
    provider_opaque_json: str | None = None


@dataclass(frozen=True, slots=True)
class LlmToolCall:
    """Structured tool invocation emitted by an LLM response."""

    tool_call_id: str
    name: str
    arguments: JsonObject


@dataclass(frozen=True, slots=True)
class ResolvedLlmTarget:
    """Resolved L6 inference transport for one turn (chosen before context assembly & metering)."""

    adapter_kind: LlmAdapterKind
    api_key: str | None = None
    base_url: str | None = None
    cost_basis: LlmCostBasis = "api_rate_card"
    cli_binary: str | None = None


type LlmTargetResolver = Callable[[str], ResolvedLlmTarget]


@dataclass(frozen=True, slots=True)
class LlmRequest:
    """Bounded, provider-native or tool-less local CLI LLM invocation request."""

    model: str
    messages: tuple[LlmMessage, ...]
    tools: tuple[LlmToolSchema, ...] = ()
    max_output_tokens: int = 4096
    adapter_kind: LlmAdapterKind = "openai-native"
    reasoning_effort: str | None = None
    enable_native_web_search: bool = False
    max_native_search_calls: int = 0
    api_key: str | None = None
    base_url: str | None = None
    cli_binary: str | None = None


@dataclass(frozen=True, slots=True)
class LlmResponse:
    """Authoritative LLM call outcome carrying exact integer `cost_micros`."""

    text: str
    tool_calls: tuple[LlmToolCall, ...]
    input_tokens: int
    output_tokens: int
    cost_micros: int
    aborted: bool = False
    provider_opaque_json: str | None = None
    native_search_calls: int = 0
    cost_basis: LlmCostBasis = "api_rate_card"


type StreamDeltaCallback = Callable[[str], Awaitable[None]]


class LlmGateway(Protocol):
    """Port 6: Provider-native async LLM invocation, streaming, and exact costing."""

    def estimate_max_cost_micros(self, request: LlmRequest) -> int:
        """Compute deterministic worst-case `call_max_micros` for pre-dispatch reservation."""

    async def complete(
        self,
        request: LlmRequest,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        """Execute LLM request outside DB transactions and settle exact tokens/micros."""


# ---------------------------------------------------------------------------
# Canonical Agent Tool Contract (L0 -> implemented by L3/L4, wired in L6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Authoritative server-side execution context injected into every `Tool` call."""

    company_id: str
    task_id: str
    session_id: str
    agent_id: str
    agent_slug: str
    isolation_scope: IsolationScope
    priority_lane: int
    lease_epoch: int
    llm_output_event_seq: int
    tool_call_id: str
    trace_id: str
    cancel_token: CancellationToken
    # A wait closes this tool batch in its parking transaction, before cleanup.
    trailing_tool_call_ids: tuple[str, ...] = ()
    trailing_has_sandbox_export: bool = False
    tool_batch_started_at: float | None = None


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    """Structured result returned by executing one `Tool` call."""

    payload: JsonObject
    provenance: Provenance
    status: str = "ok"
    blob_ref: str | None = None
    yield_kind: str | None = None  # None | input | proposal | async_wait | completed | failed
    yield_proposal_id: str | None = None


class Tool(Protocol):
    """Typed built-in or connector Tool contract registered at Composition Root."""

    @property
    def name(self) -> str:
        """Unique canonical tool name."""

    @property
    def description(self) -> str:
        """Concise tool description."""

    @property
    def input_schema(self) -> JsonObject:
        """JSON Schema describing valid tool arguments."""

    @property
    def action_risk(self) -> ActionRisk:
        """Base risk class (`read | internal_write | external_write | financial`)."""

    @property
    def provenance_output(self) -> Provenance:
        """Default provenance tag attached to outputs."""

    @property
    def allowed_isolation_scopes(self) -> frozenset[IsolationScope]:
        """Exact isolation scopes permitted to invoke this tool."""

    @property
    def is_stateful_or_yielding(self) -> bool:
        """True if tool must run sequentially (sandbox_exec, browser, session_wait, mutations)."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Execute tool call under server-enforced context and return structured outcome."""


@dataclass(frozen=True, slots=True)
class ToolRegistry:
    """Immutable registry of built-in and deferred tools wired at Composition Root."""

    tools: Mapping[str, Tool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tools", MappingProxyType(dict(self.tools)))

    def get(self, name: str) -> Tool | None:
        """Look up a registered tool by canonical name."""
        return self.tools.get(name)

    def for_scope(self, scope: IsolationScope) -> tuple[Tool, ...]:
        """Return deterministically sorted tools permitted in `scope`."""
        return tuple(
            self.tools[name]
            for name in sorted(self.tools)
            if scope in self.tools[name].allowed_isolation_scopes
        )

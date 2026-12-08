"""Port 2: Single-repo RepoStore contract (LocalGit default | GitHub swappable)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol


@dataclass(frozen=True, slots=True)
class UpstreamAuth:
    """Plane 1-only upstream Git credential payload (MUST NEVER cross into Plane 2)."""

    remote_url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    expires_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class RepoFileEntry:
    """Metadata for a single path inside the company repository."""

    path: str
    kind: Literal["file", "dir"]
    size_bytes: int = 0


@dataclass(frozen=True, slots=True)
class RepoCommit:
    """Immutable Git commit summary returned by RepoStore.log()."""

    sha: str
    author_name: str
    author_email: str
    timestamp_ns: int
    subject: str


@dataclass(frozen=True, slots=True)
class RepoBranch:
    """Pending or auxiliary Git branch returned by RepoStore.list_branches()."""

    name: str
    sha: str
    timestamp_ns: int
    subject: str
    kind: Literal["work", "consolidation", "conflict", "other"] = "other"
    merged: bool = False


@dataclass(frozen=True, slots=True)
class PublishRequest:
    """Request to propose or merge a shared company feature branch (`work/<id>/<slug>`)."""

    mode: Literal["propose", "merge"]
    branch: str
    actor_id: str
    title: str = ""
    body: str = ""
    work_id: str | None = None
    dry_run: bool = False
    complete_work: bool = False
    expected_work_version: int | None = None
    is_board_actor: bool = False
    expected_head_sha: str | None = None


@dataclass(frozen=True, slots=True)
class PublishResult:
    """Outcome of a RepoStore.publish_change() invocation."""

    status: Literal["proposed", "merged", "dry_run"]
    branch: str
    base_branch: str = "main"
    commit_sha: str | None = None
    pr_url: str | None = None
    changed_files: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RepoWriteRequest:
    """Request to atomically write a file in RepoStore with optional blob-SHA optimistic CAS."""

    path: str
    content: bytes
    expected_blob_sha: str | None = None
    message: str = ""
    author_name: str = "board:owner"
    author_email: str = "board@sourdough.local"
    branch: str | None = None


@dataclass(frozen=True, slots=True)
class RepoWriteResult:
    """Authoritative commit & blob SHA receipt returned by RepoStore.write_file()."""

    path: str
    branch: str
    commit_sha: str
    blob_sha: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class PreReceiveDecision:
    """Pure policy decision for Plane 1 native Git pre-receive validation."""

    allowed: bool
    reason: str = ""
    hint: str = ""
    divert_branch: str | None = None


@dataclass(frozen=True, slots=True)
class BranchCheckOutcome:
    """Result of one Plane 1 isolated verification check executed against a candidate branch."""

    name: str
    passed: bool
    exit_code: int
    timed_out: bool = False
    duration_ms: int = 0
    output_tail: str = ""


@dataclass(frozen=True, slots=True)
class BranchVerificationReport:
    """Authoritative Plane 1 verification report for a specific branch head commit SHA."""

    branch: str
    commit_sha: str
    passed: bool
    checks: tuple[BranchCheckOutcome, ...] = ()
    summary: str = ""


class BranchVerifier(Protocol):
    """DIP Port verifying a candidate branch commit inside an isolated ro sandbox (REQ-CW3-02)."""

    def verify_branch(
        self,
        *,
        branch: str,
        commit_sha: str,
        checks_manifest_raw: bytes,
        changed_files: Sequence[str],
    ) -> BranchVerificationReport: ...


class RepoStore(Protocol):
    """Port 2: Single company Git repository contract (9 methods; zero host mounts in Plane 2)."""

    backend_name: str

    def is_available(self) -> tuple[bool, str | None]: ...

    def ensure_repo(
        self,
        *,
        initial_files: Mapping[str, bytes] | None = None,
        author_name: str = "Sourdough Control Plane",
        author_email: str = "system@sourdough.local",
    ) -> str: ...

    def resolve_upstream_auth(self) -> UpstreamAuth | None: ...

    def list_files(
        self,
        *,
        ref: str = "main",
        prefix: str = "",
    ) -> Sequence[RepoFileEntry]: ...

    def read_file(self, path: str, *, ref: str = "main") -> bytes: ...

    def get_blob_sha(self, path: str, *, ref: str = "main") -> str | None: ...

    def write_file(self, request: RepoWriteRequest) -> RepoWriteResult: ...

    def log(
        self,
        *,
        ref: str = "main",
        path: str = "",
        limit: int = 20,
    ) -> Sequence[RepoCommit]: ...

    def diff(self, base_ref: str, head_ref: str, *, path: str = "") -> str: ...

    def rollback(
        self,
        *,
        path_prefix: str,
        target_sha: str,
        actor_name: str,
        actor_email: str,
        reason: str = "",
    ) -> str: ...

    def publish_change(self, request: PublishRequest) -> PublishResult: ...

    def list_branches(self, *, prefix: str = "") -> Sequence[RepoBranch]: ...

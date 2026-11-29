"""Pure L0 structural protocol contracts shared across layers without upward imports."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class WriterLeaseProtocol(Protocol):
    """Structural contract for single-writer company store leases."""

    @property
    def store(self) -> Path: ...

    @property
    def company_id(self) -> str: ...

    @property
    def store_key(self) -> tuple[int, int]: ...

    def verify(self) -> None: ...

    def verify_for(self, store: Path, company_id: str) -> None: ...


@runtime_checkable
class FlowGuardProtocol(Protocol):
    """Structural contract for per-shift private-to-public taint tracking."""

    read_private_desk: bool
    read_peer_input: bool


@dataclass(frozen=True)
class RestrictionClearContext:
    """Context passed to domain hooks when a restriction_cause is cleared."""

    connection: sqlite3.Connection
    company_id: str
    restriction_id: str
    cause_category: str
    scope_ref: str
    engine_directory: Path | None = None
    now_ns: int = 0


RestrictionClearHook = Callable[[RestrictionClearContext], None]


@runtime_checkable
class RestrictionGuard(Protocol):
    """Domain-provided precondition guard for applying or clearing restrictions."""

    def handles_scope(self, scope_ref: str) -> bool: ...

    def validate_apply(
        self,
        db: sqlite3.Connection,
        *,
        company_id: str,
        scope_ref: str,
        cause_category: str,
    ) -> None: ...

    def validate_clear(
        self,
        db: sqlite3.Connection,
        *,
        company_id: str,
        scope_ref: str,
        cause_category: str,
        now_ns: int,
        engine_directory: Path | None = None,
    ) -> None: ...


@runtime_checkable
class RestoreDomainGuard(Protocol):
    """Domain-provided pre-restore validation hook."""

    @property
    def domain_name(self) -> str: ...

    def check_original(self, connection: sqlite3.Connection) -> None: ...

    def reconcile(self, shadow_store: Path) -> None: ...

    def external_scope(self) -> tuple[object, ...] | None: ...


@dataclass(frozen=True)
class SchemaPackDescriptor:
    """Metadata descriptor returned by a 'sourdough.schema_packs' entry point."""

    domain: str
    schema_dir: Path
    aliases: tuple[str, ...] = ()


@runtime_checkable
class OfflineEvaluatorReader(Protocol):
    """Read-only projection hook for optional offline trial evaluator databases."""

    def read_sealed_suite_meta(self, evaluator_store: Path) -> dict[str, Any]: ...

    def summarize_rsi_transfer(
        self,
        evaluator_store: Path,
        *,
        revision: str,
        analysis_plan: Mapping[str, Any],
    ) -> dict[str, Any]: ...


__all__ = [
    "FlowGuardProtocol",
    "OfflineEvaluatorReader",
    "RestoreDomainGuard",
    "RestrictionClearContext",
    "RestrictionClearHook",
    "RestrictionGuard",
    "SchemaPackDescriptor",
    "WriterLeaseProtocol",
]

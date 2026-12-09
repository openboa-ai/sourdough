"""Export deterministic OpenAPI 3.1 schema for the :8080 Sourdough Admin Ingress API."""

from __future__ import annotations

import argparse
import difflib
import json
import pathlib
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from sourdough.foundation.contracts.admin import (
    ConfigPatchResponseDto,
    ConfigResponseDto,
    HealthStatusDto,
    SystemStatusDto,
)
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionCallResult,
    ActionDescriptor,
    AdminSseEvent,
)
from sourdough.runtime.proxy import AdminIngressDeps, create_admin_ingress_app

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_PATH = REPO_ROOT / "apps" / "client" / "src" / "api" / "openapi.json"


class _SchemaOnlyAdminHandler:
    """Stub AdminHandler used strictly to instantiate the FastAPI app for OpenAPI export."""

    async def health(self) -> HealthStatusDto:
        raise NotImplementedError

    async def status(self) -> SystemStatusDto:
        raise NotImplementedError

    async def get_config(self) -> ConfigResponseDto:
        raise NotImplementedError

    async def patch_config(
        self,
        patch: Mapping[str, Any],
        *,
        base_hash: str,
        replace_paths: Sequence[str] = (),
        actor_id: str = "board:owner",
        override_readiness_gate: bool = False,
        override_reason: str | None = None,
    ) -> ConfigPatchResponseDto:
        del patch, base_hash, replace_paths, actor_id, override_readiness_gate, override_reason
        raise NotImplementedError

    async def fetch_connector_view(
        self,
        connector_name: str,
        view_id: str,
        *,
        params: Mapping[str, Any],
        refresh: bool = False,
    ) -> Mapping[str, Any]:
        del connector_name, view_id, params, refresh
        raise NotImplementedError

    def stream_events(self, *, last_event_id: str | None = None) -> AsyncIterator[AdminSseEvent]:
        del last_event_id
        raise NotImplementedError


class _SchemaOnlyDispatcher:
    """Stub ActionDispatcher used strictly to instantiate the FastAPI app for OpenAPI export."""

    async def list_actions(
        self,
        actor_id: str,
        *,
        query: str | None = None,
        namespace: str | None = None,
    ) -> Sequence[ActionDescriptor]:
        del actor_id, query, namespace
        raise NotImplementedError

    async def describe_action(self, actor_id: str, action: str) -> ActionDescriptor:
        del actor_id, action
        raise NotImplementedError

    async def call_action(self, request: ActionCallRequest) -> ActionCallResult:
        del request
        raise NotImplementedError


def build_openapi_schema() -> dict[str, Any]:
    """Build the canonical :8080 FastAPI OpenAPI document with zero DB or server startup."""
    app = create_admin_ingress_app(
        AdminIngressDeps(
            admin=_SchemaOnlyAdminHandler(),
            dispatcher=_SchemaOnlyDispatcher(),
        )
    )
    return app.openapi()


def render_openapi_json() -> str:
    """Serialize the :8080 OpenAPI schema deterministically with sorted keys and trailing LF."""
    return json.dumps(build_openapi_schema(), indent=2, sort_keys=True) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export or verify the committed :8080 Admin API OpenAPI specification."
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"Destination JSON path (default: {DEFAULT_OUTPUT_PATH.relative_to(REPO_ROOT)}).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify committed file matches generated OpenAPI JSON without modifying it.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    output_path: pathlib.Path = args.output
    expected = render_openapi_json()

    if args.check:
        if not output_path.is_file():
            sys.stderr.write(
                f"OpenAPI spec missing at {output_path}. "
                "Run 'python3 scripts/export_openapi.py' to generate it.\n"
            )
            return 1
        actual = output_path.read_text(encoding="utf-8")
        if actual != expected:
            diff_lines = list(
                difflib.unified_diff(
                    actual.splitlines(keepends=True),
                    expected.splitlines(keepends=True),
                    fromfile=str(output_path),
                    tofile="generated",
                    n=2,
                )
            )
            preview = "".join(diff_lines[:40])
            sys.stderr.write(
                f"OpenAPI spec at {output_path} is out of date.\n"
                f"{preview}"
                "Run 'python3 scripts/export_openapi.py' to regenerate it.\n"
            )
            return 1
        sys.stdout.write(f"OpenAPI spec at {output_path} is up to date.\n")
        return 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(expected, encoding="utf-8")
    sys.stdout.write(f"Wrote OpenAPI spec to {output_path}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

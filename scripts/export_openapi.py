"""Export deterministic OpenAPI 3.1 schema for the Sourdough v2 Headless API (`/api/v1`)."""

from __future__ import annotations

import argparse
import difflib
import json
import pathlib
import sys
import tempfile
from typing import TYPE_CHECKING

from sourdough.api.app import create_app
from sourdough.foundation.clock import Clock, SystemClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.platform.sovereignty import HostOperatorStore

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.api.context import MountedCompany
    from sourdough.foundation.types import CompanyPolicy, DeviceKind, StepUpCredentialKind
    from sourdough.platform.sovereignty import CompanyRecord, DeviceRecord

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_PATH = REPO_ROOT / "apps" / "client" / "src" / "api" / "openapi.json"


class _SchemaOnlyNode:
    """Stub `NodeRuntime` used strictly to build the FastAPI OpenAPI document offline."""

    def __init__(self, tmp_dir: pathlib.Path) -> None:
        self._config = RuntimeConfig(data_dir=tmp_dir, host="127.0.0.1")
        self._clock: Clock = SystemClock()
        self._host_store = HostOperatorStore(tmp_dir)

    @property
    def config(self) -> RuntimeConfig:
        return self._config

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def host_store(self) -> HostOperatorStore:
        return self._host_store

    def list_mounted_companies(self) -> tuple[MountedCompany, ...]:
        return ()

    def get_mounted_company(self, company_id: str) -> MountedCompany | None:
        _ = company_id
        return None

    def all_active_device_pubkeys(self) -> tuple[str, ...]:
        return ()

    def readiness_checks(self) -> tuple[bool, dict[str, str]]:
        return True, {}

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
        raise NotImplementedError

    def import_company_bundle(
        self,
        *,
        bundle_bytes: bytes,
        caller_public_key_ed25519: str,
        trace_id: str,
    ) -> dict[str, object]:
        raise NotImplementedError

    def schedule_company_purge(self, company_id: str) -> None:
        raise NotImplementedError

    async def destroy_sandboxes(self, company_id: str, sandbox_ids: tuple[str, ...]) -> None:
        raise NotImplementedError

    async def configure_company_relay(self, company_id: str, relay_url: str | None) -> None:
        raise NotImplementedError

    def try_acquire_export_slot(self) -> bool:
        return True

    def release_export_slot(self) -> None:
        return None

    def try_acquire_blob_download_slot(self) -> bool:
        return True

    def release_blob_download_slot(self) -> None:
        return None

    def acquire_sse_slot(self, *, company_id: str, device_key: str) -> None:
        _ = (company_id, device_key)

    def release_sse_slot(self, *, company_id: str, device_key: str) -> None:
        _ = (company_id, device_key)


def build_openapi_schema() -> dict[str, object]:
    """Generate the canonical Sourdough v2 `/api/v1` OpenAPI 3.1 schema with zero DB startup."""
    with tempfile.TemporaryDirectory(prefix="sourdough-openapi-") as tmp:
        node = _SchemaOnlyNode(pathlib.Path(tmp))
        app = create_app(node)
        raw = app.openapi()
        return {str(k): v for k, v in raw.items()}


def render_openapi_json() -> str:
    """Render deterministic formatted JSON for OpenAPI diffing and code generation."""
    return json.dumps(build_openapi_schema(), indent=2, sort_keys=True) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """Export or `--check` the OpenAPI schema file."""
    parser = argparse.ArgumentParser(description="Export Sourdough v2 OpenAPI 3.1 schema.")
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_OUTPUT_PATH)
    parser.add_argument(
        "--check", action="store_true", help="Fail non-zero if file is out of date."
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    rendered = render_openapi_json()
    target: pathlib.Path = args.output
    if args.check:
        if not target.is_file():
            sys.stderr.write(f"ERROR: OpenAPI schema file missing at {target}\n")
            return 1
        current = target.read_text(encoding="utf-8")
        if current != rendered:
            diff = difflib.unified_diff(
                current.splitlines(keepends=True),
                rendered.splitlines(keepends=True),
                fromfile=str(target),
                tofile="generated",
            )
            sys.stderr.writelines(list(diff)[:80])
            sys.stderr.write(
                "\nRun `python -m scripts.export_openapi` to refresh OpenAPI schema.\n"
            )
            return 1
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered, encoding="utf-8")
    sys.stdout.write(f"Exported OpenAPI 3.1 schema to {target}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Pure declarative manifest parser & validator for /repo/company/widgets/*.json views."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from sourdough.foundation.contracts.admin import AppViewSummaryDto
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.json_codec import JsonMapping, JsonObject, json_dict, parse_json_value

WIDGET_DIR_PREFIX = "company/widgets/"
MIN_WIDGET_REFRESH_SECONDS = 5
MAX_WIDGET_REFRESH_SECONDS = 3600
MAX_WIDGET_FILE_BYTES = 256 * 1024

ALLOWED_WIDGET_LAYOUTS = frozenset({"metrics", "table", "series", "json", "markdown", "progress"})
ALLOWED_CORE_METRICS = frozenset(
    {"scorecard", "budget_status", "work_summary", "readiness_summary"}
)

WidgetSourceKind = Literal["connector_view", "repo_file", "core_metric"]


@dataclass(frozen=True, slots=True)
class ParsedWidgetSource:
    """Validated declarative data source for one Company App View block."""

    kind: WidgetSourceKind
    connector: str | None = None
    view_id: str | None = None
    path: str | None = None
    format: Literal["json", "markdown"] | None = None
    metric: str | None = None
    params: JsonMapping = field(default_factory=dict)

    def to_dict(self) -> JsonObject:
        if self.kind == "connector_view":
            base: JsonObject = {
                "kind": "connector_view",
                "connector": self.connector or "",
                "view_id": self.view_id or "",
            }
            return {**base, "params": dict(self.params)} if self.params else base
        if self.kind == "repo_file":
            base = {"kind": "repo_file", "path": self.path or ""}
            return {**base, "format": self.format} if self.format is not None else base
        base = {"kind": "core_metric", "metric": self.metric or ""}
        return {**base, "params": dict(self.params)} if self.params else base


@dataclass(frozen=True, slots=True)
class ParsedWidgetBlock:
    """Validated declarative panel inside a CompanyWidgetManifest."""

    id: str
    title: str
    layout: str
    source: ParsedWidgetSource
    span: int | None = None

    def to_dict(self) -> JsonObject:
        out: JsonObject = {
            "id": self.id,
            "title": self.title,
            "layout": self.layout,
            "source": self.source.to_dict(),
        }
        if self.span is not None:
            out["span"] = self.span
        return out


def clamp_widget_refresh_seconds(raw: object) -> int | None:
    """Clamp optional refresh_seconds strictly to [5, 3600]; non-positive or invalid -> None."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw) or raw <= 0:
        return None
    rounded = round(raw)
    return min(MAX_WIDGET_REFRESH_SECONDS, max(MIN_WIDGET_REFRESH_SECONDS, rounded))


def slug_from_widget_path(path: str) -> str:
    rel = path[len(WIDGET_DIR_PREFIX) :] if path.startswith(WIDGET_DIR_PREFIX) else path
    return rel[:-5] if rel.lower().endswith(".json") else rel


def title_from_widget_path(path: str) -> str:
    stem = slug_from_widget_path(path)
    parts = [p for p in stem.replace("_", "-").split("-") if p]
    return " ".join(p[0].upper() + p[1:] for p in parts) or stem or "View"


def validate_repo_relative_path(raw: str) -> str:
    """Validate and normalize a company repo relative path, rejecting traversal & null bytes."""
    cleaned = raw.strip().lstrip("/")
    if not cleaned or "\x00" in cleaned or "\\" in cleaned:
        raise ValidationFailedError(f"Invalid repo_file path '{raw}'.")
    segments = cleaned.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        raise ValidationFailedError(f"Repo path '{raw}' contains forbidden traversal segments.")
    return "/".join(segments)


def _parse_connector_view_source(
    raw: JsonMapping,
) -> tuple[ParsedWidgetSource | None, str | None]:
    conn = raw.get("connector")
    vid = raw.get("view_id")
    if not isinstance(conn, str) or not conn.strip():
        return None, "connector_view requires non-empty 'connector'"
    if not isinstance(vid, str) or not vid.strip():
        return None, "connector_view requires non-empty 'view_id'"
    params_raw = raw.get("params")
    if params_raw is not None and not isinstance(params_raw, Mapping):
        return None, "connector_view 'params' must be a JSON object"
    return (
        ParsedWidgetSource(
            kind="connector_view",
            connector=conn.strip(),
            view_id=vid.strip(),
            params=json_dict(params_raw) if isinstance(params_raw, Mapping) else {},
        ),
        None,
    )


def _parse_repo_file_source(
    raw: JsonMapping,
) -> tuple[ParsedWidgetSource | None, str | None]:
    raw_path = raw.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "repo_file requires non-empty 'path'"
    try:
        clean_path = validate_repo_relative_path(raw_path)
    except ValidationFailedError as exc:
        return None, exc.message
    raw_fmt = raw.get("format")
    fmt: Literal["json", "markdown"] | None = None
    if raw_fmt is not None:
        if raw_fmt == "json":
            fmt = "json"
        elif raw_fmt == "markdown":
            fmt = "markdown"
        else:
            return None, f"unsupported repo_file format '{raw_fmt}'; expected 'json' or 'markdown'"
    return ParsedWidgetSource(kind="repo_file", path=clean_path, format=fmt), None


def _parse_core_metric_source(
    raw: JsonMapping,
) -> tuple[ParsedWidgetSource | None, str | None]:
    metric = raw.get("metric")
    if not isinstance(metric, str) or metric.strip() not in ALLOWED_CORE_METRICS:
        allowed = ", ".join(sorted(ALLOWED_CORE_METRICS))
        return None, f"unsupported core_metric '{metric}'; allowed: {allowed}"
    params_raw = raw.get("params")
    if params_raw is not None and not isinstance(params_raw, Mapping):
        return None, "core_metric 'params' must be a JSON object"
    return (
        ParsedWidgetSource(
            kind="core_metric",
            metric=metric.strip(),
            params=json_dict(params_raw) if isinstance(params_raw, Mapping) else {},
        ),
        None,
    )


def _parse_block_source(raw: object) -> tuple[ParsedWidgetSource | None, str | None]:
    if not isinstance(raw, Mapping):
        return None, "block source must be a JSON object"
    obj = json_dict(raw)
    kind = obj.get("kind")
    if kind == "connector_view":
        return _parse_connector_view_source(obj)
    if kind == "repo_file":
        return _parse_repo_file_source(obj)
    if kind == "core_metric":
        return _parse_core_metric_source(obj)
    return None, f"unsupported block source kind '{kind}'"


def _parse_block(raw: object, idx: int) -> tuple[ParsedWidgetBlock | None, str | None]:
    if not isinstance(raw, Mapping):
        return None, f"Block {idx + 1} must be a JSON object."
    obj = json_dict(raw)
    layout = obj.get("layout")
    if not isinstance(layout, str) or layout not in ALLOWED_WIDGET_LAYOUTS:
        return None, f"Block {idx + 1} has unsupported layout '{layout}'."
    source, err = _parse_block_source(obj.get("source"))
    if source is None:
        return None, f"Block {idx + 1}: {err}."
    raw_id = obj.get("id")
    raw_title = obj.get("title")
    raw_span = obj.get("span")
    span: int | None = None
    if (
        isinstance(raw_span, (int, float))
        and not isinstance(raw_span, bool)
        and math.isfinite(raw_span)
    ):
        span = max(1, min(12, int(raw_span)))
    return (
        ParsedWidgetBlock(
            id=raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else f"block_{idx + 1}",
            title=(
                raw_title.strip()
                if isinstance(raw_title, str) and raw_title.strip()
                else f"Panel {idx + 1}"
            ),
            layout=layout,
            source=source,
            span=span,
        ),
        None,
    )


def error_widget_summary(
    path: str, error: str
) -> tuple[AppViewSummaryDto, tuple[ParsedWidgetBlock, ...]]:
    """Build a graceful parse_error AppViewSummaryDto for a malformed widget file."""
    return (
        AppViewSummaryDto(
            id=slug_from_widget_path(path),
            path=path,
            title=title_from_widget_path(path),
            parse_error=error,
        ),
        (),
    )


def _parse_manifest_blocks(raw_blocks: object) -> tuple[list[ParsedWidgetBlock], str | None]:
    valid_blocks: list[ParsedWidgetBlock] = []
    block_errors: list[str] = []
    if isinstance(raw_blocks, list):
        for idx, item in enumerate(raw_blocks):
            blk, err = _parse_block(item, idx)
            if blk is not None:
                valid_blocks.append(blk)
            elif err is not None:
                block_errors.append(err)
    if not valid_blocks:
        return valid_blocks, (
            "; ".join(block_errors)
            if block_errors
            else "Widget manifest declares no valid declarative blocks."
        )
    return valid_blocks, "; ".join(block_errors) if block_errors else None


def parse_company_widget_manifest(
    path: str, raw_bytes: bytes
) -> tuple[AppViewSummaryDto, tuple[ParsedWidgetBlock, ...]]:
    """Parse and validate one /repo/company/widgets/*.json file without throwing."""
    if len(raw_bytes) > MAX_WIDGET_FILE_BYTES:
        return error_widget_summary(
            path,
            f"Widget manifest exceeds max size ({len(raw_bytes)} > {MAX_WIDGET_FILE_BYTES} bytes).",
        )
    try:
        parsed = parse_json_value(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return error_widget_summary(path, f"Invalid widget JSON: {exc}")
    if not isinstance(parsed, dict):
        return error_widget_summary(path, "Widget manifest must be a JSON object.")
    raw_ver = parsed.get("version")
    if raw_ver is not None and (isinstance(raw_ver, bool) or raw_ver != 1):
        return error_widget_summary(
            path, f"Unsupported widget manifest version '{raw_ver}' (expected 1)."
        )

    raw_id = parsed.get("id")
    view_id = (
        raw_id.strip()
        if isinstance(raw_id, str) and raw_id.strip()
        else slug_from_widget_path(path)
    )
    raw_title = parsed.get("title")
    title = (
        raw_title.strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else title_from_widget_path(path)
    )
    raw_desc = parsed.get("description")
    description = raw_desc.strip() if isinstance(raw_desc, str) else ""
    refresh_seconds = clamp_widget_refresh_seconds(parsed.get("refresh_seconds"))
    valid_blocks, parse_error = _parse_manifest_blocks(parsed.get("blocks"))
    summary = AppViewSummaryDto(
        id=view_id,
        path=path,
        title=title,
        description=description,
        refresh_seconds=refresh_seconds,
        blocks=tuple(b.to_dict() for b in valid_blocks),
        parse_error=parse_error,
    )
    return summary, tuple(valid_blocks)


__all__ = [
    "ALLOWED_CORE_METRICS",
    "ALLOWED_WIDGET_LAYOUTS",
    "MAX_WIDGET_FILE_BYTES",
    "MAX_WIDGET_REFRESH_SECONDS",
    "MIN_WIDGET_REFRESH_SECONDS",
    "WIDGET_DIR_PREFIX",
    "ParsedWidgetBlock",
    "ParsedWidgetSource",
    "WidgetSourceKind",
    "clamp_widget_refresh_seconds",
    "error_widget_summary",
    "parse_company_widget_manifest",
    "slug_from_widget_path",
    "title_from_widget_path",
    "validate_repo_relative_path",
]

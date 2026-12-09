"""Plane 1 AppViewRegistry: discover, validate, authorize & render Company App Views."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, is_dataclass

import httpx
from pydantic import BaseModel

from sourdough.company.connectors.app_view_manifest import (
    ALLOWED_CORE_METRICS,
    ALLOWED_WIDGET_LAYOUTS,
    MAX_WIDGET_FILE_BYTES,
    MAX_WIDGET_REFRESH_SECONDS,
    MIN_WIDGET_REFRESH_SECONDS,
    WIDGET_DIR_PREFIX,
    ParsedWidgetBlock,
    ParsedWidgetSource,
    WidgetSourceKind,
    clamp_widget_refresh_seconds,
    error_widget_summary,
    parse_company_widget_manifest,
    validate_repo_relative_path,
)
from sourdough.company.governance import PolicyService, is_board_actor
from sourdough.company.scorecard import compute_scorecard
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.admin import (
    AppViewListDto,
    AppViewRenderDto,
    AppViewRenderedBlockDto,
    AppViewSummaryDto,
)
from sourdough.foundation.contracts.proxy import PauseGuard
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.coverage import CoverageAccumulator
from sourdough.foundation.errors import (
    NotFoundError,
    PausedError,
    PreconditionFailedError,
    SourdoughError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import JsonMapping, JsonObject, json_dict, parse_json_value
from sourdough.foundation.protected_paths import enforce_oracle_read_wall
from sourdough.foundation.scrubbing import scrub_value

_WORK_SUMMARY_QUERY_LIMIT = 5000
_READINESS_QUEUE_QUERY_LIMIT = 5000
_REPO_MANIFEST_ERRORS = (SourdoughError, OSError, ValueError, RuntimeError)
_VIEW_RENDER_ERRORS = (
    httpx.HTTPError,
    OSError,
    TimeoutError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RuntimeError,
)


@dataclass(frozen=True, slots=True)
class _BlockOutcome:
    data: JsonMapping | None = None
    stale: bool = False
    error: str | None = None
    error_code: str | None = None
    error_hint: str | None = None


@dataclass(frozen=True, slots=True)
class AppViewRegistryDeps:
    """Plane 1 dependencies for discovering, authorizing, and rendering Company App Views."""

    repo: RepoStore
    state: StateStore
    config_provider: Callable[[], RuntimeConfig]
    get_connector: Callable[[str], ConnectorRecord]
    fetch_connector_view: Callable[..., Awaitable[JsonMapping]]
    policies: PolicyService | None = None
    pause_guard: PauseGuard | None = None
    budget_status_provider: Callable[[], object] | None = None
    clock: Clock | None = None


def _normalize_arbitrary_mapping(value: object) -> JsonObject:
    if isinstance(value, BaseModel):
        return json_dict(value.model_dump(mode="json"))
    if is_dataclass(value) and not isinstance(value, type):
        return json_dict(asdict(value))
    if isinstance(value, Mapping):
        return json_dict(value)
    return {"value": value}


class AppViewRegistry:
    """Plane 1 owner of /repo/company/widgets/*.json discovery, IAM checks & rendering."""

    def __init__(self, deps: AppViewRegistryDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()

    def default_branch(self) -> str:
        """Resolve configured company repository default branch (never hardcoded)."""
        cfg = self._deps.config_provider()
        branch = (cfg.repo.default_branch or "").strip()
        return branch or "main"

    def _discover_entries(
        self,
    ) -> tuple[str, list[tuple[AppViewSummaryDto, tuple[ParsedWidgetBlock, ...]]]]:
        branch = self.default_branch()
        try:
            files = self._deps.repo.list_files(ref=branch, prefix="company/widgets")
        except NotFoundError, SourdoughError, OSError:
            return branch, []
        entries_meta = sorted(
            (
                (f.path, f.size_bytes)
                for f in files
                if f.kind == "file"
                and f.path.startswith(WIDGET_DIR_PREFIX)
                and f.path.endswith(".json")
                and "/" not in f.path[len(WIDGET_DIR_PREFIX) :]
            ),
            key=lambda item: item[0],
        )
        results: list[tuple[AppViewSummaryDto, tuple[ParsedWidgetBlock, ...]]] = []
        seen_ids: dict[str, str] = {}
        for path, size_bytes in entries_meta:
            if size_bytes > MAX_WIDGET_FILE_BYTES:
                size_err = (
                    f"Widget manifest exceeds max size "
                    f"({size_bytes} > {MAX_WIDGET_FILE_BYTES} bytes)."
                )
                results.append(error_widget_summary(path, size_err))
                continue
            try:
                raw = self._deps.repo.read_file(path, ref=branch)
            except _REPO_MANIFEST_ERRORS as exc:
                results.append(error_widget_summary(path, f"Could not load widget manifest: {exc}"))
                continue
            summary, blocks = parse_company_widget_manifest(path, raw)
            if summary.id in seen_ids:
                dup_err = (
                    f"Duplicate widget id '{summary.id}' "
                    f"(already defined in '{seen_ids[summary.id]}')."
                )
                results.append(
                    (
                        AppViewSummaryDto(
                            id=summary.id, path=path, title=summary.title, parse_error=dup_err
                        ),
                        (),
                    )
                )
                continue
            seen_ids[summary.id] = path
            results.append((summary, blocks))
        return branch, results

    def list_views(self) -> AppViewListDto:
        """Discover and validate all /repo/company/widgets/*.json views on default_branch."""
        branch, entries = self._discover_entries()
        return AppViewListDto(branch=branch, views=tuple(summary for summary, _ in entries))

    async def render_view(
        self,
        view_id: str,
        *,
        actor_id: str = "board:owner",
        refresh: bool = False,
    ) -> AppViewRenderDto:
        """Render one Company App View with IAM enforcement, bounded reads & core metrics."""
        branch, entries = self._discover_entries()
        needle = view_id.strip()
        match = next(
            (
                (summary, blocks)
                for summary, blocks in entries
                if summary.path == needle or summary.id == needle
            ),
            None,
        )
        if match is None:
            raise NotFoundError(
                f"Company App View '{view_id}' not found on branch '{branch}'.",
                hint="Inspect available views via GET /v1/admin/views or action 'view.list'.",
            )
        summary, blocks = match
        now_ns = self._clock.now_ns()
        rendered = [
            await self._render_block(
                blk,
                branch=branch,
                actor_id=actor_id,
                refresh=refresh,
                now_ns=now_ns,
            )
            for blk in blocks
        ]
        return AppViewRenderDto(
            id=summary.id,
            path=summary.path,
            title=summary.title,
            description=summary.description,
            refresh_seconds=summary.refresh_seconds,
            parse_error=summary.parse_error,
            rendered_at_ns=now_ns,
            blocks=tuple(rendered),
        )

    async def _render_block(
        self,
        blk: ParsedWidgetBlock,
        *,
        branch: str,
        actor_id: str,
        refresh: bool,
        now_ns: int,
    ) -> AppViewRenderedBlockDto:
        src = blk.source
        if src.kind == "connector_view":
            return await self._render_connector_view_block(
                blk, actor_id=actor_id, refresh=refresh, now_ns=now_ns
            )
        if src.kind == "repo_file":
            return self._render_repo_file_block(
                blk, branch=branch, actor_id=actor_id, now_ns=now_ns
            )
        return self._render_core_metric_block(blk, now_ns=now_ns)

    async def _authorize_and_fetch_connector_view(
        self,
        conn_name: str,
        view_id: str,
        *,
        params: JsonMapping,
        actor_id: str,
        refresh: bool,
    ) -> JsonMapping:
        is_board = is_board_actor(actor_id, self._deps.config_provider())
        rec: ConnectorRecord | None = None
        try:
            rec = self._deps.get_connector(conn_name)
        except NotFoundError:
            rec = None
        if not is_board and self._deps.policies is not None:
            ctx: JsonMapping = (
                {
                    "effect_class": "read",
                    "ledger_authority": rec.ledger_authority,
                    "connector_name": rec.name,
                }
                if rec is not None
                else {"effect_class": "read"}
            )
            self._deps.policies.require_allowed(
                actor_id=actor_id,
                action="connector.view",
                resource=f"connector:{conn_name}",
                context=ctx,
            )
        if rec is None:
            raise NotFoundError(f"Connector '{conn_name}' not found.")
        if rec.status != "active":
            raise PreconditionFailedError(f"Connector '{conn_name}' is disabled.")
        if (
            not is_board
            and self._deps.pause_guard is not None
            and self._deps.pause_guard.is_paused(connector_name=conn_name)
        ):
            raise PausedError(f"Connector '{conn_name}' is paused.")
        return await self._deps.fetch_connector_view(
            conn_name, view_id, params=dict(params), refresh=refresh
        )

    @staticmethod
    def _block_dto(
        blk: ParsedWidgetBlock,
        *,
        label: str,
        now_ns: int,
        outcome: _BlockOutcome,
    ) -> AppViewRenderedBlockDto:
        return AppViewRenderedBlockDto(
            id=blk.id,
            title=blk.title,
            layout=blk.layout,
            span=blk.span,
            source_kind=blk.source.kind,
            source_label=label,
            connector=blk.source.connector,
            view_id=blk.source.view_id,
            cached_at_ns=now_ns,
            stale=outcome.stale,
            data=scrub_value(dict(outcome.data)) if outcome.data is not None else None,
            error=outcome.error,
            error_code=outcome.error_code,
            error_hint=outcome.error_hint,
        )

    async def _render_connector_view_block(
        self,
        blk: ParsedWidgetBlock,
        *,
        actor_id: str,
        refresh: bool,
        now_ns: int,
    ) -> AppViewRenderedBlockDto:
        conn_name = blk.source.connector or ""
        view_id = blk.source.view_id or ""
        label = f"connector:{conn_name}/{view_id}"
        try:
            res = await self._authorize_and_fetch_connector_view(
                conn_name, view_id, params=blk.source.params, actor_id=actor_id, refresh=refresh
            )
            raw_cached = res.get("cached_at_ns")
            cached_at = (
                raw_cached
                if isinstance(raw_cached, int) and not isinstance(raw_cached, bool)
                else now_ns
            )
            hint = str(res["error_hint"]) if res.get("error_hint") else None
            return self._block_dto(
                blk,
                label=label,
                now_ns=cached_at,
                outcome=_BlockOutcome(
                    data=json_dict(res.get("data")),
                    stale=bool(res.get("stale", False)),
                    error_hint=hint,
                ),
            )
        except SourdoughError as exc:
            return self._block_dto(
                blk,
                label=label,
                now_ns=now_ns,
                outcome=_BlockOutcome(
                    error=exc.message, error_code=exc.code.value, error_hint=exc.hint or None
                ),
            )
        except _VIEW_RENDER_ERRORS as exc:
            return self._block_dto(
                blk,
                label=label,
                now_ns=now_ns,
                outcome=_BlockOutcome(error=str(exc), error_code="view_render_error"),
            )

    def _render_repo_file_block(
        self, blk: ParsedWidgetBlock, *, branch: str, actor_id: str, now_ns: int
    ) -> AppViewRenderedBlockDto:
        path = blk.source.path or ""
        label = f"/repo/{path}"
        is_board = is_board_actor(actor_id, self._deps.config_provider())
        try:
            clean = validate_repo_relative_path(path)
            enforce_oracle_read_wall(clean, is_board=is_board)
            raw = self._deps.repo.read_file(clean, ref=branch)
            if len(raw) > MAX_WIDGET_FILE_BYTES:
                raise ValidationFailedError(
                    f"Repo file '{clean}' exceeds max view size "
                    f"({len(raw)} > {MAX_WIDGET_FILE_BYTES} bytes)."
                )
            text = raw.decode("utf-8", errors="replace")
            is_md = (
                blk.source.format == "markdown"
                or (blk.source.format is None and blk.layout == "markdown")
                or (blk.source.format is None and clean.lower().endswith(".md"))
            )
            if is_md:
                payload: JsonObject = {"markdown": text}
            else:
                parsed = parse_json_value(text) if text.strip() else {}
                payload = (
                    {"items": parsed}
                    if isinstance(parsed, list)
                    else (json_dict(parsed) if isinstance(parsed, Mapping) else {"value": parsed})
                )
            return self._block_dto(
                blk, label=label, now_ns=now_ns, outcome=_BlockOutcome(data=payload)
            )
        except (SourdoughError, json.JSONDecodeError, OSError, ValueError) as exc:
            msg = exc.message if isinstance(exc, SourdoughError) else f"Repo view error: {exc}"
            code = (
                exc.code.value
                if isinstance(exc, SourdoughError)
                else (
                    "invalid_json" if isinstance(exc, json.JSONDecodeError) else "repo_read_error"
                )
            )
            return self._block_dto(
                blk, label=label, now_ns=now_ns, outcome=_BlockOutcome(error=msg, error_code=code)
            )

    def _compute_scorecard_metric(self, params: Mapping[str, object]) -> dict[str, object]:
        days_raw = params.get("window_days", 7)
        days = int(days_raw) if isinstance(days_raw, int) and not isinstance(days_raw, bool) else 7
        agent_raw = params.get("agent_id")
        agent_id = agent_raw if isinstance(agent_raw, str) and agent_raw.strip() else None
        sc = compute_scorecard(
            self._deps.state,
            agent_id=agent_id,
            window_days=days,
            clock=self._clock,
            repo=self._deps.repo,
            default_branch=self.default_branch(),
        )
        totals = sc["company_totals"]
        return {
            **sc,
            "items": [
                {"label": "Window Days", "value": sc["window_days"]},
                {"label": "Total Shifts", "value": totals.get("shifts_total", 0)},
                {"label": "Success Rate", "value": totals.get("shift_success_rate")},
                {"label": "Work Completed", "value": totals.get("works_completed", 0)},
            ],
        }

    def _compute_budget_status_metric(self) -> dict[str, object]:
        if self._deps.budget_status_provider is None:
            return {"available": False, "items": [{"label": "Budget Guard", "value": "n/a"}]}
        snap = _normalize_arbitrary_mapping(self._deps.budget_status_provider())
        comp = snap.get("company")
        if isinstance(comp, Mapping):
            items: list[dict[str, object]] = [
                {"label": "Enabled", "value": snap.get("enabled", True)},
                {"label": "USD Used (Minor)", "value": comp.get("usd_used_minor", 0)},
                {"label": "USD Limit (Minor)", "value": comp.get("usd_limit_minor")},
                {"label": "Tokens Used", "value": comp.get("tokens_used", 0)},
                {"label": "Tokens Limit", "value": comp.get("tokens_limit")},
            ]
            by_agent = snap.get("by_agent")
            if isinstance(by_agent, list):
                items.append({"label": "Active Agents", "value": len(by_agent)})
        else:
            items = [
                {"label": k.replace("_", " ").title(), "value": v}
                for k, v in snap.items()
                if isinstance(v, (str, int, float, bool))
            ]
        return {**snap, "items": items}

    def _compute_work_summary_metric(self) -> dict[str, object]:
        with self._deps.state.begin_read() as ro:
            rows = list(ro.collab.list_work_items(limit=_WORK_SUMMARY_QUERY_LIMIT))
        cov = CoverageAccumulator()
        cov.observe_bounded_query("work_items", returned=len(rows), limit=_WORK_SUMMARY_QUERY_LIMIT)
        by_status: dict[str, int] = {}
        by_kind: dict[str, int] = {}
        for w in rows:
            by_status[w.status] = by_status.get(w.status, 0) + 1
            by_kind[w.kind] = by_kind.get(w.kind, 0) + 1
        total_label = "Total Work (Sampled)" if cov.status == "partial" else "Total Work"
        summary_items: list[dict[str, object]] = [
            {"label": total_label, "value": len(rows)},
            {"label": "Open", "value": by_status.get("open", 0)},
            {"label": "In Progress", "value": by_status.get("in_progress", 0)},
            {"label": "Done", "value": by_status.get("done", 0)},
        ]
        if cov.status != "complete":
            summary_items.append({"label": "Coverage", "value": cov.status})
        return {
            "total": len(rows),
            "by_status": by_status,
            "by_kind": by_kind,
            "coverage": cov.to_dict(),
            "items": summary_items,
        }

    def _compute_readiness_summary_metric(self) -> dict[str, object]:
        repo_ok, repo_err = self._deps.repo.is_available()
        with self._deps.state.begin_read() as ro:
            active_agents = len(ro.agents.list(status="active"))
            connectors = ro.connectors.list_connectors()
            active_conns = sum(1 for c in connectors if c.status == "active")
            unknown_rows = list(
                ro.connectors.list_outbox(
                    states=("outcome_unknown",), limit=_READINESS_QUEUE_QUERY_LIMIT
                )
            )
            dead_rows = list(
                ro.scheduler.list_inbox_items(
                    state="dead_letter", limit=_READINESS_QUEUE_QUERY_LIMIT
                )
            )
        rcov = CoverageAccumulator()
        rcov.observe_bounded_query(
            "outcome_unknown_outbox",
            returned=len(unknown_rows),
            limit=_READINESS_QUEUE_QUERY_LIMIT,
        )
        rcov.observe_bounded_query(
            "dead_letter_inbox", returned=len(dead_rows), limit=_READINESS_QUEUE_QUERY_LIMIT
        )
        unknown_outbox = len(unknown_rows)
        dead_letters = len(dead_rows)
        paused = bool(self._deps.pause_guard is not None and self._deps.pause_guard.is_paused())
        return {
            "mode": "baseline",
            "repo_available": repo_ok,
            "repo_error": repo_err,
            "active_agents": active_agents,
            "active_connectors": active_conns,
            "outcome_unknown_count": unknown_outbox,
            "dead_letter_count": dead_letters,
            "company_paused": paused,
            "coverage": rcov.to_dict(),
            "items": [
                {"label": "Repo Available", "value": repo_ok},
                {"label": "Active Agents", "value": active_agents},
                {"label": "Active Connectors", "value": active_conns},
                {"label": "Outcome Unknown", "value": unknown_outbox},
                {"label": "Dead Letters", "value": dead_letters},
            ],
        }

    def _compute_core_metric(self, metric: str, params: Mapping[str, object]) -> dict[str, object]:
        if metric == "scorecard":
            return self._compute_scorecard_metric(params)
        if metric == "budget_status":
            return self._compute_budget_status_metric()
        if metric == "work_summary":
            return self._compute_work_summary_metric()
        if metric == "readiness_summary":
            return self._compute_readiness_summary_metric()
        raise ValidationFailedError(f"Core metric '{metric}' is not allowlisted.")

    def _render_core_metric_block(
        self, blk: ParsedWidgetBlock, *, now_ns: int
    ) -> AppViewRenderedBlockDto:
        metric = blk.source.metric or ""
        label = f"core:{metric}"
        try:
            payload = self._compute_core_metric(metric, blk.source.params)
            return self._block_dto(
                blk, label=label, now_ns=now_ns, outcome=_BlockOutcome(data=payload)
            )
        except (SourdoughError, ValueError) as exc:
            msg = exc.message if isinstance(exc, SourdoughError) else str(exc)
            code = exc.code.value if isinstance(exc, SourdoughError) else "metric_error"
            return self._block_dto(
                blk, label=label, now_ns=now_ns, outcome=_BlockOutcome(error=msg, error_code=code)
            )


def app_view_list_to_dict(dto: AppViewListDto) -> JsonObject:
    """Serialize AppViewListDto for JSON responses and agent view.list action."""
    return asdict(dto)


def app_view_render_to_dict(dto: AppViewRenderDto) -> JsonObject:
    """Serialize AppViewRenderDto for JSON responses and agent view.render action."""
    return asdict(dto)


__all__ = [
    "ALLOWED_CORE_METRICS",
    "ALLOWED_WIDGET_LAYOUTS",
    "MAX_WIDGET_FILE_BYTES",
    "MAX_WIDGET_REFRESH_SECONDS",
    "MIN_WIDGET_REFRESH_SECONDS",
    "WIDGET_DIR_PREFIX",
    "AppViewRegistry",
    "AppViewRegistryDeps",
    "ParsedWidgetBlock",
    "ParsedWidgetSource",
    "WidgetSourceKind",
    "app_view_list_to_dict",
    "app_view_render_to_dict",
    "clamp_widget_refresh_seconds",
    "parse_company_widget_manifest",
    "validate_repo_relative_path",
]

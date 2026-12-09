"""Bounded Plane 1 in-memory LRU+TTL Read-Through view cache with stale-while-error."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import NotRequired, TypedDict, Unpack

import httpx

from sourdough.foundation.contracts.connector import ViewLayout
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import (
    ExternalTransportError,
    NotFoundError,
    PausedError,
    PolicyDeniedError,
    SourdoughError,
    UnauthorizedError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import JsonMapping, JsonObject, dump_json

_NON_STALE_ERRORS = (
    PolicyDeniedError,
    NotFoundError,
    ValidationFailedError,
    UnauthorizedError,
    PausedError,
)
_UPSTREAM_VIEW_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)


class ViewSnapshotDict(TypedDict):
    """Cached or freshly fetched read-through connector view snapshot."""

    view_id: str
    layout: ViewLayout
    data: JsonObject
    cached_at_ns: int
    stale: bool
    error_hint: NotRequired[str]


class ViewFetchOptions(TypedDict):
    """Parameters for fetching or serving a cached connector view."""

    connector_name: str
    view_id: str
    layout: ViewLayout
    params: JsonMapping
    fetcher: Callable[[], Awaitable[JsonMapping]]
    refresh: NotRequired[bool]


class ViewFetchWithTtlOptions(TypedDict):
    """Parameters for fetching a cached connector view with explicit (refresh, ttl_seconds)."""

    connector_name: str
    view_id: str
    layout: ViewLayout
    params: JsonMapping
    fetcher: Callable[[], Awaitable[JsonMapping]]
    opts: NotRequired[tuple[bool, int | None]]


@dataclass(frozen=True, slots=True)
class ViewFetchRequest:
    """Normalized request parameters for BoundedViewCache lookups."""

    connector_name: str
    view_id: str
    layout: ViewLayout
    params: JsonMapping
    fetcher: Callable[[], Awaitable[JsonMapping]]
    refresh: bool = False
    ttl_seconds: int | None = None


def validate_view_layout(layout: ViewLayout, data: JsonMapping) -> None:
    """Validate that fetched view data conforms to one of the neutral block layouts."""
    if layout == "metrics" and not isinstance(data.get("items"), list):
        raise ValidationFailedError("metrics view payload must contain list 'items'.")
    if layout == "table" and not (
        isinstance(data.get("columns"), list) and isinstance(data.get("rows"), list)
    ):
        raise ValidationFailedError("table view payload must contain 'columns' and 'rows'.")
    if layout == "series" and not isinstance(data.get("series"), list):
        raise ValidationFailedError("series view payload must contain list 'series'.")
    if layout == "markdown" and not isinstance(data.get("markdown", data.get("content")), str):
        raise ValidationFailedError("markdown view payload must contain string 'markdown'.")
    if layout == "progress" and not (
        isinstance(data.get("value"), (int, float))
        or isinstance(data.get("percent"), (int, float))
        or isinstance(data.get("steps"), list)
    ):
        raise ValidationFailedError(
            "progress view payload must contain numeric 'value'/'percent' or list 'steps'."
        )


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    view_id: str
    layout: ViewLayout
    data: JsonMapping
    cached_at_ns: int
    expires_at_ns: int


class BoundedViewCache:
    """Bounded Plane 1 LRU+TTL cache (max 128 entries, 30s default TTL, stale-while-error)."""

    def __init__(
        self,
        *,
        max_entries: int = 128,
        default_ttl_seconds: int = 30,
        max_ttl_seconds: int = 300,
        clock: Clock | None = None,
    ) -> None:
        self._max_entries = max_entries
        self._default_ttl_ns = min(default_ttl_seconds, max_ttl_seconds) * 1_000_000_000
        self._clock: Clock = clock or SystemClock()
        self._lock = threading.Lock()
        self._items: OrderedDict[str, _CacheEntry] = OrderedDict()

    def _key(self, connector_name: str, view_id: str, params: JsonMapping) -> str:
        return f"{connector_name}:{view_id}:{dump_json(dict(params))}"

    async def get_or_fetch(
        self,
        **opts: Unpack[ViewFetchOptions],
    ) -> ViewSnapshotDict:
        """Return cached snapshot or fetch fresh; fall back to stale snapshot on upstream error."""
        return await self._fetch_with_ttl(
            ViewFetchRequest(
                connector_name=opts["connector_name"],
                view_id=opts["view_id"],
                layout=opts["layout"],
                params=opts["params"],
                fetcher=opts["fetcher"],
                refresh=opts.get("refresh", False),
                ttl_seconds=None,
            )
        )

    async def get_or_fetch_with_ttl(
        self,
        **opts: Unpack[ViewFetchWithTtlOptions],
    ) -> ViewSnapshotDict:
        """Same as get_or_fetch with optional per-view (refresh, ttl_seconds) tuple."""
        refresh, ttl_seconds = opts.get("opts", (False, None))
        return await self._fetch_with_ttl(
            ViewFetchRequest(
                connector_name=opts["connector_name"],
                view_id=opts["view_id"],
                layout=opts["layout"],
                params=opts["params"],
                fetcher=opts["fetcher"],
                refresh=refresh,
                ttl_seconds=ttl_seconds,
            )
        )

    async def _fetch_with_ttl(self, req: ViewFetchRequest) -> ViewSnapshotDict:
        key = self._key(req.connector_name, req.view_id, req.params)
        now_ns = self._clock.now_ns()
        with self._lock:
            existing = self._items.get(key)
            if existing is not None and not req.refresh and existing.expires_at_ns > now_ns:
                self._items.move_to_end(key)
                return {
                    "view_id": existing.view_id,
                    "layout": existing.layout,
                    "data": dict(existing.data),
                    "cached_at_ns": existing.cached_at_ns,
                    "stale": False,
                }
        try:
            fresh = await req.fetcher()
            validate_view_layout(req.layout, fresh)
        except _NON_STALE_ERRORS:
            raise
        except _UPSTREAM_VIEW_ERRORS as exc:
            if existing is not None:
                return {
                    "view_id": existing.view_id,
                    "layout": existing.layout,
                    "data": dict(existing.data),
                    "cached_at_ns": existing.cached_at_ns,
                    "stale": True,
                    "error_hint": str(exc),
                }
            is_timeout = isinstance(exc, TimeoutError)
            raise ExternalTransportError(
                f"Upstream connector view '{req.connector_name}/{req.view_id}' failed: {exc}",
                status_code=504 if is_timeout else 502,
                retry_class="unknown_outcome",
                provenance={
                    "trust": "untrusted_external",
                    "source": f"connector:{req.connector_name}",
                },
            ) from exc

        eff_ttl_ns = (
            min(max(1, req.ttl_seconds), 300) * 1_000_000_000
            if req.ttl_seconds is not None
            else self._default_ttl_ns
        )
        entry = _CacheEntry(
            view_id=req.view_id,
            layout=req.layout,
            data=dict(fresh),
            cached_at_ns=now_ns,
            expires_at_ns=now_ns + eff_ttl_ns,
        )
        with self._lock:
            self._items[key] = entry
            self._items.move_to_end(key)
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)
        return {
            "view_id": entry.view_id,
            "layout": entry.layout,
            "data": dict(entry.data),
            "cached_at_ns": entry.cached_at_ns,
            "stale": False,
        }

    def invalidate(self, connector_name: str) -> None:
        """Evict all cached views belonging to a connector after config/status mutation."""
        prefix = f"{connector_name}:"
        with self._lock:
            for key in [k for k in self._items if k.startswith(prefix)]:
                self._items.pop(key, None)

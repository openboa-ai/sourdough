"""Bounded Plane 1 in-memory LRU+TTL Read-Through view cache with stale-while-error (ADR-28)."""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError

VALID_VIEW_LAYOUTS = frozenset({"metrics", "table", "series", "json"})


def validate_view_layout(
    layout: Literal["metrics", "table", "series", "json"], data: Mapping[str, Any]
) -> None:
    """Validate that fetched view data conforms to one of the 4 neutral block layouts."""
    if layout == "metrics" and not isinstance(data.get("items"), list):
        raise ValidationFailedError("metrics view payload must contain list 'items'.")
    if layout == "table" and not (
        isinstance(data.get("columns"), list) and isinstance(data.get("rows"), list)
    ):
        raise ValidationFailedError("table view payload must contain 'columns' and 'rows'.")
    if layout == "series" and not isinstance(data.get("series"), list):
        raise ValidationFailedError("series view payload must contain list 'series'.")


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    view_id: str
    layout: Literal["metrics", "table", "series", "json"]
    data: Mapping[str, Any]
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

    def _key(self, connector_name: str, view_id: str, params: Mapping[str, Any]) -> str:
        return f"{connector_name}:{view_id}:{json.dumps(dict(params), sort_keys=True)}"

    async def get_or_fetch(
        self,
        *,
        connector_name: str,
        view_id: str,
        layout: Literal["metrics", "table", "series", "json"],
        params: Mapping[str, Any],
        fetcher: Callable[[], Awaitable[Mapping[str, Any]]],
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Return cached snapshot or fetch fresh; fall back to stale snapshot on upstream error."""
        key = self._key(connector_name, view_id, params)
        now_ns = self._clock.now_ns()
        with self._lock:
            existing = self._items.get(key)
            if existing is not None and not refresh and existing.expires_at_ns > now_ns:
                self._items.move_to_end(key)
                return {
                    "view_id": existing.view_id,
                    "layout": existing.layout,
                    "data": dict(existing.data),
                    "cached_at_ns": existing.cached_at_ns,
                    "stale": False,
                }
        try:
            fresh = await fetcher()
            validate_view_layout(layout, fresh)
        except Exception as exc:
            if existing is not None:
                return {
                    "view_id": existing.view_id,
                    "layout": existing.layout,
                    "data": dict(existing.data),
                    "cached_at_ns": existing.cached_at_ns,
                    "stale": True,
                    "error_hint": str(exc),
                }
            raise PreconditionFailedError(
                f"Upstream connector view '{connector_name}/{view_id}' failed: {exc}"
            ) from exc

        entry = _CacheEntry(
            view_id=view_id,
            layout=layout,
            data=dict(fresh),
            cached_at_ns=now_ns,
            expires_at_ns=now_ns + self._default_ttl_ns,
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

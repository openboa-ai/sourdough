"""Bounded stdlib LRU map built over collections.OrderedDict."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator


class BoundedLru[K, V]:
    """Minimal insertion/access-ordered bounded LRU map with deterministic eviction."""

    __slots__ = ("_items", "_max_size")

    def __init__(self, max_size: int) -> None:
        self._max_size = max(1, max_size)
        self._items: OrderedDict[K, V] = OrderedDict()

    def get(self, key: K, default: V | None = None) -> V | None:
        if key not in self._items:
            return default
        self._items.move_to_end(key)
        return self._items[key]

    def put(self, key: K, value: V) -> None:
        if key in self._items:
            self._items.move_to_end(key)
        self._items[key] = value
        while len(self._items) > self._max_size:
            self._items.popitem(last=False)

    def pop(self, key: K, default: V | None = None) -> V | None:
        return self._items.pop(key, default)

    def clear(self) -> None:
        self._items.clear()

    def items(self) -> list[tuple[K, V]]:
        return list(self._items.items())

    def __contains__(self, key: object) -> bool:
        return key in self._items

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[K]:
        return iter(self._items)


__all__ = ["BoundedLru"]

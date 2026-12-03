"""Port 4: SecretStore pure secret resolution contract & single-use MaskedSecret."""

from __future__ import annotations

from typing import Protocol


class MaskedSecret:
    """Single-consumption Plane 1 secret wrapper preventing accidental logging or repr leaks."""

    __slots__ = ("_consumed", "_value")

    def __init__(self, value: str) -> None:
        if not value:
            raise ValueError("MaskedSecret value must be non-empty.")
        self._value: str | None = value
        self._consumed = False

    def reveal(self) -> str:
        """Consume and return the raw secret exactly once."""
        if self._consumed or self._value is None:
            raise RuntimeError("MaskedSecret has already been consumed.")
        value = self._value
        self._value = None
        self._consumed = True
        return value

    @property
    def consumed(self) -> bool:
        return self._consumed

    def __repr__(self) -> str:
        return "MaskedSecret(***)"

    def __str__(self) -> str:
        return "***"


class SecretStore(Protocol):
    """Port 4: Pure secret storage and resolution (scrubbing lives in foundation/scrubbing.py)."""

    store_name: str

    def has_secret(self, secret_ref: str) -> bool: ...

    def resolve_secret(self, secret_ref: str) -> MaskedSecret: ...

    def put_secret(self, key: str, secret: str) -> str: ...

    def delete_secret(self, key: str) -> bool: ...

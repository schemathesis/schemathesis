"""Schemathesis metadata attached to test functions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from schemathesis.core import NOT_SET, NotSet

METADATA_ATTR = "_schemathesis_metadata"


@dataclass
class SchemathesisMetadata:
    """Schemathesis data attached to a test function."""


T = TypeVar("T")


class Mark(Generic[T]):
    def __init__(
        self, *, attr_name: str, default: T | Callable[[], T] | None = None, check: Callable[[T], bool] | None = None
    ) -> None:
        self.attr_name = attr_name
        self._default = default
        self._check = check

    def get(self, func: Callable) -> T | None:
        """The value, or the default when it is unset or fails `check`."""
        value = getattr(getattr(func, METADATA_ATTR, None), self.attr_name, NOT_SET)
        if not isinstance(value, NotSet) and (self._check is None or self._check(value)):
            return value
        return self._default() if callable(self._default) else self._default

    def set(self, func: Callable, value: T) -> None:
        if not hasattr(func, METADATA_ATTR):
            setattr(func, METADATA_ATTR, SchemathesisMetadata())
        metadata = getattr(func, METADATA_ATTR)
        setattr(metadata, self.attr_name, value)

    def is_set(self, func: Callable) -> bool:
        return hasattr(getattr(func, METADATA_ATTR, None), self.attr_name)

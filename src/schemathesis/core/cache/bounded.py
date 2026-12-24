from __future__ import annotations

from collections import OrderedDict
from typing import Any, Final

MISSING: Final = object()


class BoundedCache:
    """LRU cache returning `MISSING` for absent keys so `None` can be a valid value."""

    __slots__ = ("_data", "_maxsize")

    def __init__(self, maxsize: int) -> None:
        self._data: OrderedDict[Any, Any] = OrderedDict()
        self._maxsize = maxsize

    def get(self, key: Any, default: Any = MISSING) -> Any:
        # Read before reordering: another thread may evict `key` in between, which free-threaded builds hit often.
        value = self._data.get(key, MISSING)
        if value is MISSING:
            return default
        try:
            self._data.move_to_end(key)
        except KeyError:
            pass
        return value

    def clear(self) -> None:
        self._data.clear()

    def __setitem__(self, key: Any, value: Any) -> None:
        self._data[key] = value
        # Another thread may evict `key`, or the last entry, in between. It checks the size after that, so stop here.
        try:
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)
        except KeyError:
            pass

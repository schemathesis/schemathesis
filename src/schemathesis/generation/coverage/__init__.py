from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Hashable

import jsonschema_rs

from schemathesis.core.cache import BoundedCache

# Format/pattern registries pinned per session; churn past this makes cached values worth little.
MAX_PINNED_REGISTRIES = 64


class GenerationSession:
    """Owns the caches one coverage run draws from; closing it releases them all."""

    __slots__ = (
        "_lock",
        "_pinned",
        "distinct_elements",
        "draw_outcomes",
        "format_validators",
        "pattern_strategies",
        "prepared_bundles",
        "schemas_without_examples",
        "shared_targets_seen",
        "bundles_without_dynamic_refs",
        "unexpected_methods_seen",
        "values",
    )

    def __init__(self) -> None:
        self.values: BoundedCache = BoundedCache(maxsize=2048)
        self.format_validators: dict[tuple[str, type[jsonschema_rs.Validator]], jsonschema_rs.Validator] = {}
        self.schemas_without_examples: BoundedCache = BoundedCache(maxsize=4096)
        self.prepared_bundles: BoundedCache = BoundedCache(maxsize=64)
        self.draw_outcomes: BoundedCache = BoundedCache(maxsize=128)
        self.distinct_elements: BoundedCache = BoundedCache(maxsize=16)
        self.pattern_strategies: BoundedCache = BoundedCache(maxsize=128)
        self.bundles_without_dynamic_refs: BoundedCache = BoundedCache(maxsize=64)
        # `(path, method)` pairs already probed with an undeclared method, so each path gets one probe per method.
        self.unexpected_methods_seen: set[tuple[str, str]] = set()
        # Cases that read the same for every operation reaching their target, so the run sends each once.
        self.shared_targets_seen: set[Hashable] = set()
        # Pinning a registry keeps its `id` from being recycled into a colliding token.
        self._pinned: OrderedDict[int, object] = OrderedDict()
        self._lock = threading.Lock()

    def token_for(self, obj: object) -> int:
        """A cache-key token for this registry, stable and unique while the session pins it."""
        key = id(obj)
        with self._lock:
            if key in self._pinned:
                self._pinned.move_to_end(key)
                return key
            self._pinned[key] = obj
            if len(self._pinned) > MAX_PINNED_REGISTRIES:
                self._pinned.popitem(last=False)
                # The dropped registry may be freed and its `id` recycled; no value keyed with it may survive.
                self.values.clear()
        return key

    def close(self) -> None:
        self.values.clear()
        self.format_validators.clear()
        self.schemas_without_examples.clear()
        self.prepared_bundles.clear()
        self.draw_outcomes.clear()
        self.distinct_elements.clear()
        self.pattern_strategies.clear()
        self.bundles_without_dynamic_refs.clear()
        with self._lock:
            self._pinned.clear()


# One process-wide session until callers construct run-scoped ones.
DEFAULT_GENERATION_SESSION = GenerationSession()

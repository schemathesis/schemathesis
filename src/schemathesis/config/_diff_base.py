from __future__ import annotations

import inspect
from collections.abc import Iterable
from dataclasses import fields, is_dataclass
from itertools import starmap
from typing import Any, ClassVar, TypeVar

T = TypeVar("T", bound="DiffBase")


def _required_parameters(cls: type) -> set[str]:
    return {
        name
        for name, parameter in inspect.signature(cls).parameters.items()
        if parameter.default is inspect.Parameter.empty and parameter.kind is not parameter.VAR_KEYWORD
    }


def with_default_enabled(section: dict[str, Any], enabled: bool | None) -> dict[str, Any]:
    """Apply the `enabled` value of the enclosing section to one that does not set its own."""
    return section if enabled is None else {"enabled": enabled, **section}


# Not a dataclass: subclasses are, and a base field would land before their own required ones.
class DiffBase:
    # Options a config file key or `update()` set; empty for Python-built configs, where explicit and default match.
    _source_keys: frozenset[str] = frozenset()

    # Config-file keys whose name differs from the option they set.
    _key_aliases: ClassVar[dict[str, str]] = {}

    def _mark_source_keys(self: T, keys: Iterable[str]) -> T:
        normalized = (key.replace("-", "_") for key in keys)
        self._source_keys = self._source_keys | {self._key_aliases.get(key, key) for key in normalized}
        return self

    def _apply(self, **values: object) -> None:
        """Set every provided option and record it as coming from an explicit source."""
        provided = [name for name, value in values.items() if value is not None]
        for name in provided:
            setattr(self, name, values[name])
        self._mark_source_keys(provided)

    def __repr__(self) -> str:
        """Show only the fields that differ from the default."""
        # A section with required arguments builds its default from them, so they always show.
        required = _required_parameters(self.__class__)
        default = self.__class__(**{name: getattr(self, name) for name in required})
        diffs = []
        # Every subclass is a dataclass; this base only holds the shared behaviour.
        for field in fields(self):  # type: ignore[arg-type]
            name = field.name
            if name.startswith("_") and name not in ("_seed", "_filter_set"):
                continue
            current_value = getattr(self, name)
            default_value = getattr(default, name)
            if name == "_seed":
                name = "seed"
            if name == "_filter_set":
                name = "filter_set"
            if name == "rate_limit" and current_value is not None:
                assert hasattr(self, "_rate_limit")
                current_value = self._rate_limit
            if name in required or self._has_diff(current_value, default_value):
                diffs.append(f"{name}={self._diff_repr(current_value, default_value)}")
        return f"{self.__class__.__name__}({', '.join(diffs)})"

    def _has_diff(self, value: object, default: object) -> bool:
        if is_dataclass(value):
            return repr(value) != repr(default)
        if isinstance(value, list) and isinstance(default, list):
            if len(value) != len(default):
                return True
            return any(starmap(self._has_diff, zip(value, default, strict=False)))
        if isinstance(value, dict) and isinstance(default, dict):
            if set(value.keys()) != set(default.keys()):
                return True
            return any(self._has_diff(value[k], default[k]) for k in value)
        return value != default

    def _diff_repr(self, value: object, default: object) -> str:
        if is_dataclass(value):
            return repr(value)
        if isinstance(value, list) and isinstance(default, list):
            return f"[{', '.join(_repr(item) for item in value)}]"
        if isinstance(value, dict) and isinstance(default, dict):
            diff_items = []
            for k, v in value.items():
                d = default.get(k)
                if self._has_diff(v, d):
                    diff_items.append(f"{k!r}: {self._diff_repr(v, d)}")
            return f"{{{', '.join(diff_items)}}}"
        return repr(value)

    @classmethod
    def from_hierarchy(cls, configs: list[T]) -> T:
        if len(configs) == 1:
            return configs[0]
        output = cls()
        for option in cls.__slots__:  # type: ignore[attr-defined]
            if option.startswith("_"):
                continue
            default = getattr(output, option)
            if hasattr(default, "__dataclass_fields__"):
                sub_configs = [getattr(config, option) for config in configs]
                merged = type(default).from_hierarchy(sub_configs)
                setattr(output, option, merged)
            else:
                for config in configs:
                    current = getattr(config, option)
                    source_keys = config._source_keys
                    # A config decides an option when its source named it. Configs built in Python
                    # have no source, so any non-default value counts as a decision.
                    decides = option in source_keys if source_keys else current != default
                    if decides:
                        setattr(output, option, current)
                        # Keep the decision visible to later merges and to readers of explicit options
                        output._mark_source_keys((option,))
                        # Configs go from the highest priority to the lowest, so the first decision wins
                        break
        return output  # type: ignore[return-value]


def _repr(item: object) -> str:
    if callable(item) and hasattr(item, "__name__"):
        return f"<function {item.__name__}>"

    return repr(item)

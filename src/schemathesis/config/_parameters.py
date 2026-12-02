from __future__ import annotations

from typing import Any, Literal

from schemathesis.config._dictionaries import (
    BODY_PREFIX,
    ITEMS_LOCATIONS,
    ITEMS_SUFFIX,
    SUPPORTED_LOCATION_PREFIXES,
    DictionaryDefinition,
    ParameterDictionaryBinding,
    is_graphql_binding_key,
    parse_body_path,
    parse_graphql_path,
    require_known_dictionary,
)
from schemathesis.config._env import resolve
from schemathesis.config._error import ConfigError

# OpenAPI parameter locations
ParameterLocation = Literal["path", "query", "header", "cookie", "body"]


def load_parameters(
    data: dict[str, Any], *, dictionaries: dict[str, DictionaryDefinition] | None = None
) -> dict[str, Any]:
    dictionaries = dictionaries or {}
    parameters: dict[str, Any] = {}
    for key, value in data.get("parameters", {}).items():
        if isinstance(value, dict) and "dictionary" in value:
            validate_binding_key(key)
            name: str = value["dictionary"]
            require_known_dictionary(f"Parameter `{key}`", name, dictionaries)
            parameters[key] = ParameterDictionaryBinding(
                dictionary=name, probability=float(value.get("probability", 1.0))
            )
        elif isinstance(value, str):
            parameters[key] = resolve(value)
        else:
            parameters[key] = value
    return parameters


def validate_binding_key(key: str) -> None:
    """Reject a key that can never address a parameter."""
    _validate_dictionary_location_prefix(key)
    if key.startswith(BODY_PREFIX):
        parse_body_path(key)
    elif is_graphql_binding_key(key):
        parse_graphql_path(key)
    elif ITEMS_SUFFIX in key:
        _validate_items_key(key)


def _validate_items_key(key: str) -> None:
    location, _, name = key.partition(".")
    name = name.removesuffix(ITEMS_SUFFIX)
    if location not in ITEMS_LOCATIONS or not key.endswith(ITEMS_SUFFIX) or not name or ITEMS_SUFFIX in name:
        raise ConfigError(
            f"Parameter `{key}` cannot target array items: use `query.<name>[*]`, `header.<name>[*]` or "
            "`cookie.<name>[*]`"
        )


def _validate_dictionary_location_prefix(key: str) -> None:
    if "." not in key:
        return
    prefix, _, rest = key.partition(".")
    if not rest or prefix in SUPPORTED_LOCATION_PREFIXES or is_graphql_binding_key(key):
        return
    allowed = ", ".join(SUPPORTED_LOCATION_PREFIXES)
    raise ConfigError(
        f"Parameter `{key}` uses unknown location prefix `{prefix}` for dictionary binding; allowed: {allowed}"
    )

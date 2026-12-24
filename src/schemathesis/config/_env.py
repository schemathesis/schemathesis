from __future__ import annotations

import os
import re
from typing import Any

from schemathesis.config._error import ConfigError

# `${NAME}` is a placeholder and `$${` is a literal `${`; any other `$` is kept as is.
PLACEHOLDER = re.compile(r"\$(?:(?P<escaped>\$)(?=\{)|\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<invalid>\{))")


def resolve(value: Any) -> Any:
    """Resolve environment variables in `${NAME}` placeholders."""
    if value is None:
        return None
    if not isinstance(value, str):
        return value

    missing: dict[str, None] = {}

    def replace(match: re.Match[str]) -> str:
        if match.group("escaped") is not None:
            return "$"
        if match.group("invalid") is not None:
            raise ConfigError(f"Invalid placeholder in string: `{value}`")
        name = match.group("name")
        if name not in os.environ:
            missing[name] = None
            return ""
        return os.environ[name]

    resolved = PLACEHOLDER.sub(replace, value)
    if missing:
        noun = "variable" if len(missing) == 1 else "variables"
        names = ", ".join(f"`{name}`" for name in missing)
        raise ConfigError(f"Missing environment {noun}: {names}")
    return resolved


def resolve_headers(data: dict[str, Any]) -> dict | None:
    """The `headers` table of a config section with `${NAME}` placeholders resolved; `None` without one."""
    if "headers" not in data:
        return None
    return {resolve(key): resolve(value) for key, value in data["headers"].items()}


def resolve_nested(value: Any) -> Any:
    """Resolve `${NAME}` placeholders in every string inside lists and tables."""
    if isinstance(value, dict):
        return {key: resolve_nested(item) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_nested(item) for item in value]
    return resolve(value)

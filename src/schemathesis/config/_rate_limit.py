from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from schemathesis.config._error import ConfigError
from schemathesis.core import rate_limit
from schemathesis.core.errors import InvalidRateLimit

if TYPE_CHECKING:
    from pyrate_limiter import Limiter


def build_limiter(value: str) -> Limiter:
    try:
        return rate_limit.build_limiter(value)
    except InvalidRateLimit as exc:
        raise ConfigError(str(exc)) from None


def resolve_rate_limit(value: str | None) -> Limiter | Literal["auto"] | None:
    if value is None:
        return None
    return "auto" if value == "auto" else build_limiter(value)

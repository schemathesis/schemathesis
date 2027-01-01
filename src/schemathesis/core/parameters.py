from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeVar
from urllib.parse import parse_qs, quote, quote_plus

T = TypeVar("T")

# Attribute name on `Case` / `APIOperation` holding generated values for a parameter location.
ContainerName: TypeAlias = Literal["path_parameters", "query", "headers", "cookies", "body"]

LOCATION_TO_CONTAINER: dict[str, ContainerName] = {
    "path": "path_parameters",
    "query": "query",
    "header": "headers",
    "cookie": "cookies",
    "body": "body",
}


@dataclass(frozen=True, slots=True)
class SkippedParameter:
    """A parameter left out of an operation because its schema could not be parsed."""

    location: str
    # `None` for an OpenAPI 3 request body, which is unnamed.
    name: str | None
    reference: str
    # Only a required request body can be skipped; every other required parameter is a schema error.
    required: bool = False

    @property
    def label(self) -> str:
        if self.name is None:
            return f"`{self.location}`"
        return f"`{self.location}` parameter `{self.name}`"


class RawQueryString(str):
    """Pre-serialized raw query string chunk."""

    __slots__ = ()


# Holds raw query string payloads for OpenAPI 3.2 `in: querystring`.
RAW_QUERY_STRING_KEY = "x-schemathesis-raw-query-string"


# jsonschema_rs rejects `str` subclasses like these; pass containers through `plain_str_values` first.
class DelimitedValue(str):
    """A parameter value in logical form, with `encoded` holding its pre-encoded wire form.

    Delimiter-joined arrays and objects keep delimiters literal there, so a server can split them.
    """

    encoded: str
    __slots__ = ("encoded",)

    def __new__(cls, logical: str, encoded: str) -> "DelimitedValue":
        instance = super().__new__(cls, logical)
        instance.encoded = encoded
        return instance

    def __getnewargs__(self) -> tuple[str, str]:  # type: ignore[override]
        # `copy` and `pickle` rebuild `str` subclasses from the text alone.
        return str(self), self.encoded


class EncodedPath(str):
    """A fully percent-encoded path parameter value. Re-quoting it is a no-op."""

    __slots__ = ()


def plain_str_values(container: dict[str, Any]) -> dict[str, Any]:
    """Downcast `str` subclasses to plain `str`; jsonschema_rs rejects subclasses."""
    converted = None
    for key, value in container.items():
        if type(value) is not str and isinstance(value, str):
            if converted is None:
                converted = dict(container)
            converted[key] = str(value)
    return converted if converted is not None else container


def _is_pre_encoded(value: object) -> bool:
    if isinstance(value, list):
        return any(isinstance(element, DelimitedValue) for element in value)
    return isinstance(value, DelimitedValue)


def _encoded_element(value: object) -> str:
    return value.encoded if isinstance(value, DelimitedValue) else quote_plus(str(value))


def split_delimited_query(params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Split off pre-encoded values and lists holding them, returning their `key=value` chunk and the rest."""
    raw_parts = [
        f"{quote(str(key), safe='')}={_encoded_element(element)}"
        for key, value in params.items()
        if _is_pre_encoded(value)
        for element in (value if isinstance(value, list) else [value])
    ]
    if not raw_parts:
        return "", params
    rest = {key: value for key, value in params.items() if not _is_pre_encoded(value)}
    return "&".join(raw_parts), rest


QueryParameters = Mapping[str, Any] | Iterable[tuple[str, Any]] | str | bytes


def normalize_params(params: QueryParameters | None) -> Mapping[str, Any] | str | None:
    """Query parameters in any form `requests` accepts, as a mapping or a query string."""
    if isinstance(params, bytes):
        return params.decode()
    if params is None or isinstance(params, (str, Mapping)):
        return params
    normalized: dict[str, list[Any]] = {}
    for name, value in params:
        normalized.setdefault(name, []).extend(value if isinstance(value, (list, tuple)) else [value])
    return normalized


def params_by_name(params: QueryParameters | None) -> Mapping[str, Any]:
    """Query parameters by their decoded names."""
    params = normalize_params(params)
    if isinstance(params, str):
        return parse_qs(params.lstrip("?"), keep_blank_values=True)
    return params or {}


class ValueSource(StrEnum):
    """Who set a value that a request is sent with."""

    DATA_GENERATION_HOOK = "data_generation_hook"
    BEFORE_CALL_HOOK = "before_call_hook"


# `StrEnum` rejects the `None` value of `UNKNOWN`.
class ParameterLocation(str, Enum):  # noqa: UP042
    QUERY = "query"
    HEADER = "header"
    PATH = "path"
    COOKIE = "cookie"
    BODY = "body"
    UNKNOWN = None

    if TYPE_CHECKING:
        container_name: ContainerName
        is_in_header: bool


# Plain instance attributes: hot paths read them faster than through a property.
ParameterLocation.QUERY.container_name = "query"
ParameterLocation.HEADER.container_name = "headers"
ParameterLocation.PATH.container_name = "path_parameters"
ParameterLocation.COOKIE.container_name = "cookies"
ParameterLocation.BODY.container_name = "body"

ParameterLocation.QUERY.is_in_header = False
ParameterLocation.HEADER.is_in_header = True
ParameterLocation.PATH.is_in_header = False
ParameterLocation.COOKIE.is_in_header = True
ParameterLocation.BODY.is_in_header = False
ParameterLocation.UNKNOWN.is_in_header = False

HEADER_LOCATIONS = frozenset([ParameterLocation.HEADER, ParameterLocation.COOKIE])
# Locations of named parameters, without the body.
NAMED_PARAMETER_LOCATIONS = (
    ParameterLocation.PATH,
    ParameterLocation.QUERY,
    ParameterLocation.HEADER,
    ParameterLocation.COOKIE,
)
# Every location where a case holds values.
PARAMETER_LOCATIONS = (*NAMED_PARAMETER_LOCATIONS, ParameterLocation.BODY)
# Locations where an undeclared property reaches the server as extra data.
EXTRA_PROPERTY_LOCATIONS = frozenset(
    [ParameterLocation.QUERY, ParameterLocation.HEADER, ParameterLocation.COOKIE, ParameterLocation.BODY]
)

CONTAINER_TO_LOCATION: dict[ContainerName, ParameterLocation] = {
    "path_parameters": ParameterLocation.PATH,
    "query": ParameterLocation.QUERY,
    "headers": ParameterLocation.HEADER,
    "cookies": ParameterLocation.COOKIE,
    "body": ParameterLocation.BODY,
}


def parameter_key(location: ParameterLocation, name: str) -> tuple[ParameterLocation, str]:
    """Key that is the same for every spelling of one parameter."""
    # Header names are case-insensitive, query and cookie names are not.
    return location, name.lower() if location == ParameterLocation.HEADER else name


def iter_path_parameters(parameters: Mapping[str, T]) -> Iterator[tuple[str, T]]:
    """Yield `(name, value)` for entries keyed `path.<name>` (the OpenAPI link parameter convention)."""
    prefix = f"{ParameterLocation.PATH.value}."
    for key, value in parameters.items():
        if key.startswith(prefix):
            yield key[len(prefix) :], value

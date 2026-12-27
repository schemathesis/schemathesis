import re
from typing import Any, TypeGuard
from urllib.parse import ParseResult, urlparse

from schemathesis.core.errors import InvalidSchema

# Adapted from http.client._is_illegal_header_value
INVALID_HEADER_RE = re.compile(r"\n(?![ \t])|\r(?![ \t\n])")
# RFC 9110 Section 5.5: invalid field value chars are 0x00-0x08, 0x0A-0x1F, 0x7F
_RFC9110_INVALID_HEADER_VALUE_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


def has_invalid_characters(name: str, value: str) -> bool:
    from requests.exceptions import InvalidHeader
    from requests.utils import check_header_validity

    try:
        check_header_validity((name, value))
        return bool(INVALID_HEADER_RE.search(value)) or bool(_RFC9110_INVALID_HEADER_VALUE_RE.search(value))
    except InvalidHeader:
        return True


def has_surrounding_whitespace(value: str) -> bool:
    """Whether the value opens or closes with a whitespace character."""
    return value[:1].strip() != value[:1] or value[-1:].strip() != value[-1:]


def is_latin_1_encodable(value: object) -> TypeGuard[str]:
    if not isinstance(value, str):
        return False
    try:
        value.encode("latin-1")
        return True
    except UnicodeEncodeError:
        return False


def is_sendable_header(name: str, value: object) -> bool:
    """Whether a header can hold `value`: Latin-1 text without control characters or leading spaces."""
    if isinstance(value, dict):
        return all(is_sendable_header(name, item) for entry in value.items() for item in entry)
    if isinstance(value, list):
        return all(is_sendable_header(name, item) for item in value)
    return not isinstance(value, str) or (is_latin_1_encodable(value) and not has_invalid_characters(name, value))


def check_header_name(name: str) -> None:
    from requests.exceptions import InvalidHeader
    from requests.utils import check_header_validity

    if not name:
        raise InvalidSchema("Header name should not be empty")
    if not name.isascii():
        # `urllib3` encodes header names to ASCII
        raise InvalidSchema(f"Header name should be ASCII: {name}")
    try:
        check_header_validity((name, ""))
    except InvalidHeader as exc:
        raise InvalidSchema(str(exc)) from None
    if bool(INVALID_HEADER_RE.search(name)):
        raise InvalidSchema(f"Invalid header name: {name}")


LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_search_lone_surrogate = LONE_SURROGATE_RE.search


def string_or_list_contains_lone_surrogate(item: object) -> TypeGuard[list[Any] | str]:
    if isinstance(item, list):
        return any(isinstance(item_, str) and bool(_search_lone_surrogate(item_)) for item_ in item)
    return isinstance(item, str) and bool(_search_lone_surrogate(item))


def contains_lone_surrogate(value: object) -> bool:
    """Whether any string inside the value, object keys included, has no UTF-8 form."""
    if isinstance(value, str):
        # Strings know whether they are ASCII, which spares most of them the search.
        return not value.isascii() and string_or_list_contains_lone_surrogate(value)
    if isinstance(value, dict):
        return any(contains_lone_surrogate(key) or contains_lone_surrogate(item) for key, item in value.items())
    if isinstance(value, list):
        return any(contains_lone_surrogate(item) for item in value)
    return False


def replace_lone_surrogates(value: object) -> object:
    """The same value with U+FFFD, the Unicode replacement character, for every lone surrogate."""
    if isinstance(value, str):
        return LONE_SURROGATE_RE.sub("\ufffd", value)
    if isinstance(value, dict):
        return {replace_lone_surrogates(key): replace_lone_surrogates(item) for key, item in value.items()}
    if isinstance(value, list):
        return [replace_lone_surrogates(item) for item in value]
    return value


INVALID_BASE_URL_MESSAGE = (
    "The provided base URL is invalid. This URL serves as a prefix for all API endpoints you want to test. "
    "Make sure it is a properly formatted URL."
)


def parse_url(value: str) -> ParseResult:
    parsed = urlparse(value)
    # A port that is not a number from 0 to 65535 raises `ValueError` only when read.
    _ = parsed.port
    return parsed


def validate_base_url(value: str) -> None:
    try:
        netloc = parse_url(value).netloc
    except ValueError as exc:
        raise ValueError(INVALID_BASE_URL_MESSAGE) from exc
    if value and not netloc:
        raise ValueError(INVALID_BASE_URL_MESSAGE)


INVALID_ORIGIN_MESSAGE = (
    "The provided origin is invalid. It must contain only the scheme, host and port, as the path comes "
    "from the schema. Use the base URL option if you want to set the path yourself."
)


def validate_origin(value: str) -> None:
    try:
        parsed = parse_url(value)
    except ValueError as exc:
        raise ValueError(INVALID_ORIGIN_MESSAGE) from exc
    if not parsed.netloc or parsed.path.strip("/") or parsed.query or parsed.fragment:
        raise ValueError(INVALID_ORIGIN_MESSAGE)

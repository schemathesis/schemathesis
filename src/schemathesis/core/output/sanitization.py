from __future__ import annotations

import re
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from functools import lru_cache
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import quote_plus, unquote_plus, urlsplit, urlunsplit

from schemathesis.core.parameters import RAW_QUERY_STRING_KEY
from schemathesis.core.transforms import deepclone

if TYPE_CHECKING:
    from schemathesis.config import SanitizationConfig

# `MutableMapping` covers `CaseInsensitiveDict` without importing `requests`, which deadlocks on writer threads.
MAPPING_TYPES = (dict, MutableMapping)

T = TypeVar("T")


def is_sensitive_key(key: object, keys_to_sanitize: Sequence[str], sensitive_markers: Sequence[str]) -> bool:
    """Whether `key` matches the configured sensitivity rules (exact-in-list or substring marker)."""
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    if lowered in keys_to_sanitize:
        return True
    return any(marker in lowered for marker in sensitive_markers)


def is_sensitive_name(name: object, *, config: SanitizationConfig) -> bool:
    """Whether `config` tells to mask the value under `name`."""
    return is_sensitive_key(name, config.keys_to_sanitize, config.sensitive_markers)


def sanitize_value(item: object, *, config: SanitizationConfig) -> None:
    """Replace sensitive values within `item` with `config.replacement`; recurses into nested dicts/lists."""
    if isinstance(item, MAPPING_TYPES):
        for key in item:
            if is_sensitive_key(key, config.keys_to_sanitize, config.sensitive_markers):
                if isinstance(item[key], list):
                    item[key] = [config.replacement]
                else:
                    item[key] = config.replacement
        for value in item.values():
            if isinstance(value, (dict, list)):
                sanitize_value(value, config=config)
    elif isinstance(item, list):
        for value in item:
            if isinstance(value, (dict, list)):
                sanitize_value(value, config=config)


def sanitize_query(query: object, *, config: SanitizationConfig) -> object:
    """Copy of `query` with the values of sensitive names replaced; a mapping, pairs or a raw string keep their form."""
    if isinstance(query, str):
        return sanitize_query_string(
            query,
            replacement=config.replacement,
            keys_to_sanitize=config.keys_to_sanitize,
            sensitive_markers=config.sensitive_markers,
        )
    if isinstance(query, (list, tuple)):
        return sanitize_pairs(query, config=config)
    output = sanitized_copy(dict(query) if isinstance(query, Mapping) else query, config=config)
    if isinstance(output, dict) and RAW_QUERY_STRING_KEY in output:
        output[RAW_QUERY_STRING_KEY] = sanitize_query(output[RAW_QUERY_STRING_KEY], config=config)
    return output


def sanitize_raw_query(query: object, *, config: SanitizationConfig) -> object:
    """`sanitize_query` for parameters before serialization, where one string can be the whole query."""
    output = sanitize_query(query, config=config)
    if isinstance(output, dict):
        return {
            name: sanitize_query(value, config=config) if isinstance(value, str) else value
            for name, value in output.items()
        }
    return output


def sanitize_pairs(pairs: Sequence[object], *, config: SanitizationConfig) -> Sequence[object]:
    """Copy of name-value `pairs` with the values of sensitive names replaced; order and repeated names are kept."""
    output = [_sanitize_pair(pair, config=config) for pair in pairs]
    return tuple(output) if isinstance(pairs, tuple) else output


def _sanitize_pair(pair: object, *, config: SanitizationConfig) -> object:
    if isinstance(pair, (list, tuple)) and len(pair) == 2 and isinstance(pair[0], str):
        # A pair follows the same rules as an entry of a mapping
        name, value = pair
        value = sanitized_copy({name: value}, config=config)[name]
        return [name, value] if isinstance(pair, list) else (name, value)
    return sanitized_copy(pair, config=config)


def sanitized_copy(value: T, *, config: SanitizationConfig) -> T:
    """Copy of `value` with sensitive values replaced; the original is left as is."""
    output = deepclone(value)
    sanitize_value(output, config=config)
    return output


def sanitize_headers(headers: MutableMapping[str, Any], *, config: SanitizationConfig) -> None:
    """Replace sensitive header values with `config.replacement`; cookie headers keep their non-sensitive cookies."""
    for name, value in headers.items():
        sanitize_cookies = _COOKIE_SANITIZERS.get(name.lower())
        if sanitize_cookies is not None:
            if isinstance(value, list):
                headers[name] = [sanitize_cookies(item, config) for item in value]
            else:
                headers[name] = sanitize_cookies(value, config)
        elif is_sensitive_name(name, config=config):
            headers[name] = [config.replacement] if isinstance(value, list) else config.replacement


def sanitize_header(name: str, value: str, *, config: SanitizationConfig) -> str:
    """`value` of the `name` header with sensitive data replaced by `config.replacement`."""
    sanitize_cookies = _COOKIE_SANITIZERS.get(name.lower())
    if sanitize_cookies is not None:
        return sanitize_cookies(value, config)
    if is_sensitive_name(name, config=config):
        return config.replacement
    return value


def _sanitize_cookie_header(value: object, config: SanitizationConfig) -> str:
    """Mask sensitive cookies of a `Cookie` header; a value that is not `name=value` pairs is masked whole."""
    if not isinstance(value, str):
        return config.replacement
    pairs = value.split(";")
    for index, pair in enumerate(pairs):
        name, separator, _ = pair.partition("=")
        if not separator:
            # Empty segments, e.g. after a trailing `;`, hold no value
            if pair.strip():
                return config.replacement
        elif is_sensitive_name(name.strip(), config=config):
            pairs[index] = f"{name}={config.replacement}"
    return ";".join(pairs)


# The comma of an `Expires` date, e.g. `Expires=Wed, 21 Oct 2026 07:28:00 GMT`
_EXPIRES_WEEKDAY = re.compile(r"expires\s*=\s*[a-z]+,", re.IGNORECASE)


def _sanitize_set_cookie_header(value: object, config: SanitizationConfig) -> str:
    """Mask a sensitive cookie of a `Set-Cookie` header and keep its attributes."""
    # Any other comma may join several `Set-Cookie` headers into one value
    if not isinstance(value, str) or "," in _EXPIRES_WEEKDAY.sub("", value):
        return config.replacement
    cookie, attributes_separator, attributes = value.partition(";")
    name, separator, _ = cookie.partition("=")
    if not separator:
        return config.replacement
    if is_sensitive_name(name.strip(), config=config):
        return f"{name}={config.replacement}{attributes_separator}{attributes}"
    return value


# Headers containing cookies are masked per cookie name, whatever the configured keys say about the header name
_COOKIE_SANITIZERS: dict[str, Callable[[object, SanitizationConfig], str]] = {
    "cookie": _sanitize_cookie_header,
    "set-cookie": _sanitize_set_cookie_header,
}


def sanitize_url(url: str, *, config: SanitizationConfig) -> str:
    """Mask credentials in the authority and values of sensitive query parameters."""
    return _sanitize_url_cached(
        url,
        config.replacement,
        config.keys_to_sanitize,
        config.sensitive_markers,
    )


def url_for_output(url: str, *, config: SanitizationConfig) -> str:
    """`url` as reports show it: masked unless sanitization is disabled."""
    return sanitize_url(url, config=config) if config.enabled else url


def headers_for_output(headers: dict[str, T], *, config: SanitizationConfig) -> dict[str, T]:
    """`headers` as reports show them: a masked copy unless sanitization is disabled."""
    if not config.enabled:
        return headers
    output = dict(headers)
    sanitize_headers(output, config=config)
    return output


# Quotes and angle brackets usually delimit a URL quoted in a message.
_URL_IN_TEXT = re.compile(r"https?://[^\s'\"<>]+")


def sanitize_text(text: str, *, config: SanitizationConfig) -> str:
    """Mask credentials in URLs within `text`."""
    return _URL_IN_TEXT.sub(lambda match: sanitize_url(match.group(), config=config), text)


def sanitized(url: str | None, sanitization_config: SanitizationConfig) -> str | None:
    # The schema location may be a file path; only URLs can contain credentials.
    if url is None or not sanitization_config.enabled or not url.startswith(("http://", "https://")):
        return url
    return sanitize_url(url, config=sanitization_config)


@lru_cache(maxsize=512)
def _sanitize_url_cached(
    url: str,
    replacement: str,
    keys_to_sanitize: tuple[str, ...],
    sensitive_markers: tuple[str, ...],
) -> str:
    parsed = urlsplit(url)

    netloc_parts = parsed.netloc.split("@")
    if len(netloc_parts) > 1:
        netloc = f"{replacement}@{netloc_parts[-1]}"
    else:
        netloc = parsed.netloc

    sanitized_query = sanitize_query_string(
        parsed.query, replacement=replacement, keys_to_sanitize=keys_to_sanitize, sensitive_markers=sensitive_markers
    )

    sanitized_url_parts = parsed._replace(netloc=netloc, query=sanitized_query)
    return urlunsplit(sanitized_url_parts)


def sanitize_query_string(
    query: str, *, replacement: str, keys_to_sanitize: Sequence[str], sensitive_markers: Sequence[str]
) -> str:
    """Mask values of sensitive query keys; every other pair stays byte-for-byte as sent."""
    pairs = query.split("&")
    for index, pair in enumerate(pairs):
        key, separator, _ = pair.partition("=")
        # A bare key has no value to mask
        if separator and is_sensitive_key(
            unquote_plus(key), keys_to_sanitize=keys_to_sanitize, sensitive_markers=sensitive_markers
        ):
            pairs[index] = f"{key}={quote_plus(replacement)}"
    return "&".join(pairs)

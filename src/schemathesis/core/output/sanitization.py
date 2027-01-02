from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from functools import lru_cache
from http.cookies import SimpleCookie
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import quote, quote_plus, unquote, unquote_plus, urlsplit, urlunsplit

from schemathesis.core.parameters import RAW_QUERY_STRING_KEY
from schemathesis.core.transforms import deepclone
from schemathesis.core.transport import split_cookie_pairs

if TYPE_CHECKING:
    from schemathesis.config import SanitizationConfig

JSON_CONTAINER_START = ("{", "[")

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
    _mask_value(
        item,
        replacement=config.replacement,
        keys_to_sanitize=config.keys_to_sanitize,
        sensitive_markers=config.sensitive_markers,
    )


def _mask_value(
    item: object, *, replacement: str, keys_to_sanitize: Sequence[str], sensitive_markers: Sequence[str]
) -> bool:
    """Mask sensitive values within `item` in place; return whether there were any."""
    masked = False
    if isinstance(item, MAPPING_TYPES):
        for key in item:
            if is_sensitive_key(key, keys_to_sanitize, sensitive_markers):
                item[key] = [replacement] if isinstance(item[key], list) else replacement
                masked = True
        nested = list(item.values())
    elif isinstance(item, list):
        nested = item
    else:
        return False
    for value in nested:
        if isinstance(value, (dict, list)):
            masked |= _mask_value(
                value,
                replacement=replacement,
                keys_to_sanitize=keys_to_sanitize,
                sensitive_markers=sensitive_markers,
            )
    return masked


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
        return _sanitize_json_values(sanitize_pairs(query, config=config), config=config)
    output = sanitized_copy(dict(query) if isinstance(query, Mapping) else query, config=config)
    if isinstance(output, dict):
        for name, value in output.items():
            output[name] = (
                sanitize_query(value, config=config)
                if name == RAW_QUERY_STRING_KEY
                else _sanitize_json_values(value, config=config)
            )
    return output


def _sanitize_json_values(value: object, *, config: SanitizationConfig) -> object:
    """Copy of `value` with sensitive data masked in every JSON text it holds at any depth."""
    if isinstance(value, dict):
        return {name: _sanitize_json_values(item, config=config) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        items = [_sanitize_json_values(item, config=config) for item in value]
        return tuple(items) if isinstance(value, tuple) else items
    if isinstance(value, str):
        return _sanitize_json_text(
            value,
            replacement=config.replacement,
            keys_to_sanitize=config.keys_to_sanitize,
            sensitive_markers=config.sensitive_markers,
        )
    return value


def sanitize_raw_query(query: object, *, config: SanitizationConfig) -> object:
    """`sanitize_query` for parameters before serialization, where one string can be the whole query."""
    output = sanitize_query(query, config=config)
    if isinstance(output, dict):
        return {
            # `sanitize_query` masks JSON text itself
            name: sanitize_query(value, config=config)
            if isinstance(value, str) and not value.startswith(JSON_CONTAINER_START)
            else value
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
    """Mask sensitive data in header values in place; cookie headers keep their non-sensitive cookies."""
    for name, value in headers.items():
        sanitize_cookie_header = _COOKIE_SANITIZERS.get(name.lower())
        if sanitize_cookie_header is not None:
            if isinstance(value, list):
                headers[name] = [sanitize_cookie_header(item, config) for item in value]
            else:
                headers[name] = sanitize_cookie_header(value, config)
        elif is_sensitive_name(name, config=config):
            headers[name] = [config.replacement] if isinstance(value, list) else config.replacement
        else:
            # Before serialization, a value may be an object or an array
            headers[name] = _sanitize_json_values(sanitized_copy(value, config=config), config=config)


def sanitize_header(name: str, value: str, *, config: SanitizationConfig) -> str:
    """`value` of the `name` header with sensitive data replaced by `config.replacement`."""
    sanitize_cookie_header = _COOKIE_SANITIZERS.get(name.lower())
    if sanitize_cookie_header is not None:
        return sanitize_cookie_header(value, config)
    if is_sensitive_name(name, config=config):
        return config.replacement
    return _sanitize_json_text(
        value,
        replacement=config.replacement,
        keys_to_sanitize=config.keys_to_sanitize,
        sensitive_markers=config.sensitive_markers,
    )


def sanitize_cookies(cookies: dict[str, Any], *, config: SanitizationConfig) -> dict[str, Any]:
    """Copy of `cookies` with sensitive data masked."""
    return {
        name: _sanitize_cookie_value(value, config=config)
        if isinstance(value, str)
        else _sanitize_json_values(value, config=config)
        for name, value in sanitized_copy(cookies, config=config).items()
    }


def _sanitize_cookie_value(value: str, *, config: SanitizationConfig) -> str:
    """Mask sensitive data in a cookie that is JSON text: as is, percent-encoded or in a quoted string."""
    replacement, keys, markers = config.replacement, config.keys_to_sanitize, config.sensitive_markers
    masked = _sanitize_json_text(value, replacement=replacement, keys_to_sanitize=keys, sensitive_markers=markers)
    if masked != value:
        return masked
    text = unquote(SimpleCookie().value_decode(value)[0])
    masked = _sanitize_json_text(text, replacement=replacement, keys_to_sanitize=keys, sensitive_markers=markers)
    return value if masked == text else quote(masked, safe="", errors="surrogatepass")


def _sanitize_cookie_header(value: object, config: SanitizationConfig) -> str:
    """Mask sensitive cookies of a `Cookie` header; a value that is not `name=value` pairs is masked whole."""
    if not isinstance(value, str):
        return config.replacement
    pairs = split_cookie_pairs(value)
    for index, (name, separator, cookie_value) in enumerate(pairs):
        if not separator:
            # Empty segments, e.g. after a trailing `;`, hold no value
            if name.strip():
                return config.replacement
        elif is_sensitive_name(name.strip(), config=config):
            pairs[index] = (name, separator, config.replacement)
        else:
            pairs[index] = (name, separator, _sanitize_cookie_value(cookie_value, config=config))
    return ";".join("".join(pair) for pair in pairs)


# The comma of an `Expires` date, e.g. `Expires=Wed, 21 Oct 2026 07:28:00 GMT`
_EXPIRES_WEEKDAY = re.compile(r"expires\s*=\s*[a-z]+,", re.IGNORECASE)


def _sanitize_set_cookie_header(value: object, config: SanitizationConfig) -> str:
    """Mask a sensitive cookie of a `Set-Cookie` header and keep its attributes."""
    # Any other comma may join several `Set-Cookie` headers into one value
    if not isinstance(value, str) or "," in _EXPIRES_WEEKDAY.sub("", value):
        return config.replacement
    cookie, attributes_separator, attributes = value.partition(";")
    name, separator, cookie_value = cookie.partition("=")
    if not separator:
        return config.replacement
    if is_sensitive_name(name.strip(), config=config):
        cookie_value = config.replacement
    else:
        cookie_value = _sanitize_cookie_value(cookie_value, config=config)
    return f"{name}={cookie_value}{attributes_separator}{attributes}"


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


def url_or_path_for_output(url: str | None, config: SanitizationConfig) -> str | None:
    # The schema location may be a file path; only URLs can contain credentials.
    if url is None or not config.enabled or not url.startswith(("http://", "https://")):
        return url
    return sanitize_url(url, config=config)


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
        key, separator, value = pair.partition("=")
        if separator and is_sensitive_key(
            unquote_plus(key), keys_to_sanitize=keys_to_sanitize, sensitive_markers=sensitive_markers
        ):
            pairs[index] = f"{key}={quote_plus(replacement)}"
            continue
        # JSON is sent as a parameter value or as the whole query
        text = unquote_plus(value if separator else key)
        masked = _sanitize_json_text(
            text, replacement=replacement, keys_to_sanitize=keys_to_sanitize, sensitive_markers=sensitive_markers
        )
        if masked != text:
            # Lone surrogates are valid in JSON
            encoded = quote(masked, safe="", errors="surrogatepass")
            pairs[index] = f"{key}={encoded}" if separator else encoded
    return "&".join(pairs)


def _sanitize_json_text(
    text: str, *, replacement: str, keys_to_sanitize: Sequence[str], sensitive_markers: Sequence[str]
) -> str:
    """Mask sensitive values in a JSON object or array; anything else is returned as is."""
    if not text.startswith(JSON_CONTAINER_START):
        return text
    try:
        value = json.loads(text)
        if _mask_value(
            value, replacement=replacement, keys_to_sanitize=keys_to_sanitize, sensitive_markers=sensitive_markers
        ):
            return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    except (ValueError, RecursionError):
        pass
    return text

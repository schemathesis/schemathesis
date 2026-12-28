"""Choice of the values a request is sent with when several sources set them."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from schemathesis.auths import replaceable_login_cookies
from schemathesis.transport.prepare import (
    get_header_cookies,
    get_removed_cookies,
    get_removed_headers,
    get_session_headers,
    get_session_params,
    merge_params,
    prepare_cookies,
    prepare_headers,
    prepare_query,
    serialize_cookies,
)

if TYPE_CHECKING:
    import requests
    from requests.structures import CaseInsensitiveDict

    from schemathesis.generation.case import Case


@dataclass(slots=True)
class RequestValues:
    """Values to send one request with."""

    headers: CaseInsensitiveDict
    # The ones among `headers` that come from the session or the caller.
    added_headers: Mapping[str, object] | None
    # Names a negative case leaves out. They are not sent even if the body encoder sets them.
    left_out_headers: list[str]
    # Cookies of the case, of a `Cookie` header and of the caller. The client adds its own ones to them.
    cookies: dict[str, Any]
    # Names a negative case leaves out.
    left_out_cookies: list[str]
    # Names in `cookies` with a generated login, which a login kept in the client replaces.
    generated_logins: list[str]
    # Whether the cookies of a `Cookie` header are in `cookies`, so the header itself is not sent.
    is_cookie_header_split: bool
    # A query string if some values have to be sent exactly as they are written.
    query: Mapping[str, Any] | str | None

    @property
    def hidden_cookies(self) -> set[str]:
        """Names of the cookies that the client does not send, even if it has them."""
        return {*self.cookies, *self.left_out_cookies}


def choose_request_values(
    case: Case,
    *,
    session: requests.Session | None = None,
    headers: Mapping[str, object] | None = None,
    params: Mapping[str, Any] | str | None = None,
    cookies: Mapping[str, Any] | None = None,
) -> RequestValues:
    """Values to send `case` with, given the `session` it goes through and what the caller passes."""
    from requests.structures import CaseInsensitiveDict

    added_headers = headers
    if session is not None and session.headers:
        added_headers = CaseInsensitiveDict(get_session_headers(case, session))
        added_headers.update(headers or {})

    header_cookies = get_header_cookies(case, added_headers)
    chosen_cookies = {**(header_cookies or {}), **(cookies or {})}
    generated_logins = [name for name in replaceable_login_cookies(case) if name not in chosen_cookies]
    request_cookies = {**(serialize_cookies(case) or {}), **chosen_cookies}
    if session is not None:
        for name in generated_logins:
            if name in session.cookies:
                request_cookies.pop(name, None)
    return RequestValues(
        headers=prepare_headers(case, added_headers),
        added_headers=added_headers,
        left_out_headers=get_removed_headers(case),
        cookies=prepare_cookies(request_cookies),
        left_out_cookies=get_removed_cookies(case),
        generated_logins=generated_logins,
        is_cookie_header_split=header_cookies is not None,
        query=_choose_query(case, session, params),
    )


def _choose_query(
    case: Case, session: requests.Session | None, passed: Mapping[str, Any] | str | None
) -> Mapping[str, Any] | str | None:
    query = prepare_query(case)
    if passed or isinstance(passed, str):
        query = merge_params(query, passed)
    if session is None or not isinstance(session.params, Mapping):
        return query
    if not query:
        query = {}
    # As in `requests`, a query string or pairs set by a hook replace the parameters of the session.
    if not isinstance(query, Mapping):
        return query
    return {**get_session_params(case, session.params), **query}

"""Choice of the values a request is sent with when several sources set them."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from schemathesis.transport.prepare import get_removed_headers, get_session_headers, prepare_headers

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


def choose_request_values(
    case: Case, *, session: requests.Session | None = None, headers: Mapping[str, object] | None = None
) -> RequestValues:
    """Values to send `case` with, given the `session` it goes through and the `headers` passed by the caller."""
    from requests.structures import CaseInsensitiveDict

    added_headers = headers
    if session is not None and session.headers:
        added_headers = CaseInsensitiveDict(get_session_headers(case, session))
        added_headers.update(headers or {})
    return RequestValues(
        headers=prepare_headers(case, added_headers),
        added_headers=added_headers,
        left_out_headers=get_removed_headers(case),
    )

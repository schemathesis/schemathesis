"""Whether SOAP services refuse calls without credentials."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING

from schemathesis.auths import apply_configured_auth
from schemathesis.checks import SentRequest
from schemathesis.core import NotSet
from schemathesis.core.failures import AuthScenario, IgnoredAuth
from schemathesis.core.output.sanitization import is_sensitive_name
from schemathesis.core.transforms import split_body_path
from schemathesis.core.transport import AUTH_REJECTION_STATUSES, CallOutcome
from schemathesis.generation.body_overrides import configured_body_values
from schemathesis.specs.soap.converter import HEADERS_KEY
from schemathesis.specs.soap.responses import SoapMessage, read_message
from schemathesis.transport.prepare import body_with_credentials, replaces_body

if TYPE_CHECKING:
    from schemathesis.checks import CheckContext
    from schemathesis.core.jsonschema.types import JsonValue
    from schemathesis.core.transport import Response
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation

# HTTP headers a service needs to read the message.
_MESSAGE_HEADERS = frozenset({"soapaction", "content-type"})
# Transport arguments that can carry credentials, besides the ones replaced below.
_CREDENTIAL_ARGUMENTS = frozenset({"session", "headers", "cookies", "params"})
_LOCK = threading.Lock()


def check_credentials_are_required(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    """Raise a failure if the service accepts the call without credentials; `True` if there is no verdict.

    Calls can change data, so a run makes one without credentials per operation.
    """
    label = case.operation.label
    asked = ctx.auth_enforced_operations
    if (
        (asked is not None and label in asked)
        or not _is_accepted(case, response)
        or not _has_credentials(ctx, response, case)
    ):
        return True
    call = _without_credentials(ctx, case)
    if call is None or not _claim(label, asked):
        return True
    answer = _send(ctx, case, call)
    # Credentials in the URL or in `.netrc` are sent with every request.
    if answer is None or "Authorization" in answer.request.headers:
        return True
    if not _is_accepted(call, answer):
        return None if _is_refused(call, answer) else True
    if _content(answer) != _content(response):
        return True
    if asked is not None and ctx.internals.recorder is None:
        # Outside a run, the service may change before the next call.
        asked.discard(label)
    raise IgnoredAuth(
        operation=label,
        message=f"Expected a fault, 401 or 403 without credentials, got a regular response for `{label}`",
        scenario=AuthScenario.NO_AUTH,
        case_id=call.id,
    )


def _claim(label: str, asked: set[str] | None) -> bool:
    """Whether this thread is the one to call the operation without credentials."""
    if asked is None:
        return True
    with _LOCK:
        is_first = label not in asked
        asked.add(label)
    return is_first


def _is_accepted(case: Case, response: Response) -> bool:
    # A successful status alone may belong to a sign-in page.
    message = read_message(response)
    return (
        isinstance(message, SoapMessage)
        and message.fault is None
        and case.operation.schema.classify_call_outcome(case, response) is CallOutcome.ACCEPTED
    )


def _is_refused(case: Case, response: Response) -> bool:
    message = read_message(response)
    return (
        response.status_code in AUTH_REJECTION_STATUSES
        or (isinstance(message, SoapMessage) and message.fault is not None)
        or case.operation.schema.classify_call_outcome(case, response) is CallOutcome.REJECTED
    )


def _content(response: Response) -> set[tuple[str, str | None]]:
    """What shows that a service reports an error in a regular response: its elements and their words.

    Values with digits, such as identifiers and dates, differ between any two calls. Zero often stands for success.
    """
    message = read_message(response)
    assert isinstance(message, SoapMessage)
    return {
        (element.tag, None if text != "0" and any(character.isdigit() for character in text) else text)
        for payload in message.payloads
        for element in payload.iter()
        for text in [(element.text or "").strip()]
    }


def _has_credentials(ctx: CheckContext, response: Response, case: Case) -> bool:
    """Whether the request had values known to be credentials: other headers and SOAP headers can be anything."""
    return (
        "Authorization" in response.request.headers
        or case._has_explicit_auth
        or response._explicit_auth
        or bool(body_with_credentials(case, ctx.internals.transport_kwargs or {}))
    )


def _without_credentials(ctx: CheckContext, case: Case) -> Case | None:
    """Copy of `case` with nothing but its message, or `None` if the message itself may have credentials."""
    body = case.body
    if (
        isinstance(body, bytes)
        or replaces_body(ctx.internals.transport_kwargs or {})
        or _has_configured_secret(case.operation)
    ):
        return None
    if case._has_explicit_auth and not isinstance(body, NotSet):
        try:
            body = _without_values_of_auth(case, body)
        except Exception:
            # Auth providers may depend on what the message has.
            return None
    if isinstance(body, Mapping):
        body = {key: value for key, value in body.items() if key != HEADERS_KEY}
    headers = case.headers.copy()
    for name in list(headers):
        if name.lower() not in _MESSAGE_HEADERS:
            del headers[name]
    call = case.derive(headers=headers, query={}, cookies={})
    call.body = body
    return call


def _has_configured_secret(operation: APIOperation) -> bool:
    """Whether the config sets a value of the message named like a credential, e.g. the password of a login call."""
    sanitization = operation.schema.config.output.sanitization
    for path, _ in configured_body_values(operation):
        segments = split_body_path(path)
        if segments[0] != HEADERS_KEY and any(is_sensitive_name(name, config=sanitization) for name in segments):
            return True
    return False


def _without_values_of_auth(case: Case, body: JsonValue) -> JsonValue:
    """`body` of the `case` without the values that the configured auth sets in it."""
    trial = case.derive()
    trial._auth_storage = case._auth_storage
    # The same members without their values show which ones the auth sets.
    blank = _blank(body)
    trial.body = _blank(body)
    apply_configured_auth(trial)
    return _without_changed({"body": body}, {"body": blank}, {"body": trial.body}).get("body", {})


def _blank(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return {key: _blank(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_blank(item) for item in value]
    return ""


def _without_changed(
    value: Mapping[str, JsonValue], before: Mapping[str, object], after: Mapping[str, object]
) -> dict[str, JsonValue]:
    """`value` without the members that differ between `before` and `after`."""
    kept: dict[str, JsonValue] = {}
    for key, item in value.items():
        earlier, later = before[key], after.get(key)
        if earlier == later:
            kept[key] = item
        elif isinstance(item, dict) and isinstance(earlier, dict) and isinstance(later, dict):
            kept[key] = _without_changed(item, earlier, later)
    return kept


def _send(ctx: CheckContext, case: Case, call: Case) -> Response | None:
    """The answer to `call`, or `None` if the connection failed."""
    import requests

    from schemathesis.transport.requests import SameHostRedirectsSession

    kwargs = {
        name: value
        for name, value in (ctx.internals.transport_kwargs or {}).items()
        if name not in _CREDENTIAL_ARGUMENTS
    }
    with SameHostRedirectsSession() as session:
        session.headers = {}
        try:
            response = ctx.internals.send_probe(case, call, {**kwargs, "session": session, "auth": None, "cert": None})
        except requests.RequestException as exc:
            if ctx.internals.recorder is not None and isinstance(exc.request, requests.PreparedRequest):
                ctx.internals.recorder.record_request(case_id=call.id, request=exc.request)
            return None
    ctx.internals.sent.append(SentRequest(case=call, response=response, label="without credentials"))
    return response

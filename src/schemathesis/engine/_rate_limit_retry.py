from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, TypeAlias

import requests
from requests.exceptions import ChunkedEncodingError

from schemathesis.auths import reauth_and_replay
from schemathesis.core.failures import Failure, FailureGroup
from schemathesis.core.rate_limit import (
    RATE_LIMIT_AUTO_MAX_RETRIES,
    RATE_LIMIT_AUTO_REPORT_THRESHOLD,
    parse_retry_after,
)
from schemathesis.core.transport import DEFAULT_RESPONSE_TIMEOUT, StatusClass
from schemathesis.engine import events
from schemathesis.engine._validate import validate_response
from schemathesis.engine.control import BudgetExpired
from schemathesis.engine.outage import ServerStatus

if TYPE_CHECKING:
    from schemathesis.checks import CheckContext
    from schemathesis.core.transport import Response
    from schemathesis.engine.context import EngineContext, TransportKwargs
    from schemathesis.engine.control import ExecutionControl
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.generation.case import Case


# Failures `send_tracked` raises when the request got no response.
TransportError: TypeAlias = requests.ConnectionError | ChunkedEncodingError | requests.Timeout
TRANSPORT_ERRORS = (requests.ConnectionError, ChunkedEncodingError, requests.Timeout)


def _get_retry_after(response: Response) -> str:
    value = response.headers.get("retry-after") or response.headers.get("Retry-After")
    if isinstance(value, list):
        return value[0] if value else ""
    return value or ""


def _call_with_retry(
    *,
    call_fn: Callable[[], Response],
    control: ExecutionControl,
    auto_mode: bool,
    on_delay: Callable[[float, int], None],
    classify_status: Callable[[int], StatusClass],
) -> tuple[list[Response], Response]:
    """Call the API, retrying rate-limited responses that include Retry-After.

    Returns the rate-limited responses received before the final one, and the final one. A rate-limited response is
    the final one if the run ends before its Retry-After does.
    """
    retries_left = RATE_LIMIT_AUTO_MAX_RETRIES
    rate_limited: list[Response] = []

    while True:
        response = call_fn()
        if auto_mode and retries_left > 0 and classify_status(response.status_code) is StatusClass.RATE_LIMITED:
            delay = parse_retry_after(_get_retry_after(response))
            if delay is not None:
                remaining = control.remaining_time
                if remaining is not None and remaining <= delay:
                    # Wait anyway: other requests would most likely be refused too.
                    time.sleep(remaining)
                    break
                rate_limited.append(response)
                retries_left -= 1
                if delay >= RATE_LIMIT_AUTO_REPORT_THRESHOLD:
                    on_delay(delay, retries_left)
                time.sleep(delay)
                continue
        break

    return rate_limited, response


def _limit_timeout_to_remaining_time(
    ctx: EngineContext, transport_kwargs: TransportKwargs
) -> tuple[TransportKwargs, bool]:
    """Shorten the request timeout to the time the run has left; also tells whether it was shortened."""
    remaining = ctx.control.remaining_time
    # A budget spent before the first request still lets it through, under the usual timeout.
    if remaining is None or remaining <= 0:
        return transport_kwargs, False
    timeout = transport_kwargs.get("timeout", DEFAULT_RESPONSE_TIMEOUT)
    if timeout is not None and timeout <= remaining:
        return transport_kwargs, False
    return {**transport_kwargs, "timeout": remaining}, True


def send_tracked(
    ctx: EngineContext,
    case: Case,
    *,
    recorder: ScenarioRecorder,
    transport_kwargs: TransportKwargs,
    emit: Callable[[events.EngineEvent], None],
    send: Callable[[TransportKwargs], Response] | None = None,
    after_response: Callable[[Response], None] | None = None,
) -> tuple[list[Response], Response]:
    """Send a request the outage tracker remembers, waiting out rate limits when configured.

    Expired auth is replayed; `after_response` sees every attempt that got a response, each retried 429 included.
    A request still waiting when the time budget runs out raises `BudgetExpired`.
    A request without a response stays in the recorder only if that says something about its operation.
    """
    call = send or (lambda kwargs: case.call(**kwargs))

    def call_fn() -> Response:
        while True:
            kwargs, is_shortened = _limit_timeout_to_remaining_time(ctx, transport_kwargs)
            try:
                response = ctx.server.track(case, lambda: call(kwargs), transport_kwargs=kwargs)  # noqa: B023
                break
            except requests.Timeout:
                if is_shortened:
                    # The clock may still show a few milliseconds left; every later check must agree the run is over.
                    ctx.control.spend_time_budget()
                    raise BudgetExpired from None
                raise
            except requests.ConnectionError as exc:
                # Another request crashed the server, so this one is sent again once the server is back.
                if ctx.check_server_status(exc) is ServerStatus.RESTARTED and ctx.server.is_after_outage(exc):
                    continue
                raise
        if after_response is not None:
            after_response(response)
        return response

    def on_delay(delay: float, retries_left: int) -> None:
        emit(events.RateLimitRetry(operation=case.operation.label, delay=delay, retries_left=retries_left))

    auto_mode = ctx.config.rate_limit_for(operation=case.operation) == "auto"
    classify_status = case.operation.schema.classify_status

    def replay() -> Response:
        retried, replayed = _call_with_retry(
            call_fn=call_fn,
            control=ctx.control,
            auto_mode=auto_mode,
            on_delay=on_delay,
            classify_status=classify_status,
        )
        rate_limited.extend(retried)
        return replayed

    try:
        rate_limited, response = _call_with_retry(
            call_fn=call_fn,
            control=ctx.control,
            auto_mode=auto_mode,
            on_delay=on_delay,
            classify_status=classify_status,
        )
        # Replay before validation so checks see the recovered response, not the stale-token one.
        return rate_limited, reauth_and_replay(case, response, ctx.reauth, replay)
    except BudgetExpired:
        # Cut off by the time limit, the request says nothing about the operation.
        recorder.forget_case(case_id=case.id)
        raise
    except TRANSPORT_ERRORS as exc:
        _record_failed_request(ctx, case, exc, recorder=recorder)
        raise


def _record_failed_request(
    ctx: EngineContext, case: Case, error: TransportError, *, recorder: ScenarioRecorder
) -> None:
    if ctx.check_server_status(error) is ServerStatus.RESPONDING or not ctx.server.is_after_outage(error):
        recorder.record_network_error(case_id=case.id, error=error, suspect=ctx.server.find_suspect(error))
    # Another request took the server down. An earlier attempt may have got a response, such as a 429.
    elif recorder.find_response(case_id=case.id) is None:
        recorder.forget_case(case_id=case.id)


def validate_with_rate_limited(
    rate_limited: list[Response],
    final: Response,
    validate_fn: Callable[[Response], None],
    recorder: ScenarioRecorder,
    case_id: str,
) -> Response:
    """Validate every 429 received before the final response, then the final one.

    The first failing 429 becomes the case's response, so reports show the response a failure came from.
    """
    pending_failures: list[Failure] = []
    failing: Response | None = None
    for response in rate_limited:
        try:
            validate_fn(response)
        except FailureGroup as exc:
            pending_failures.extend(f for f in exc.exceptions if isinstance(f, Failure))
            if failing is None:
                failing = response

    try:
        validate_fn(final)
    except FailureGroup as exc:
        if failing is not None:
            recorder.record_response(case_id=case_id, response=failing)
            final_failures = [f for f in exc.exceptions if isinstance(f, Failure)]
            raise FailureGroup(pending_failures + final_failures) from None
        raise

    if failing is not None:
        recorder.record_response(case_id=case_id, response=failing)
        raise FailureGroup(pending_failures)
    return final


def validate_case(
    ctx: EngineContext,
    recorder: ScenarioRecorder,
    *,
    case: Case,
    check_ctx: CheckContext,
    rate_limited: list[Response],
    response: Response,
    continue_on_failure: bool,
) -> None:
    """Check the case's final response and every 429 it waited out before it."""
    validate_with_rate_limited(
        rate_limited,
        response,
        lambda current: validate_response(
            case=case,
            ctx=check_ctx,
            response=current,
            continue_on_failure=continue_on_failure,
            recorder=recorder,
            baseline=ctx.config.load_baseline(),
        ),
        recorder,
        case.id,
    )

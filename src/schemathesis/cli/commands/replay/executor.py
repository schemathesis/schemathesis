from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from enum import Enum
from itertools import chain
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, unquote_plus, urljoin, urlsplit

from schemathesis.core import NOT_SET, SpecificationKind
from schemathesis.core.curl import get_excluded_headers
from schemathesis.core.errors import get_request_error_extras
from schemathesis.core.failures import Failure, FailureGroup, LabeledResponse, labeled_command
from schemathesis.core.media_types import is_json, is_multipart
from schemathesis.core.output.sanitization import is_sensitive_name, sanitized_copy
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.timing import Instant
from schemathesis.core.transforms import UNRESOLVABLE, iter_decoded_pointer_segments
from schemathesis.core.transport import (
    SERVER_GONE_ATTRIBUTE,
    CallOutcome,
    Response,
    StatusClass,
    find_header,
    status_label,
)
from schemathesis.engine import Status
from schemathesis.reporting.crashes import NETWORK_ERROR, CrashCheck, CrashFile, CrashLink, CrashStep

if TYPE_CHECKING:
    from collections.abc import Iterable

    import requests

    from schemathesis.checks import CheckContext, CheckFunction
    from schemathesis.config import ProjectConfig, SanitizationConfig
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.generation.case import Case
    from schemathesis.generation.stateful.state_machine import StepOutput
    from schemathesis.schemas import APIOperation, BaseSchema
    from schemathesis.wfc.escalation import EscalatingAuthProvider


class ReplayStatus(Enum):
    FIXED = "fixed"
    FAILED = "failed"
    FLAKY = "flaky"
    ERRORED = "errored"


# A single passing replay does not prove a fix; an intermittent failure needs more attempts to show itself.
MAX_REPLAY_ATTEMPTS = 3

# Last path segment of the pages APIs send unauthenticated requests to.
SIGN_IN_SEGMENT_RE = re.compile(r"(?:log|sign)[_-]?in|sso|auth|authenticate|authorize", re.IGNORECASE)


@dataclass(slots=True)
class LinkedValue:
    """A value a step's link re-extracted from its parent's live response."""

    location: str
    name: str
    # `NOT_SET` when the recorded request had no value there.
    recorded: object
    # `UNRESOLVABLE` when the live response lacks it, so the recorded value was sent instead.
    fresh: object
    # JSON Pointers into the parent's response body the link extracts the value from.
    pointers: list[str] = field(default_factory=list)


@dataclass(slots=True)
class StepOutcome:
    status_code: int
    body: str
    # The command reproducing the request this replay sent for the step.
    curl: str = ""
    links: list[LinkedValue] = field(default_factory=list)


@dataclass(slots=True)
class RejectedStep:
    """A replayed step the API rejected for authentication though the recorded request was accepted."""

    number: int
    status: str
    recorded_status: str


@dataclass(slots=True)
class CheckOutcome:
    name: str
    status: ReplayStatus
    note: str = ""


@dataclass(slots=True)
class ReplayOutcome:
    status: ReplayStatus
    duration_ms: int = 0
    error_message: str = ""
    step_outcomes: list[StepOutcome] = field(default_factory=list)
    check_outcomes: list[CheckOutcome] = field(default_factory=list)
    failures: list[Failure] = field(default_factory=list)
    terminal_response: Response | None = None
    # Responses to requests the re-run checks sent for their failures, oldest first.
    sent_responses: list[LabeledResponse] = field(default_factory=list)
    # Commands reproducing the requests this replay sent; empty when it stopped before the terminal step.
    code_sample: str = ""
    unreplaced_masked: list[tuple[ParameterLocation, str]] = field(default_factory=list)
    rejected: RejectedStep | None = None
    # Whether the service refused a request with credentials recorded in its body.
    recorded_credentials_refused: bool = False
    # Whether the server was found down at the first request.
    is_server_down: bool = False


def replay_crash_file(
    crash: CrashFile,
    *,
    base_url: str | None = None,
    project_config: ProjectConfig,
    schema: BaseSchema,
) -> ReplayOutcome:
    from schemathesis.engine.context import make_session

    operation = _resolve_operation(schema, crash)
    # A fresh session per crash: applies the operation's auth/headers/TLS config and isolates cookie state.
    session = make_session(project_config, operation=operation)
    try:
        return _replay_with_retries(crash, base_url=base_url, session=session, schema=schema, operation=operation)
    finally:
        session.close()


def _replay_with_retries(
    crash: CrashFile,
    *,
    base_url: str | None,
    session: requests.Session,
    schema: BaseSchema,
    operation: APIOperation | None,
) -> ReplayOutcome:
    """Replay until every check has failed at least once, or the attempt budget runs out."""
    failure_counts: Counter[str] = Counter()
    # Checks some attempt could not verify, which leaves too few clean replays to call them fixed.
    unverified: defaultdict[str, list[CheckOutcome]] = defaultdict(list)
    first_failing: ReplayOutcome | None = None
    outcome: ReplayOutcome | None = None
    rejected_attempt: ReplayOutcome | None = None
    attempts = 0
    attempt: ReplayOutcome | None = None

    for _ in range(MAX_REPLAY_ATTEMPTS):
        previous = attempt
        attempt = _replay_sequence(
            crash.sequence,
            base_url=base_url,
            session=session,
            schema=schema,
            operation=operation,
            has_responded=outcome is not None or rejected_attempt is not None,
        )
        if not attempt.check_outcomes:
            # The replay aborted before it could evaluate anything; further attempts would abort the same way.
            return attempt
        if attempt.rejected is not None:
            # An unauthenticated attempt says nothing about the fix, so it never counts towards the verdict.
            rejected_attempt = attempt
            continue
        # The previous attempt stopped the server after its last response, so both are one failed replay.
        if not attempt.is_server_down or previous is not outcome:
            attempts += 1
        outcome = attempt
        failed = [check.name for check in outcome.check_outcomes if check.status is ReplayStatus.FAILED]
        failure_counts.update(failed)
        for check in outcome.check_outcomes:
            if check.status is ReplayStatus.ERRORED:
                unverified[check.name].append(check)
        if failed and first_failing is None:
            first_failing = outcome
        if all(
            failure_counts[check.name] for check in outcome.check_outcomes if check.status is not ReplayStatus.ERRORED
        ):
            break

    if outcome is None:
        assert rejected_attempt is not None
        # Every attempt was rejected: checks that still failed stand, passing ones cannot count as fixed.
        reported = rejected_attempt
        check_outcomes = rejected_attempt.check_outcomes
    else:
        # Report the attempt that failed, so its response and failures are the ones shown.
        reported = first_failing or outcome
        check_outcomes = [
            _final_check_outcome(check, unverified[check.name], failure_counts[check.name], attempts)
            for check in reported.check_outcomes
        ]
    rejected = rejected_attempt.rejected if rejected_attempt is not None else None
    return _mark_unproven_fixes_errored(
        replace(reported, status=_case_status(check_outcomes), check_outcomes=check_outcomes, rejected=rejected),
        unrestorable=has_unrestorable_masked_values(crash, schema.config.output.sanitization.replacement),
    )


def _mark_unproven_fixes_errored(outcome: ReplayOutcome, *, unrestorable: bool) -> ReplayOutcome:
    """A pass without the values the recorded request contained, or with stale linked values, never counts as fixed."""
    stale = next(
        (
            (number, value.name)
            for number, step in enumerate(outcome.step_outcomes, start=1)
            for value in step.links
            if value.fresh is UNRESOLVABLE
        ),
        None,
    )
    if outcome.unreplaced_masked:
        message = _missing_credentials_message(outcome.unreplaced_masked)
        note = f"{_masked_names(outcome.unreplaced_masked)} masked in the crash file"
    elif outcome.rejected is not None:
        message = _rejected_credentials_message(outcome.rejected, steps=len(outcome.step_outcomes))
        note = f"replay was not authenticated ({outcome.rejected.status})"
    elif outcome.recorded_credentials_refused:
        message = (
            "the service refused a request with credentials from the crash file; "
            "the recorded credentials may have expired, so run the tests again to check the fix"
        )
        note = "recorded credentials may have expired"
    elif unrestorable:
        message = (
            "the crash file has masked values that replay cannot restore; "
            "record it with `output.sanitization.enabled = false` to replay it"
        )
        note = "masked values in the crash file"
    elif stale is not None:
        number, name = stale
        message = (
            f"`{name}` at step {number} was sent as recorded, not re-extracted from an earlier response; "
            "a passing replay does not show the bug is fixed"
        )
        note = "linked value not re-extracted"
    else:
        return outcome
    if outcome.status is ReplayStatus.FIXED:
        return _errored_outcome(message, elapsed=outcome.duration_ms, step_outcomes=outcome.step_outcomes)
    check_outcomes = _fixed_to_errored(outcome.check_outcomes, note)
    return replace(outcome, status=_case_status(check_outcomes), check_outcomes=check_outcomes)


def _fixed_to_errored(
    check_outcomes: list[CheckOutcome], note: str, *, only: set[str] | None = None
) -> list[CheckOutcome]:
    return [
        CheckOutcome(name=check.name, status=ReplayStatus.ERRORED, note=note)
        if check.status is ReplayStatus.FIXED and (only is None or check.name in only)
        else check
        for check in check_outcomes
    ]


def _final_check_outcome(
    check: CheckOutcome, unverified: list[CheckOutcome], failure_count: int, attempts: int
) -> CheckOutcome:
    if failure_count == 0:
        return unverified[-1] if unverified else CheckOutcome(name=check.name, status=ReplayStatus.FIXED)
    # An attempt that could not verify the check neither passed nor failed.
    attempts -= len(unverified)
    if failure_count == attempts:
        note = check.note if check.status is ReplayStatus.FAILED else ""
        return CheckOutcome(name=check.name, status=ReplayStatus.FAILED, note=note)
    return CheckOutcome(
        name=check.name,
        status=ReplayStatus.FLAKY,
        note=f"passed {attempts - failure_count} of {attempts} replays",
    )


def _errored_outcome(
    error_message: str, *, elapsed: int, step_outcomes: list[StepOutcome] | None = None
) -> ReplayOutcome:
    return ReplayOutcome(
        status=ReplayStatus.ERRORED,
        duration_ms=elapsed,
        error_message=error_message,
        step_outcomes=step_outcomes or [],
    )


def _step_operation(schema: BaseSchema, step: CrashStep) -> APIOperation | None:
    if step.operation is not None:
        operation = schema.find_operation_by_label(step.operation)
        if operation is not None:
            return operation
    try:
        return schema[step.path][step.method]
    except LookupError:
        return None


def _replay_sequence(
    sequence: list[CrashStep],
    *,
    base_url: str | None,
    session: requests.Session,
    schema: BaseSchema,
    operation: APIOperation | None,
    has_responded: bool,
) -> ReplayOutcome:
    """Send every step once.

    `has_responded` tells whether the server responded to an earlier attempt.
    """
    from requests import RequestException

    from schemathesis.auths import AuthContext, set_on_case
    from schemathesis.engine.errors import is_dropped_connection, never_reached_server
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.generation.stateful.state_machine import StepOutput
    from schemathesis.wfc.escalation import escalating_provider

    step_outcomes: list[StepOutcome] = []
    instant = Instant()

    # Record the replayed steps so history-dependent checks see the same sequence, each linked to its parent.
    recorder = ScenarioRecorder(label="replay", config=schema.config.output)
    step_outputs: list[StepOutput] = []

    terminal_response: Response | None = None
    replacement = schema.config.output.sanitization.replacement
    # Masked values no credential source replaced, so the replay sent the placeholder instead.
    unreplaced: list[tuple[ParameterLocation, str]] = []
    # The first step the API rejected for authentication where the recorded request was accepted.
    rejected: RejectedStep | None = None
    recorded_credentials_refused = False

    identities = escalating_provider(schema)
    for index, step in enumerate(sequence):
        if step.auth_identity is not None and (identities is None or step.auth_identity not in identities.names):
            # Sending it as anyone else would replay a different scenario.
            return _errored_outcome(
                _unknown_identity_message(step.auth_identity, number=index + 1, steps=len(sequence)),
                elapsed=instant.elapsed_ms,
            )

    recorded_checks = sequence[-1].checks
    sequence = replayed_steps(sequence)
    last_index = len(sequence) - 1
    for index, step in enumerate(sequence):
        step_operation = operation if index == last_index else _step_operation(schema, step)
        if step_operation is None:
            return _errored_outcome(
                f"operation not found in schema at step {index + 1}",
                elapsed=instant.elapsed_ms,
                step_outcomes=step_outcomes,
            )

        try:
            case = _build_case(step_operation, step)
        except Exception:
            # Undecodable recorded data, typically `meta`: a corrupt file or a different version.
            return _errored_outcome(
                f"step {index + 1}: incompatible or corrupted crash data",
                elapsed=instant.elapsed_ms,
                step_outcomes=step_outcomes,
            )

        # Credentials come from the current config, CLI options and auth providers, as in a run.
        set_on_case(case, AuthContext(operation=case.operation, app=case.operation.app), None)
        # Each step goes out as the identity that sent it, so a peer's request is not replayed as the owner.
        if (
            identities is not None
            and step.auth_identity is not None
            and case.auth_identity not in (None, step.auth_identity)
        ):
            _apply_identity(case, identities, step.auth_identity)

        # A link extracts from its recorded parent step, not always the previous one (older crashes lack it).
        parent_output: StepOutput | None = None
        if step.parent_index is not None:
            if step.parent_index < len(step_outputs):
                parent_output = step_outputs[step.parent_index]
        elif step_outputs:
            parent_output = step_outputs[-1]
        parent_index = step.parent_index if step.parent_index is not None else index - 1

        links: list[LinkedValue] = []
        if (
            parent_output is not None
            and step.link is not None
            and (step.link.parameters or step.link.request_body is not None)
        ):
            try:
                links = _apply_link(case, step.link, parent_output, sequence[parent_index].response_body)
            except (KeyError, ValueError) as exc:
                return _errored_outcome(
                    f"extraction failed at step {index + 1} - {exc}",
                    elapsed=instant.elapsed_ms,
                    step_outcomes=step_outcomes,
                )

        try:
            # Passed explicitly, so configured headers win over recorded ones, as in a run.
            response = case.call(base_url=base_url, session=session, headers=dict(session.headers))
        except Exception as exc:
            # Any request can crash the server, and a server that responded before and refuses this one went away.
            if (
                sequence[-1].response_status is None
                and isinstance(exc, RequestException)
                and (is_dropped_connection(exc) or ((step_outcomes or has_responded) and never_reached_server(exc)))
            ):
                note = " ".join(get_request_error_extras(exc))
                return ReplayOutcome(
                    status=ReplayStatus.FAILED,
                    duration_ms=instant.elapsed_ms,
                    step_outcomes=step_outcomes,
                    check_outcomes=[CheckOutcome(name=NETWORK_ERROR, status=ReplayStatus.FAILED, note=note)],
                    is_server_down=not step_outcomes
                    and (never_reached_server(exc) or getattr(exc, SERVER_GONE_ATTRIBUTE, False)),
                )
            return _errored_outcome(str(exc), elapsed=instant.elapsed_ms, step_outcomes=step_outcomes)

        status_code = schema.response_status_code(response)
        recorded_response = _recorded_response(step, response)
        recorded_status = (
            status_label(recorded_response.status_code, schema.status_name_for_code)
            if recorded_response is not None
            else "a dropped connection"
        )
        if (
            rejected is None
            and schema.classify_status(status_code).is_auth_failure
            and not (
                recorded_response is not None
                and schema.classify_status(schema.response_status_code(recorded_response)).is_auth_failure
            )
        ):
            rejected = RejectedStep(
                number=index + 1,
                status=status_label(status_code, schema.status_name_for_code),
                recorded_status=recorded_status,
            )
        # An `ignored_auth` failure is fixed once the API refuses the request, so there a redirect is the fix.
        if rejected is None and all(check.name != "ignored_auth" for check in recorded_checks):
            sign_in_page = _sign_in_page(response.request.url or "", response)
            if sign_in_page is not None and (
                recorded_response is None or sign_in_page != _sign_in_page(step.url, recorded_response)
            ):
                rejected = RejectedStep(
                    number=index + 1,
                    status=f"a redirect to the `{sign_in_page}` page",
                    recorded_status=recorded_status,
                )

        if _has_recorded_credentials(case, step):
            recorded_credentials_refused |= schema.classify_call_outcome(case, response) is not CallOutcome.ACCEPTED

        for parameter in _masked_parameters(step, replacement):
            if parameter not in unreplaced and _sent_value(response.request, *parameter) in (None, replacement):
                unreplaced.append(parameter)

        parent_id = parent_output.case.id if parent_output is not None else None
        recorder.record_case(parent_id=parent_id, case=case)
        recorder.record_response(case_id=case.id, response=response)

        # Built from the headers this step sent, as a run reports its failures.
        curl = case.as_reproduction_command(
            headers=recorder.find_request_headers(case_id=case.id), verify=response.verify
        )
        step_outcomes.append(
            StepOutcome(status_code=response.status_code, body=response.text_lossy(), curl=curl, links=links)
        )
        step_outputs.append(StepOutput(response=response, case=case))
        if index == last_index:
            terminal_response = response

    elapsed = instant.elapsed_ms
    assert terminal_response is not None
    checked_index = _checked_index(sequence)
    checked = step_outputs[checked_index]
    recorded_response = _recorded_response(sequence[checked_index], checked.response)
    check_outcomes: list[CheckOutcome]
    check_failures: list[Failure]
    unclear_checks: set[str] = set()
    try:
        if recorded_response is None:
            check_outcomes, check_failures = [CheckOutcome(name=NETWORK_ERROR, status=ReplayStatus.FIXED)], []
        else:
            check_outcomes, check_failures, unclear_checks = _evaluate_checks(
                case=checked.case,
                response=checked.response,
                recorded_response=recorded_response,
                recorded_checks=recorded_checks,
                recorder=recorder,
                transport_kwargs={"base_url": base_url, "session": session, "headers": dict(session.headers)},
            )
    except Exception as exc:
        dropped_check = next((check for check in recorded_checks if check.status == Status.ERROR.value), None)
        if dropped_check is not None and isinstance(exc, RequestException) and is_dropped_connection(exc):
            note = " ".join(get_request_error_extras(exc))
            return ReplayOutcome(
                status=ReplayStatus.FAILED,
                duration_ms=elapsed,
                step_outcomes=step_outcomes,
                check_outcomes=[CheckOutcome(name=dropped_check.name, status=ReplayStatus.FAILED, note=note)],
            )
        return _errored_outcome(f"check evaluation failed - {exc}", elapsed=elapsed, step_outcomes=step_outcomes)
    if not check_outcomes:
        return _errored_outcome("recorded no checks to verify", elapsed=elapsed, step_outcomes=step_outcomes)
    # Without credentials there was nothing to refuse, so a check that looks for this status has found its fix.
    if (
        rejected is not None
        and rejected.number == checked_index + 1
        and recorded_response is not None
        and schema.classify_status(schema.response_status_code(checked.response)).is_auth_failure
        and any(check.status is ReplayStatus.FIXED and check.name not in unclear_checks for check in check_outcomes)
        and not _sends_credentials(checked.response.request, schema.config.output.sanitization)
    ):
        rejected = None
    if rejected is None:
        # Any request sent before a dropped one may have crashed the server.
        first_index = 0 if recorded_response is None else checked_index
        notes: Iterable[str | None] = (
            _not_served_note(sequence[index], step_outputs[index], base_url=base_url, earlier=step_outputs[:index])
            for index in range(first_index, checked_index + 1)
        )
        if recorded_response is None:
            notes = chain(notes, map(_unclear_drop_note, sequence, step_outputs))
        reason = next((item for item in notes if item is not None), None)
        if reason is not None:
            check_outcomes = _fixed_to_errored(check_outcomes, reason)
        # If the server responds as recorded, a schema or config change made the check pass.
        elif recorded_response is not None and any(
            output.response.status_code != step.response_status
            for step, output in zip(sequence[: checked_index + 1], step_outputs, strict=False)
        ):
            # A pass on a response that does not show whether the failure is gone, like a 429, never counts as fixed.
            note = _unclear_response_note(checked.case.operation.schema, checked.response)
            check_outcomes = _fixed_to_errored(check_outcomes, note, only=unclear_checks)
    status = _case_status(check_outcomes)
    sent_responses = []
    curls = [outcome.curl for outcome in step_outcomes]
    labels = {case_id: label for failure in check_failures for case_id, label in failure.request_labels().items()}
    for case_id in _sent_case_ids(check_failures):
        sent_case = recorder.cases[case_id].value
        sent_response = recorder.find_response(case_id=case_id)
        assert sent_response is not None
        label = labels.get(case_id)
        sent_responses.append(LabeledResponse(sent_response, label))
        command = sent_case.as_reproduction_command(
            headers=recorder.find_request_headers(case_id=case_id), verify=sent_response.verify
        )
        curls.append(labeled_command(command, label))

    return ReplayOutcome(
        status=status,
        duration_ms=elapsed,
        step_outcomes=step_outcomes,
        check_outcomes=check_outcomes,
        failures=check_failures,
        terminal_response=terminal_response,
        sent_responses=sent_responses,
        code_sample="\n".join(curls),
        unreplaced_masked=unreplaced,
        recorded_credentials_refused=recorded_credentials_refused,
        rejected=rejected,
    )


def _recorded_response(step: CrashStep, replayed: Response) -> Response | None:
    """The response stored in the crash file, as if it answered the replayed request."""
    if step.response_status is None:
        return None
    return Response(
        status_code=step.response_status,
        headers={name: [value] for name, value in step.response_headers.items()},
        content=step.response_body.encode(errors="replace"),
        request=replayed.request,
        elapsed=replayed.elapsed,
        verify=replayed.verify,
        encoding="utf-8",
    )


def _sign_in_page(url: str, response: Response) -> str | None:
    """Last path segment of the sign-in page that `url` is or `response` redirects to, if any."""
    if 300 <= response.status_code < 400:
        url = urljoin(url, response.headers.get("location", [""])[0])
    segment = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    return segment if SIGN_IN_SEGMENT_RE.fullmatch(segment) else None


def replayed_steps(sequence: list[CrashStep]) -> list[CrashStep]:
    """Steps replay sends itself; the re-run check sends its extra requests again."""
    return [step for step in sequence if not step.sent_by_check]


def _sent_case_ids(failures: list[Failure]) -> list[str]:
    """Requests the failing checks sent, oldest first."""
    sent: list[str] = []
    for failure in failures:
        sent.extend(case_id for case_id in failure.sent_case_ids if case_id not in sent)
    return sent


def _checked_index(sequence: list[CrashStep]) -> int:
    """The step the recorded checks ran on."""
    terminal = sequence[-1]
    parent = terminal.parent_index
    # Another identity and no link: a check sent this peer request from the parent, so checks run on the parent again.
    if (
        terminal.link is None
        and parent is not None
        and terminal.auth_identity is not None
        and sequence[parent].auth_identity not in (None, terminal.auth_identity)
    ):
        return parent
    return len(sequence) - 1


def _apply_identity(case: Case, identities: EscalatingAuthProvider, name: str) -> None:
    """Replace the credentials on `case` with the ones `name` sends."""
    from schemathesis.specs.openapi.object_authorization import apply_as

    sent = apply_as(case, identities.provider_for(name), name)
    case.headers, case.query, case.cookies = sent.headers, sent.query, sent.cookies
    case._auth_identity = name


def _apply_link(case: Case, link: CrashLink, parent_output: StepOutput, parent_body: str) -> list[LinkedValue]:
    from schemathesis.specs.openapi.expressions import body_pointers
    from schemathesis.specs.openapi.stateful import merge_link_body
    from schemathesis.specs.openapi.stateful.link_values import sendable_value, without_read_only_fields

    schema = case.operation.schema
    linked: list[LinkedValue] = []
    # Re-extract each link parameter from the parent response into its container.
    for key, expression in link.parameters.items():
        location, _, name = key.partition(".")
        recorded = schema.read_link_value(case, ParameterLocation(location), name, expression, parent_body)
        in_response = recorded
        if location == ParameterLocation.PATH and isinstance(recorded, str):
            # Cases store path values percent-encoded, while responses hold them as is.
            in_response = unquote(recorded)
        value = schema.resolve_link_value(ParameterLocation(location), expression, parent_output, in_response)
        value = sendable_value(ParameterLocation(location), name, expression, value)
        linked.append(
            LinkedValue(
                location=location,
                name=name,
                recorded=recorded,
                fresh=value,
                pointers=body_pointers(expression),
            )
        )
        if value is UNRESOLVABLE:
            # Re-extraction failed; reuse the value captured at the original failure.
            continue
        schema.write_link_value(case, ParameterLocation(location), name, recorded, value)

    if link.request_body is not None:
        # Re-extract the body from the parent response, merging into the recorded one.
        body = schema.resolve_link_value(ParameterLocation.BODY, link.request_body, parent_output, case.body)
        if body is not UNRESOLVABLE:
            body = without_read_only_fields(case, body, case.body)
        if isinstance(body, dict) and isinstance(case.body, dict) and isinstance(link.request_body, dict):
            recorded_body = case.body
            linked.extend(
                LinkedValue(
                    location="body",
                    name=name,
                    recorded=recorded_body.get(name, NOT_SET),
                    fresh=value,
                    pointers=body_pointers(link.request_body.get(name)),
                )
                for name, value in body.items()
            )
        else:
            linked.append(
                LinkedValue(
                    location="body",
                    name="body",
                    recorded=case.body,
                    fresh=body,
                    pointers=body_pointers(link.request_body),
                )
            )
        if body is not UNRESOLVABLE:
            # Object and array literals set fields inside the recorded body; a single expression replaces it.
            case.body = (
                merge_link_body(case.body, body, link.request_body)
                if isinstance(link.request_body, (dict, list))
                else body
            )
    return linked


def _not_served_note(
    step: CrashStep, output: StepOutput, *, base_url: str | None, earlier: list[StepOutput]
) -> str | None:
    """What to check when the response may come from a server that does not have the recorded operation."""
    case, response = output.case, output.response
    schema = case.operation.schema
    if response.status_code == step.response_status:
        return None
    status = status_label(response.status_code, schema.status_name_for_code)
    if schema.classify_status(response.status_code) is StatusClass.NOT_FOUND:
        # The same server accepted an earlier step, so only the resource is missing.
        if any(schema.classify_status(sent.response.status_code) is StatusClass.SUCCESS for sent in earlier):
            return None
        url_template = schema.build_url_template(case, base_url or case.operation.base_url or "")
        path, recorded_path = urlsplit(url_template).path, urlsplit(step.url_template).path
        if path != recorded_path:
            return (
                f"the {status} response is for `{path}`, but the failure was at `{recorded_path}`; check the base URL"
            )
    if schema.is_served(case, response):
        return None
    return f"the {status} response may not come from this operation; check the base URL and that the API still has it"


def _unclear_response_note(schema: BaseSchema, response: Response) -> str:
    status = status_label(response.status_code, schema.status_name_for_code)
    return f"the {status} response does not show whether the failure is fixed"


def _unclear_drop_note(step: CrashStep, output: StepOutput) -> str | None:
    """Why a response does not show that the server stopped dropping the connection."""
    schema, response = output.case.operation.schema, output.response
    if response.status_code == step.response_status:
        return None
    status = schema.classify_status(schema.response_status_code(response))
    # Servers also send these when data the crash needs is missing, and proxies when the server drops the connection.
    if status.is_server_error or status is StatusClass.NOT_FOUND:
        return _unclear_response_note(schema, response)
    return None


def _evaluate_checks(
    *,
    case: Case,
    response: Response,
    recorded_response: Response,
    recorded_checks: list[CrashCheck],
    recorder: ScenarioRecorder,
    transport_kwargs: dict[str, Any],
) -> tuple[list[CheckOutcome], list[Failure], set[str]]:
    """Outcomes, failures, and the checks that passed only because `response` does not show what they look for."""
    from schemathesis.auths import treat_credentials_as_generated
    from schemathesis.checks import (
        CHECKS,
        Inconclusive,
        build_response_checks,
        class_based_checks_for,
        is_check_class,
        load_all_checks,
        run_checks,
    )

    # Re-run exactly the recorded checks; function checks ignore the enabled set, run-level checks are unavailable.
    load_all_checks()
    registry = {check.__name__: check for check in CHECKS.get_all() if not is_check_class(check)}
    response_checks = build_response_checks(class_based_checks_for(case.operation.schema).for_responses())
    registry.update({check.__name__: check for check in response_checks})
    check_context = _make_check_context(case.operation, recorder, transport_kwargs)
    # A crash file does not tell where credentials came from.
    treat_credentials_as_generated(case, response._override)

    runnable = {check.name: registry[check.name] for check in recorded_checks if check.name in registry}

    failed_check_names: set[str] = set()
    passed_check_names: set[str] = set()
    # Why checks without failures are not conclusive.
    reasons: dict[str, Inconclusive | None] = {}
    all_failures: list[Failure] = []

    def on_failure(name: str, collected: set, failure: Failure) -> None:
        failed_check_names.add(name)
        all_failures.append(failure)

    def on_skip(name: str, _case: Case) -> None:
        reasons[name] = check_context.internals.inconclusive

    def on_success(name: str, case: Case) -> None:
        passed_check_names.add(name)
        on_skip(name, case)

    run_checks(
        case=case,
        response=response,
        ctx=check_context,
        checks=list(runnable.values()),
        on_failure=on_failure,
        on_success=on_success,
        on_skip=on_skip,
    )

    schema = case.operation.schema
    check_outcomes: list[CheckOutcome] = []
    for check in recorded_checks:
        if check.name not in runnable:
            check_outcomes.append(
                CheckOutcome(name=check.name, status=ReplayStatus.ERRORED, note="check not available to re-run")
            )
        elif check.name in failed_check_names:
            check_outcomes.append(CheckOutcome(name=check.name, status=ReplayStatus.FAILED))
        else:
            if reasons.get(check.name) is Inconclusive.NOT_DOCUMENTED:
                # When the schema does not describe the recorded response either, a schema change fixed the failure.
                is_fixed = not _is_documented(runnable[check.name], check_context, recorded_response, case)
            else:
                # A schema or config change does not explain why compared answers are unclear.
                is_fixed = check.name in passed_check_names and reasons.get(check.name) is not Inconclusive.COMPARISON
            if is_fixed:
                check_outcomes.append(CheckOutcome(name=check.name, status=ReplayStatus.FIXED))
            else:
                note = _unclear_response_note(schema, response)
                check_outcomes.append(CheckOutcome(name=check.name, status=ReplayStatus.ERRORED, note=note))

    # Order failures by severity so replay output matches the run.
    unclear = {name for name, reason in reasons.items() if reason is Inconclusive.RESPONSE}
    return check_outcomes, sorted(set(all_failures)), unclear


def _is_documented(check: CheckFunction, ctx: CheckContext, response: Response, case: Case) -> bool:
    """Whether the schema describes what the check compares the response with."""
    from schemathesis.checks import Inconclusive

    with ctx.internals.check_scope():
        try:
            check(ctx, response, case)
        except (Exception, FailureGroup):
            return True
        return ctx.internals.inconclusive is not Inconclusive.NOT_DOCUMENTED


def _make_check_context(
    operation: APIOperation, recorder: ScenarioRecorder, transport_kwargs: dict[str, Any]
) -> CheckContext:
    from schemathesis.checks import CheckContext

    return CheckContext(
        override=None,
        auth=None,
        headers=None,
        config=operation.schema.config.checks_config_for(operation=operation),
        # Requests checks send go through the replay's session and base URL, like the replayed steps.
        transport_kwargs=transport_kwargs,
        recorder=recorder,
        response_checks=None,
    )


def _resolve_operation(schema: BaseSchema, crash: CrashFile) -> APIOperation | None:
    operation = schema.find_operation_by_label(crash.operation)
    if operation is not None:
        return operation
    try:
        path_map = schema[crash.path_template]
    except LookupError:
        return None
    try:
        return path_map[crash.method]
    except LookupError:
        # No declared operation for this method; borrow any on the path and replay the recorded method.
        return next(iter(path_map.values()), None)


# Headers the transport recomputes; replaying recorded values would misframe the request.
_STALE_HEADERS = frozenset({"content-length", "host", "transfer-encoding", "connection", "content-encoding", "cookie"})


def _build_case(operation: APIOperation, step: CrashStep) -> Case:
    from schemathesis.generation.meta import CaseMetadata

    # Wire headers include user-provided ones such as `-H`; the transport regenerates the rest.
    excluded = get_excluded_headers()
    skipped = {*_STALE_HEADERS, *(key.lower() for key in step.case_headers)}
    # Encoding parts picks a new boundary, so the recorded one no longer matches the body.
    if is_multipart(step.media_type):
        skipped.add("content-type")
    headers = {
        key: value for key, value in step.request_headers.items() if key.lower() not in skipped and key not in excluded
    }
    headers.update(step.case_headers)
    case = operation.Case(
        method=step.method,
        path_parameters=step.path_parameters,
        query=step.query,
        headers=headers,
        cookies=step.cookies,
        body=step.case_body,
        media_type=step.media_type,
        multipart_content_types=step.multipart_content_types,
    )
    if step.meta is not None:
        case._meta = CaseMetadata.from_dict(step.meta)
    case.freeze_metadata()
    return case


def _has_recorded_credentials(case: Case, step: CrashStep) -> bool:
    """Whether the recorded body has credentials; crash files keep them only for SOAP."""
    schema = case.operation.schema
    return (
        schema.specification.kind is SpecificationKind.SOAP
        and isinstance(step.case_body, dict)
        and sanitized_copy(step.case_body, config=schema.config.output.sanitization) != step.case_body
    )


def _is_masked(value: object, replacement: str) -> bool:
    return value == replacement or value == [replacement]


def _has_mask(value: object, replacement: str) -> bool:
    """Whether any part of `value` was masked; masks inside JSON cookies and query strings are percent-encoded."""
    text = str(value)
    return replacement in text or replacement in unquote_plus(text)


def _masked_parameters(step: CrashStep, replacement: str) -> list[tuple[ParameterLocation, str]]:
    """Sent parameters with masked values that the current credentials may replace."""
    # The recorded `Cookie` header masks each sensitive cookie on its own, including ones sent via `-H`
    recorded_cookie = find_header(step.request_headers.items(), "Cookie") or ""
    cookies = {**_cookie_values(recorded_cookie), **step.cookies}
    return [
        *(
            (ParameterLocation.HEADER, name)
            for name, value in step.request_headers.items()
            if _is_masked(value, replacement)
        ),
        *((ParameterLocation.QUERY, name) for name, value in step.query.items() if _is_masked(value, replacement)),
        *((ParameterLocation.COOKIE, name) for name, value in cookies.items() if _has_mask(value, replacement)),
    ]


def _cookie_values(header: str) -> dict[str, str]:
    """Cookies of a `Cookie` header by name; the first of repeated names wins."""
    values: dict[str, str] = {}
    for pair in header.split(";"):
        name, separator, value = pair.partition("=")
        if separator:
            values.setdefault(name.strip(), value.strip())
    return values


def _sent_value(request: requests.PreparedRequest, location: ParameterLocation, name: str) -> str | None:
    if location is ParameterLocation.HEADER:
        return request.headers.get(name)
    if location is ParameterLocation.QUERY:
        values = parse_qs(urlsplit(request.url or "").query, keep_blank_values=True).get(name)
        return values[0] if values else None
    return _cookie_values(request.headers.get("Cookie", "")).get(name)


_LOCATION_LABELS = {
    ParameterLocation.HEADER: "header",
    ParameterLocation.QUERY: "query parameter",
    ParameterLocation.COOKIE: "cookie",
}


def _masked_names(masked: list[tuple[ParameterLocation, str]]) -> str:
    return ", ".join(f"`{name}` {_LOCATION_LABELS[location]}" for location, name in masked)


def _sends_credentials(request: requests.PreparedRequest, config: SanitizationConfig) -> bool:
    names = chain(request.headers, parse_qs(urlsplit(request.url or "").query, keep_blank_values=True))
    return any(is_sensitive_name(name, config=config) for name in names)


def _missing_credentials_message(missing: list[tuple[ParameterLocation, str]]) -> str:
    names = _masked_names(missing)
    if len(missing) == 1:
        return f"{names} was masked in the crash file; provide it via config, -H, --auth or an auth hook"
    return f"{names} were masked in the crash file; provide them via config, -H, --auth or an auth hook"


def _rejected_credentials_message(rejected: RejectedStep, *, steps: int) -> str:
    location = f" at step {rejected.number}" if steps > 1 else ""
    return (
        f"replay was not authenticated: the API responded with {rejected.status}{location} "
        f"where the recorded request got {rejected.recorded_status}; "
        "check the credentials passed via config, -H, --auth or an auth hook"
    )


def _unknown_identity_message(name: str, *, number: int, steps: int) -> str:
    location = f"step {number} was" if steps > 1 else "the request was"
    return (
        f"{location} sent as `{name}`, but replay cannot send requests as `{name}`; "
        "pass the WFC auth document the run used via `--auth-wfc` or `[auth.wfc]`"
    )


def has_unrestorable_masked_values(crash: CrashFile, replacement: str) -> bool:
    """Whether a stored request has masked values no credential source can replace, so a replay is not faithful."""
    for step in crash.sequence:
        # Replay rebuilds these headers instead of sending the recorded values
        resent_headers = {
            key: value for key, value in step.request_headers.items() if key.lower() not in _STALE_HEADERS
        }
        for container in (resent_headers, step.case_headers, step.query, step.cookies):
            if any(
                _has_mask(value, replacement) and not _is_masked(value, replacement) for value in container.values()
            ):
                return True
        if any(replacement in str(value) for value in step.path_parameters.values()):
            return True
        if replacement in str(step.case_body):
            return True
    return False


def _case_status(check_outcomes: list[CheckOutcome]) -> ReplayStatus:
    if any(c.status is ReplayStatus.FAILED for c in check_outcomes):
        return ReplayStatus.FAILED
    if any(c.status is ReplayStatus.FLAKY for c in check_outcomes):
        return ReplayStatus.FLAKY
    if any(c.status is ReplayStatus.ERRORED for c in check_outcomes):
        return ReplayStatus.ERRORED
    return ReplayStatus.FIXED


def bodies_equal(
    recorded: str,
    actual: str,
    *,
    content_type: str,
    ignored_pointers: list[str] | None = None,
    linked: list[LinkedValue] | None = None,
) -> bool:
    """Whether a replayed body matches the recorded one, ignoring values links re-extracted.

    `ignored_pointers` locate values later steps extract from; `linked` values where their links extract them.
    """
    if recorded == actual:
        return True
    if content_type and is_json(content_type):
        try:
            recorded_document, actual_document = json.loads(recorded), json.loads(actual)
        except (ValueError, TypeError):
            return False
        for pointer in ignored_pointers or ():
            recorded_document, actual_document = _replace_ignored(
                recorded_document, actual_document, list(iter_decoded_pointer_segments(pointer))
            )
        for value in linked or ():
            if value.fresh is UNRESOLVABLE:
                continue
            for pointer in value.pointers:
                recorded_document, actual_document = _replace_ignored(
                    recorded_document,
                    actual_document,
                    list(iter_decoded_pointer_segments(pointer)),
                    expected=(value.recorded, value.fresh),
                )
        return recorded_document == actual_document
    return False


class _Ignored:
    """Placeholder for a value both bodies hold but that is expected to differ between them."""


_IGNORED = _Ignored()


def _replace_ignored(
    recorded: object, actual: object, segments: list[str], expected: tuple[object, object] | None = None
) -> tuple[object, object]:
    """Replace the scalars at `segments` in both documents with a placeholder.

    Without `expected`, both must be of the same type; with it, they must be exactly the expected pair.
    """
    if not segments:
        if expected is None:
            matches = _is_scalar(recorded) and type(recorded) is type(actual)
        else:
            matches = _is_exactly(recorded, expected[0]) and _is_exactly(actual, expected[1])
        return (_IGNORED, _IGNORED) if matches else (recorded, actual)
    head, rest = segments[0], segments[1:]
    if isinstance(recorded, dict) and isinstance(actual, dict) and head in recorded and head in actual:
        left, right = _replace_ignored(recorded[head], actual[head], rest, expected)
        return {**recorded, head: left}, {**actual, head: right}
    if isinstance(recorded, list) and isinstance(actual, list) and head.isdigit():
        index = int(head)
        if index < len(recorded) and index < len(actual):
            left, right = _replace_ignored(recorded[index], actual[index], rest, expected)
            return [*recorded[:index], left, *recorded[index + 1 :]], [*actual[:index], right, *actual[index + 1 :]]
    return recorded, actual


def _is_scalar(value: object) -> bool:
    return isinstance(value, (str, int, float, bool))


def _is_exactly(value: object, expected: object) -> bool:
    # Types must match so `1` never stands in for `True`.
    return _is_scalar(value) and type(value) is type(expected) and value == expected

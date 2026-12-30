from __future__ import annotations

import base64
import itertools
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, cast

from schemathesis.config._output import MAX_RECORDED_PAYLOAD_SIZE
from schemathesis.core import SCHEMATHESIS_TEST_CASE_HEADER
from schemathesis.core.errors import get_request_error_extras, get_request_error_message
from schemathesis.core.failures import Failure, labeled_command
from schemathesis.core.transport import SAFE_METHODS, CallOutcome, Headers, Response
from schemathesis.engine import Status
from schemathesis.engine.errors import is_dropped_connection, is_unrecoverable_network_error
from schemathesis.generation.case import Case

if TYPE_CHECKING:
    import requests

    from schemathesis.checks import CheckResult, Inconclusive
    from schemathesis.config import OutputConfig
    from schemathesis.engine.outage import SentRequest
    from schemathesis.generation.stateful.state_machine import Transition


def _flatten_headers(headers: Headers) -> dict[str, str]:
    """Collapse wire-form headers to a single value per name, the shape code samples expect."""
    return {key: value[0] for key, value in headers.items()}


class RecordedScenario(Protocol):
    """Read-only view of a recorded scenario, for consumers that report on a run rather than drive it."""

    @property
    def label(self) -> str: ...  # pragma: no cover

    @property
    def cases(self) -> Mapping[str, CaseNode]: ...  # pragma: no cover

    @property
    def checks(self) -> Mapping[str, list[CheckNode]]: ...  # pragma: no cover

    @property
    def filtered_failures(self) -> Mapping[str, int]: ...  # pragma: no cover

    @property
    def interactions(self) -> Mapping[str, Interaction]: ...  # pragma: no cover

    @property
    def cached_outcomes(self) -> Sequence[CachedCallOutcome]: ...  # pragma: no cover

    @property
    def shrinks_failures(self) -> bool: ...  # pragma: no cover

    def find_failure_data(self, *, parent_id: str, failure: Failure) -> FailureData: ...  # pragma: no cover

    def find_parent(self, *, case_id: str) -> Case | None: ...  # pragma: no cover

    def find_related(self, *, case_id: str) -> Iterator[Case]: ...  # pragma: no cover

    def find_earlier_cases(self, *, case_id: str) -> Iterator[Case]: ...  # pragma: no cover

    def find_response(self, *, case_id: str) -> Response | None: ...  # pragma: no cover

    def failing_case_ids(self) -> list[str]: ...  # pragma: no cover

    def dropped_case_ids(self) -> list[str]: ...  # pragma: no cover

    def iter_chain_cases(
        self, *, case_id: str, related_case_ids: tuple[str, ...] = ...
    ) -> Iterator[Case]: ...  # pragma: no cover


def in_report_order(recorder: RecordedScenario, case_ids: Iterable[str]) -> list[str]:
    """Sort cases so that the first one with a failure is the one to report for it."""
    if recorder.shrinks_failures:
        # Hypothesis replays the minimal failing input last.
        return list(case_ids)[::-1]

    def is_invalid(case_id: str) -> bool:
        meta = recorder.cases[case_id].value.meta
        return meta is not None and meta.generation.mode.is_negative

    # A failure on a valid request cannot be dismissed as a client mistake.
    return sorted(case_ids, key=is_invalid)


@dataclass
class ScenarioRecorder:
    """Cases, their hierarchy, network interactions and check results of one scenario."""

    label: str

    cases: dict[str, CaseNode]
    # Check results by case ID
    checks: dict[str, list[CheckNode]]
    # How many failures `filter_failure` hooks dropped, by test case ID
    filtered_failures: dict[str, int]
    # Network interactions by test case ID
    interactions: dict[str, Interaction]
    # Outcome classifications reused when `unique_inputs` skips duplicate calls
    cached_outcomes: list[CachedCallOutcome]
    # Input hashes already counted in this scenario (sent or replayed from cache)
    _seen_outcome_keys: set[int]
    # Whether a failure repeats only while Hypothesis shrinks it, so its latest case is the minimal one
    shrinks_failures: bool
    # Other scenarios send requests to the API at the same time and can change its resources.
    has_concurrent_scenarios: bool
    __slots__ = (
        "label",
        "cases",
        "checks",
        "filtered_failures",
        "interactions",
        "cached_outcomes",
        "_seen_outcome_keys",
        "shrinks_failures",
        "has_concurrent_scenarios",
        "max_recorded_payload_size",
    )

    def __init__(self, *, label: str, config: OutputConfig | None = None) -> None:
        self.label = label
        self.cases = {}
        self.checks = {}
        self.filtered_failures = {}
        self.interactions = {}
        self.cached_outcomes = []
        self._seen_outcome_keys = set()
        self.shrinks_failures = False
        self.has_concurrent_scenarios = False
        self.max_recorded_payload_size = (
            config.truncation.max_recorded_payload_size if config is not None else MAX_RECORDED_PAYLOAD_SIZE
        )

    def mark_outcome_seen(self, key: int) -> None:
        """Record that `key` already contributed its outcome to this scenario."""
        self._seen_outcome_keys.add(key)

    def record_cached_outcome(self, key: int, *, response: ResponseOutcome, is_positive: bool) -> None:
        """Record a skipped duplicate input once per scenario using its cached classification."""
        if key in self._seen_outcome_keys:
            return
        self._seen_outcome_keys.add(key)
        self.cached_outcomes.append(
            CachedCallOutcome(
                status_code=response.status_code,
                call_outcome=response.call_outcome,
                is_positive=is_positive,
            )
        )

    def record_case(
        self,
        *,
        case: Case,
        parent_id: str | None = None,
        transition: Transition | None = None,
        is_transition_applied: bool = False,
        is_probe: bool = False,
    ) -> None:
        self.cases[case.id] = CaseNode(
            value=case,
            parent_id=parent_id,
            transition=transition,
            is_transition_applied=is_transition_applied,
            is_probe=is_probe,
        )

    def record_response(self, *, case_id: str, response: Response) -> None:
        """Record the response, storing an oversized body as a truncated copy so checks still see the whole body."""
        request = Request.from_prepared_request(response.request)
        case = self.cases[case_id].value
        schema = case.operation.schema
        # Classified here, while the run can still report a failing `classify_call_outcome` hook as a case error.
        call_outcome = schema.classify_call_outcome(case, response)
        status_code = schema.response_status_code(response)
        limit = self.max_recorded_payload_size
        if limit and response.content and len(response.content) > limit:
            response = response.truncated(limit)
        self.interactions[case_id] = Interaction(
            request=request, response=response, call_outcome=call_outcome, status_code=status_code
        )

    def record_request(self, *, case_id: str, request: requests.PreparedRequest) -> None:
        """Record a request that got no response."""
        self.interactions[case_id] = Interaction(request=Request.from_prepared_request(request), response=None)

    def record_network_error(
        self, *, case_id: str, error: requests.RequestException, suspect: SentRequest | None = None
    ) -> None:
        """Record the request of a call that failed with a network-level error, if it has one.

        `suspect` is an earlier request that may have crashed the server.
        """
        import requests

        if isinstance(error.request, requests.Request):
            self.record_request(case_id=case_id, request=error.request.prepare())
        elif isinstance(error.request, requests.PreparedRequest):
            self.record_request(case_id=case_id, request=error.request)
        if error.request is not None and (suspect is not None or is_dropped_connection(error)):
            details = " ".join(get_request_error_extras(error))
            self.interactions[case_id].dropped_connection = DroppedConnection(
                error_type=type(error).__name__,
                message=details or get_request_error_message(error),
                suspect=SuspectRequest.from_sent(suspect) if suspect is not None else None,
            )

    def find_sent_case(self, error: requests.RequestException) -> Case | None:
        """The recorded case whose request failed with `error`."""
        headers = error.request.headers if error.request is not None else {}
        node = self.cases.get(headers.get(SCHEMATHESIS_TEST_CASE_HEADER, ""))
        return node.value if node is not None else None

    def record_check_request_error(self, *, name: str, case: Case, error: requests.RequestException) -> None:
        """Record that a check of `case` failed, as the server did not respond to a request the check sent."""
        if error.request is None or not is_unrecoverable_network_error(error):
            return
        sent = self.find_sent_case(error)
        if sent is None or sent.id in self.interactions:
            # Sent without `CheckContext.send`, so the request has no entry of its own.
            sent = case.derive(keep_auth=True)
            self.record_case(case=sent, parent_id=case.id, is_probe=True)
        self.record_network_error(case_id=sent.id, error=error)
        dropped = self.interactions[sent.id].dropped_connection
        self.checks.setdefault(case.id, []).append(
            CheckNode(name=name, status=Status.ERROR, failure_info=None, dropped_connection=dropped)
        )

    def failing_case_ids(self) -> list[str]:
        """IDs of the cases that failed at least one check."""
        return [
            case_id
            for case_id, checks in self.checks.items()
            if any(check.status == Status.FAILURE for check in checks)
        ]

    def dropped_case_ids(self) -> list[str]:
        """IDs of the cases whose connection, or one of their checks, the server dropped before a complete response."""
        return [
            case_id
            for case_id, interaction in self.interactions.items()
            if case_id in self.cases
            and (
                # A request of a check is reported with the case it checks.
                (interaction.dropped_connection is not None and not self.cases[case_id].is_probe)
                or any(check.dropped_connection is not None for check in self.checks.get(case_id, []))
            )
        ]

    def has_responses(self) -> bool:
        """Whether the server responded at all in this scenario."""
        return any(interaction.response is not None for interaction in self.interactions.values())

    def forget_case(self, *, case_id: str) -> None:
        """Drop a case whose request never reached the server."""
        self.cases.pop(case_id, None)
        self.interactions.pop(case_id, None)

    def record_check_failure(
        self,
        *,
        name: str,
        case_id: str,
        failure: Failure,
        code_sample: str | None = None,
        steps: list[ReproductionStep] | None = None,
    ) -> None:
        self.checks.setdefault(case_id, []).append(
            CheckNode(
                name=name,
                status=Status.FAILURE,
                failure_info=CheckFailureInfo(failure=failure, _code_sample=code_sample, steps=steps or []),
            )
        )

    def record_reproducible_failure(
        self, *, name: str, case_id: str, failure: Failure, cases: Iterable[Case], verify: bool
    ) -> None:
        """Record a failure of a check, reproduced by sending `cases` in order."""
        steps = self.reproduction_steps(cases, failure=failure, verify=verify)
        self.record_check_failure(name=name, case_id=case_id, failure=failure, steps=steps)

    def record_check_results(self, case: Case, response: Response, results: list[CheckResult]) -> None:
        for result in results:
            if result.failure is not None:
                code_sample = case.as_reproduction_command(
                    headers=dict(response.request.headers),
                    verify=response.verify,
                )
                self.record_check_failure(
                    name=result.name,
                    case_id=case.id,
                    code_sample=code_sample,
                    failure=result.failure,
                )
            else:
                self.record_check_success(name=result.name, case_id=case.id)

    def record_filtered_failure(self, *, case_id: str) -> None:
        self.filtered_failures[case_id] = self.filtered_failures.get(case_id, 0) + 1

    def record_check_success(self, *, name: str, case_id: str, inconclusive: Inconclusive | None = None) -> None:
        self.checks.setdefault(case_id, []).append(
            CheckNode(name=name, status=Status.SUCCESS, failure_info=None, inconclusive=inconclusive)
        )

    def record_check_error(self, *, name: str, case_id: str) -> None:
        self.checks.setdefault(case_id, []).append(CheckNode(name=name, status=Status.ERROR, failure_info=None))

    def record_interaction(self, case_id: str, interaction: Interaction) -> None:
        """For serialization round-trips, e.g. xdist worker IPC."""
        self.interactions[case_id] = interaction

    def record_check_node(self, case_id: str, node: CheckNode) -> None:
        """For serialization round-trips."""
        self.checks.setdefault(case_id, []).append(node)

    def record_case_node(self, case_id: str, node: CaseNode) -> None:
        """For serialization round-trips."""
        self.cases[case_id] = node

    def find_failure_data(self, *, parent_id: str, failure: Failure) -> FailureData:
        """Case and interaction data for a failure, which may come from a case a check generated."""
        case_id = failure.case_id or parent_id
        case = self.cases[case_id].value
        request = self.interactions[case_id].request
        response = self.interactions[case_id].response
        assert isinstance(response, Response)
        return FailureData(case=case, headers=_flatten_headers(request.headers), verify=response.verify)

    def find_request_headers(self, *, case_id: str) -> dict[str, str]:
        """Headers the case sent on the wire."""
        return _flatten_headers(self.interactions[case_id].request.headers)

    def reproduction_steps(self, cases: Iterable[Case], *, failure: Failure, verify: bool) -> list[ReproductionStep]:
        """`cases` as the requests that reproduce `failure`, each with the headers it sent."""
        roles = failure.identity_roles()
        labels = failure.request_labels()
        return [
            ReproductionStep.from_case(
                case,
                headers=self.find_request_headers(case_id=case.id),
                verify=verify,
                roles=roles,
                label=labels.get(case.id),
            )
            for case in cases
        ]

    def iter_failure_cases(self, *, case_id: str, failure: Failure) -> Iterator[Case]:
        """The failing case and the cases `failure` references, such as the owner's read for an authorization bypass.

        If one of them follows a link, the requests that led to it are included.
        """
        related_case_ids = failure.related_case_ids()
        wanted = {case_id, *related_case_ids}
        if any(self._follows_link(node_id) for node_id in wanted):
            yield from self.iter_chain_cases(case_id=case_id, related_case_ids=related_case_ids)
            return
        for node_id, node in self.cases.items():
            if node_id in wanted:
                yield node.value

    def _follows_link(self, case_id: str) -> bool:
        node = self.cases[case_id]
        if node.is_probe and node.parent_id is not None:
            node = self.cases[node.parent_id]
        return node.transition is not None

    def find_parent(self, *, case_id: str) -> Case | None:
        case = self.cases.get(case_id)
        if case is not None and case.parent_id is not None:
            parent = self.cases.get(case.parent_id)
            assert parent is not None, "Parent does not exist"
            return parent.value
        return None

    def find_related(self, *, case_id: str) -> Iterator[Case]:
        """Iterate over cases in the tree sent before `case_id`, starting from the root."""
        seen = {case_id}

        current_id = case_id
        while True:
            current_node = self.cases.get(current_id)
            if current_node is None or current_node.parent_id is None:
                root_id = current_id
                break
            current_id = current_node.parent_id

        # Index children by parent so traversal does not rescan every case per node
        children: dict[str, list[str]] = defaultdict(list)
        for child_id, node in self._iter_nodes_before(case_id):
            if node.parent_id is not None:
                children[node.parent_id].append(child_id)

        def traverse(node_id: str) -> Iterator[Case]:
            for child_id in children.get(node_id, ()):
                if child_id not in seen:
                    seen.add(child_id)
                    yield self.cases[child_id].value
                    yield from traverse(child_id)

        root_node = self.cases.get(root_id)
        if root_node and root_id not in seen:
            seen.add(root_id)
            yield root_node.value
        yield from traverse(root_id)

    def find_earlier_cases(self, *, case_id: str) -> Iterator[Case]:
        """Iterate over cases sent before `case_id`, in execution order."""
        for _, node in self._iter_nodes_before(case_id):
            yield node.value

    def _iter_nodes_before(self, case_id: str) -> Iterator[tuple[str, CaseNode]]:
        return itertools.takewhile(lambda item: item[0] != case_id, self.cases.items())

    def find_response(self, *, case_id: str) -> Response | None:
        interaction = self.interactions.get(case_id)
        if interaction is None or interaction.response is None:
            return None
        return interaction.response

    def iter_chain_cases(self, *, case_id: str, related_case_ids: tuple[str, ...] = ()) -> Iterator[Case]:
        """Cases needed to reproduce a failure, in execution order.

        The parent chain, referenced cases such as a sibling DELETE for `use_after_free` with their ancestors,
        and earlier writes that used a value from the same parent, since they may have changed server state.
        """
        interesting: set[str] = set()

        def walk(start_id: str) -> None:
            current: str | None = start_id
            while current is not None and current not in interesting:
                node = self.cases.get(current)
                if node is None:
                    return
                interesting.add(current)
                current = node.parent_id

        walk(case_id)
        for related_id in related_case_ids:
            walk(related_id)

        siblings = [
            node_id
            for node_id, node in self._iter_nodes_before(case_id)
            if node.parent_id in interesting
            and node.is_transition_applied
            and not node.is_probe
            and node.value.method.upper() not in SAFE_METHODS
        ]
        interesting.update(siblings)

        for case_id, node in self.cases.items():
            if case_id in interesting:
                yield node.value


@dataclass(slots=True)
class CaseNode:
    value: Case
    parent_id: str | None
    # `None` alongside a `parent_id` when a check derived the case outside the stateful transitions
    transition: Transition | None
    is_transition_applied: bool
    # A request sent on the parent case's behalf, e.g. by a check, not a generated test case.
    is_probe: bool


@dataclass(slots=True)
class CheckNode:
    name: str
    status: Status
    failure_info: CheckFailureInfo | None
    # Set when the server dropped the connection of a request that the check sent.
    dropped_connection: DroppedConnection | None = None
    # Set when a pass does not show that an earlier failure of this check is gone.
    inconclusive: Inconclusive | None = None


@dataclass(slots=True)
class ReproductionStep:
    """One request a failure needs to be reproduced."""

    case_id: str
    # Label of the operation the request calls.
    operation: str
    method: str
    # Path with parameters filled in.
    path: str
    # Built on first read: most failures repeat one that is already reported, so their commands are never shown.
    _curl: str | Callable[[], str]
    # Identity and its role in the failure, e.g. `alice (owner)`, when the request's identity matters.
    sender: str | None = None

    @classmethod
    def from_case(
        cls,
        case: Case,
        *,
        headers: dict[str, Any] | None,
        verify: bool,
        roles: Mapping[str, str],
        label: str | None = None,
    ) -> ReproductionStep:
        # Requests sent as different identities look alike once credentials are masked.
        role = roles.get(case.auth_identity) if case.auth_identity is not None else None
        sender = f"{case.auth_identity} ({role})" if role is not None else None

        def render() -> str:
            curl = labeled_command(case.as_reproduction_command(headers=headers, verify=verify), label)
            return f"# as {sender}\n{curl}" if sender is not None else curl

        return cls(
            case_id=case.id,
            operation=case.operation.label,
            method=case.method,
            path=case.formatted_path,
            _curl=render,
            sender=sender,
        )

    @property
    def curl(self) -> str:
        """Command that sends this request."""
        curl = self._curl
        if not isinstance(curl, str):
            curl = self._curl = curl()
        return curl


@dataclass(slots=True)
class CheckFailureInfo:
    failure: Failure
    # Commands that reproduce the failure, when they are known without the steps.
    _code_sample: str | None = None
    # Requests the failure needs, oldest first; empty when only the code sample is known.
    steps: list[ReproductionStep] = field(default_factory=list)

    @property
    def code_sample(self) -> str:
        """Commands that reproduce the failure."""
        if self._code_sample is not None:
            return self._code_sample
        return "\n".join(step.curl for step in self.steps)


def serialize_payload(payload: bytes) -> str:
    return base64.b64encode(payload).decode()


@dataclass(repr=False)
class Request:
    """Request data extracted from `Case`."""

    method: str
    uri: str
    body: bytes | None
    body_size: int | None
    headers: Headers

    __slots__ = ("method", "uri", "body", "body_size", "headers", "_encoded_body_cache")

    def __init__(
        self,
        method: str,
        uri: str,
        body: bytes | None,
        body_size: int | None,
        headers: Headers,
    ):
        self.method = method
        self.uri = uri
        self.body = body
        self.body_size = body_size
        self.headers = headers
        self._encoded_body_cache: str | None = None

    @classmethod
    def from_prepared_request(cls, prepared: requests.PreparedRequest) -> Request:
        """A prepared request version is already stored in `requests.Response`."""
        body = prepared.body

        if isinstance(body, str):
            # can be a string for `application/x-www-form-urlencoded`
            body = body.encode("utf-8")

        # these values have `str` type at this point
        uri = cast(str, prepared.url)
        method = cast(str, prepared.method)
        return cls(
            uri=uri,
            method=method,
            headers={key: [value] for (key, value) in prepared.headers.items()},
            body=body,
            body_size=len(body) if body is not None else None,
        )

    @property
    def encoded_body(self) -> str | None:
        if self.body is not None:
            if self._encoded_body_cache is None:
                self._encoded_body_cache = serialize_payload(self.body)
            return self._encoded_body_cache
        return None


@dataclass(slots=True)
class Interaction:
    request: Request
    response: Response | None
    # What the API did with the request, when the response belongs to a recorded case.
    call_outcome: CallOutcome | None
    # The status the response stands for, which differs from the received one when the body reports a failure.
    status_code: int | None
    # Why there is no response, when the server dropped the connection.
    dropped_connection: DroppedConnection | None
    timestamp: float

    def __init__(
        self,
        request: Request,
        response: Response | None,
        call_outcome: CallOutcome | None = None,
        status_code: int | None = None,
    ) -> None:
        self.request = request
        self.response = response
        self.call_outcome = call_outcome
        self.status_code = status_code if status_code is not None or response is None else response.status_code
        self.dropped_connection = None
        self.timestamp = time.time()


@dataclass(slots=True)
class SuspectRequest:
    """A request that may have crashed the server after it responded."""

    node: CaseNode
    interaction: Interaction

    @classmethod
    def from_sent(cls, sent: SentRequest) -> SuspectRequest:
        assert sent.response is not None
        return cls(
            node=CaseNode(
                value=sent.case, parent_id=None, transition=None, is_transition_applied=False, is_probe=False
            ),
            interaction=Interaction(
                request=Request.from_prepared_request(sent.response.request), response=sent.response
            ),
        )


@dataclass(slots=True)
class DroppedConnection:
    """The error of a request that got no response because the server dropped the connection or was gone."""

    error_type: str
    message: str
    suspect: SuspectRequest | None = None


@dataclass(slots=True)
class ResponseOutcome:
    """Status code of a response and what it says about the data sent."""

    status_code: int
    call_outcome: CallOutcome


@dataclass(slots=True)
class CachedCallOutcome:
    """Outcome summary of an earlier call reused when `unique_inputs` skips a duplicate."""

    status_code: int
    call_outcome: CallOutcome
    is_positive: bool


@dataclass(slots=True)
class FailureData:
    case: Case
    headers: dict[str, str]
    verify: bool

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from schemathesis.baseline import failure_identity
from schemathesis.core.failures import (
    BlockFormatter,
    CustomFailure,
    Failure,
    LabeledResponse,
    case_header,
    format_failures,
)
from schemathesis.core.result import Ok
from schemathesis.core.transforms import UNRESOLVABLE
from schemathesis.core.transport import CallOutcome, Response
from schemathesis.engine import Status
from schemathesis.engine.recorder import CaseNode, CheckFailureInfo, CheckNode, RecordedScenario, ReproductionStep
from schemathesis.generation.case import Case
from schemathesis.generation.meta import coverage_scenario, report_label

if TYPE_CHECKING:
    from schemathesis.baseline import Baseline, Identity
    from schemathesis.config import OutputConfig
    from schemathesis.generation.stateful.state_machine import ExtractedParam, ExtractionFailure, Transition


@dataclass(slots=True)
class GroupedFailures:
    # `None` for run-level checks (not tied to a case).
    case_id: str | None
    code_sample: str | None
    failures: list[Failure]
    response: Response | None
    auth_identity: str | None = None
    # Requests the failure needs, oldest first; empty when only the code sample is known.
    steps: list[ReproductionStep] = field(default_factory=list)
    # Responses shown before `response` when a check sent extra requests, oldest first.
    earlier_responses: list[LabeledResponse] = field(default_factory=list)

    def format(
        self,
        *,
        index: int | None,
        curl: str | None,
        config: OutputConfig,
        formatter: BlockFormatter | None = None,
    ) -> str:
        """Render the failures as text, headed by `<index>. Test Case ID: <case id>` when `index` is given."""
        header = case_header(index, self.case_id) if index is not None and self.case_id is not None else None
        return format_failures(
            case_id=header,
            response=self.response,
            failures=self.failures,
            curl=curl,
            auth_identity=self.auth_identity,
            formatter=formatter,
            config=config,
            earlier_responses=self.earlier_responses,
            response_label=request_label(self.failures, self.case_id),
        )


def earlier_responses(recorder: RecordedScenario, failures: list[Failure]) -> list[LabeledResponse]:
    """Responses to show before the failing one: the checked request and earlier requests a check sent."""
    for failure in failures:
        if isinstance(failure, CustomFailure) and failure.checked_case_id is not None:
            labels = failure.request_labels()
            return [
                LabeledResponse(response, labels.get(case_id))
                for case_id in failure.related_case_ids()
                if (response := recorder.find_response(case_id=case_id)) is not None
            ]
    return []


def request_label(failures: list[Failure], case_id: str | None) -> str | None:
    """Name a check gave the request with this case id."""
    for failure in failures:
        label = failure.request_labels().get(case_id) if case_id is not None else None
        if label is not None:
            return label
    return None


def _collect_history(recorder: RecordedScenario, node: CaseNode, response: Response) -> list[tuple[Case, Response]]:
    history = [(node.value, response)]
    current = node
    while current.parent_id is not None:
        current_response = recorder.find_response(case_id=current.parent_id)
        # A step follows its parent only after the parent got a response
        assert current_response is not None
        current = recorder.cases[current.parent_id]
        history.append((current.value, current_response))
    return history


def _classify_extraction(extracted: ExtractedParam) -> tuple[bool, Exception | None]:
    if isinstance(extracted.value, Ok):
        return extracted.value.ok() is UNRESOLVABLE, None
    return True, extracted.value.err()


def _extraction_failure_inputs(transition: Transition) -> Iterator[tuple[str, str, Exception | None]]:
    if (
        transition.request_body is not None
        and isinstance(transition.request_body.value, Ok)
        and transition.request_body.value.ok() is UNRESOLVABLE
    ):
        yield "body", json.dumps(transition.request_body.definition), None

    for parameters in transition.parameters.values():
        for parameter, extracted in parameters.items():
            is_failure, error = _classify_extraction(extracted)
            if is_failure:
                yield parameter, extracted.definition, error


def _extraction_failures(recorder: RecordedScenario, case_id: str, node: CaseNode) -> Iterator[ExtractionFailure]:
    from schemathesis.generation.stateful.state_machine import ExtractionFailure

    transition = node.transition
    if transition is None or transition.is_inferred:
        return

    parent = recorder.cases[transition.parent_id]
    response = recorder.find_response(case_id=parent.value.id)
    # A step follows its parent only after the parent got a response
    assert response is not None
    history = None
    for parameter, expression, error in _extraction_failure_inputs(transition):
        # Built once per transition, and only when it has a failure to report.
        if history is None:
            history = _collect_history(recorder, parent, response)
        yield ExtractionFailure(
            id=transition.id,
            case_id=case_id,
            source=parent.value.operation.label,
            target=node.value.operation.label,
            parameter_name=parameter,
            expression=expression,
            history=history,
            response=response,
            error=error,
        )


def _latest_failing_case_ids(recorder: RecordedScenario) -> dict[Failure, str]:
    # Hypothesis replays the minimal failing input last, so the latest case of each failure is the one to report.
    return {
        check.failure_info.failure: case_id
        for case_id in recorder.cases
        for check in recorder.checks.get(case_id, [])
        if check.failure_info is not None
    }


@dataclass(slots=True)
class Statistic:
    failures: dict[str, dict[str, GroupedFailures]]
    # Each unique failure -> the first case id that found it
    unique_failures_map: dict[Failure, str]

    # Failures the configured baseline already accounts for, and the entries they matched.
    baseline: Baseline | None
    # Identity -> matched entry id.
    known_failures: dict[Identity, str]
    # Identity -> the failure and the check that produced it, known or not.
    observed_failures: dict[Identity, tuple[Failure, str]]

    # Failures `filter_failure` hooks dropped across the run.
    filtered_failures: int

    # Sorted so the report order does not depend on hash randomization.
    extraction_failures: list[ExtractionFailure]

    tested_operations: set[str]
    errored_operations: set[str]
    # Operations whose cases ran but had no applicable checks.
    operations_without_checks: set[str]

    total_cases: int
    cases_with_failures: int
    cases_without_checks: int
    errored_cases: int

    def __init__(self) -> None:
        self.failures = {}
        self.unique_failures_map = {}
        self.baseline = None
        self.known_failures = {}
        self.observed_failures = {}
        self.filtered_failures = 0
        self.extraction_failures = []
        self.tested_operations = set()
        self.errored_operations = set()
        self.operations_without_checks = set()
        self.total_cases = 0
        self.cases_with_failures = 0
        self.cases_without_checks = 0
        self.errored_cases = 0

    @property
    def no_checks_ran(self) -> bool:
        """Cases ran, but no check applied to any of them."""
        return self.cases_without_checks > 0 and not self.tested_operations

    @property
    def total_failures(self) -> int:
        """Failures across every operation and case, each counted once."""
        return sum(len(group.failures) for grouped in self.failures.values() for group in grouped.values())

    def on_scenario_finished(
        self,
        recorder: RecordedScenario,
        *,
        failure_label: Callable[[Case], str] | None = None,
        status: Status | None = None,
    ) -> None:
        # Track failures per-label (may differ from recorder.label when method differs)
        failures_by_label: dict[str, dict[str, GroupedFailures]] = {}

        self.filtered_failures += sum(recorder.filtered_failures.values())

        extraction_failures: set[ExtractionFailure] = set()
        scenario_errored = any(check.status == Status.ERROR for checks in recorder.checks.values() for check in checks)
        # A probe's failures are recorded under its own id, so each reproduces with the probe request,
        # yet they are the outcome of the check that ran on the probe's parent.
        probe_checks: dict[str, list[tuple[str, CheckNode]]] = {}
        for case_id, case in recorder.cases.items():
            if case.is_probe and case.parent_id is not None:
                probe_checks.setdefault(case.parent_id, []).extend(
                    (case_id, check) for check in recorder.checks.get(case_id, [])
                )
        latest_case_ids = _latest_failing_case_ids(recorder) if recorder.shrinks_failures else {}

        for case_id, case in recorder.cases.items():
            if case.is_probe:
                continue
            interaction = recorder.interactions.get(case_id)
            if interaction is not None and interaction.call_outcome is CallOutcome.NOT_SERVED:
                continue
            self.total_cases += 1
            checks = [(case_id, check) for check in recorder.checks.get(case_id, [])]
            checks.extend(probe_checks.get(case_id, []))

            if any(check.status == Status.ERROR for _, check in checks):
                self.errored_cases += 1
                self.errored_operations.add(case.value.operation.label)
                continue

            if not checks:
                if scenario_errored or interaction is None or interaction.response is None:
                    self.errored_cases += 1
                else:
                    self.cases_without_checks += 1
                    self.operations_without_checks.add(case.value.operation.label)
                continue

            if status is not Status.SKIP:
                self.tested_operations.add(case.value.operation.label)
            found: dict[str, list[CheckFailureInfo]] = {}

            for recorded_id, check in checks:
                if check.failure_info is not None:
                    failure = check.failure_info.failure
                    if latest_case_ids.get(failure, recorded_id) != recorded_id:
                        continue

                    identity = failure_identity(failure, check.name)
                    if failure not in self.unique_failures_map and identity not in self.known_failures:
                        self.observed_failures[identity] = (failure, check.name)
                        entry = self.baseline.match(failure, check.name) if self.baseline is not None else None
                        if entry is not None:
                            self.known_failures[identity] = entry.id
                            continue
                        self.unique_failures_map[failure] = recorded_id
                        found.setdefault(recorded_id, []).append(check.failure_info)
                    else:
                        continue

            for recorded_id, infos in found.items():
                failing = recorder.cases[recorded_id].value
                label = report_label(
                    operation_label=failure_label(failing) if failure_label is not None else recorder.label,
                    method=failing.method,
                    path=failing.path,
                    scenario=coverage_scenario(failing),
                )
                group_failures = [info.failure for info in infos]
                failures_by_label.setdefault(label, {})[recorded_id] = GroupedFailures(
                    case_id=recorded_id,
                    code_sample=infos[-1].code_sample,
                    steps=infos[-1].steps,
                    failures=group_failures,
                    response=recorder.interactions[recorded_id].response,
                    auth_identity=failing.auth_identity,
                    earlier_responses=earlier_responses(recorder, group_failures),
                )

            if found:
                self.cases_with_failures += 1

            extraction_failures.update(_extraction_failures(recorder, case_id, case))

        for label, failures in failures_by_label.items():
            for group in failures.values():
                group.failures = sorted(set(group.failures))
            existing = self.failures.get(label, {})
            existing.update(failures)
            self.failures[label] = existing

        if extraction_failures:
            self.extraction_failures = sorted(
                set(self.extraction_failures).union(extraction_failures),
                key=lambda failure: (
                    failure.source,
                    failure.target,
                    failure.id,
                    failure.parameter_name,
                    failure.expression,
                ),
            )

    def record_run_check_failures(self, failures: list[Failure], *, label: str) -> None:
        """Store failures from class-based checks' `after_run`, which are not tied to any case."""
        for failure in failures:
            self.unique_failures_map[failure] = label
        self.failures.setdefault(label, {})[label] = GroupedFailures(
            case_id=None,
            code_sample=None,
            failures=sorted(set(failures)),
            response=None,
        )

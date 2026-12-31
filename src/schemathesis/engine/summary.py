"""Reduction of a finished run into the numbers the SUMMARY block reports."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING

from schemathesis.config import SchemathesisWarning
from schemathesis.core.failures import RUN_CHECKS_LABEL, Severity
from schemathesis.core.output import pluralize
from schemathesis.engine import Status
from schemathesis.engine.run import TESTING_PHASES, PhaseName, PhaseSkipReason

# Each phase's final status and why it was skipped, if it was.
PhaseStatuses = dict[PhaseName, tuple[Status, PhaseSkipReason | None]]

if TYPE_CHECKING:
    from schemathesis.core.statistic import ApiStatistic
    from schemathesis.core.transport import Response
    from schemathesis.engine import StopReason, events
    from schemathesis.engine.statistic import Statistic


@dataclass(slots=True)
class ValidRate:
    """How many positive cases an API accepted, and why the rest were turned away."""

    accepted: int = 0
    # Well-formed, but the addressed resource does not exist.
    unreachable: int = 0
    # Well-formed, but at odds with the current state of the resource.
    conflicts: int = 0
    # Refused on the data itself.
    rejected: int = 0

    @property
    def total(self) -> int:
        return self.accepted + self.unreachable + self.conflicts + self.rejected

    @property
    def rate(self) -> float:
        return self.accepted / self.total if self.total else 0.0

    def add(self, other: ValidRate) -> None:
        self.accepted += other.accepted
        self.unreachable += other.unreachable
        self.conflicts += other.conflicts
        self.rejected += other.rejected


@dataclass(frozen=True, slots=True)
class StateConflict:
    """How an operation refused valid requests over the state of a resource."""

    # The most common status first
    codes: tuple[int, ...]
    # Whether every valid request got one of `codes`
    is_only: bool
    # A response with the most common status
    example: Response | None
    # Whether any of the refused requests had a body
    has_body: bool


@dataclass(slots=True)
class WarningData:
    missing_auth: dict[int, set[str]] = field(default_factory=dict)
    missing_test_data: set[str] = field(default_factory=set)
    # Status codes that told requests to the `missing_test_data` operations that the resource does not exist.
    missing_test_data_codes: set[int] = field(default_factory=set)
    base_url_mismatch: set[str] = field(default_factory=set)
    base_url_suggestion: str | None = None
    auth_flow_suggestion: str | None = None
    validation_mismatch: set[str] = field(default_factory=set)
    missing_deserializer: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    unused_openapi_auth: set[str] = field(default_factory=set)
    unsupported_regex: dict[str, set[str]] = field(default_factory=dict)
    method_not_allowed: set[str] = field(default_factory=set)
    constants_extraction: set[str] = field(default_factory=set)
    unmatched_filter: set[str] = field(default_factory=set)
    unresolvable_reference: dict[str, set[str]] = field(default_factory=dict)
    unsupported_field: dict[str, set[str]] = field(default_factory=dict)
    # Operations whose acceptance rate fell below the configured threshold.
    low_valid_rate: set[str] = field(default_factory=set)
    # Operations that responded mostly with `429 Too Many Requests`.
    rate_limited: set[str] = field(default_factory=set)
    # Operations the server responded to only with statuses saying it does not serve them.
    not_served: set[str] = field(default_factory=set)
    # Operations that never succeeded and refused valid requests mostly over the state of a resource.
    state_conflict: dict[str, StateConflict] = field(default_factory=dict)
    # Dictionary bindings whose entries mostly fail the bound parameter's schema.
    dictionary_mismatch: set[str] = field(default_factory=set)
    # Acceptance counts for every operation and phase, keyed by label then phase, for reporting.
    valid_rates: dict[str, dict[str, ValidRate]] = field(default_factory=dict)
    # Operations the stateful phase sent a request for.
    stateful_exercised: set[str] = field(default_factory=set)
    # Operations where values taken from links always addressed existing resources.
    linked_data_usable: set[str] = field(default_factory=set)
    # Operations some other operation links to; `None` until the run is over and an operation warned.
    linked_operations: set[str] | None = None
    # Operations that appear to produce what each consuming one needs; `None` until an operation warns.
    resource_producers: dict[str, set[str]] | None = None
    # Warned operations that take no parameters and no body, so no value could have been varied.
    parameterless: set[str] = field(default_factory=set)

    @property
    def low_valid_rate_reported(self) -> set[str]:
        """Operations reported for a low rate, minus those a stronger warning already explains.

        An operation rejected outright in one phase may be accepted at times in another; the stricter warning says more.
        """
        return self.low_valid_rate - self.missing_test_data - self.validation_mismatch

    def as_labels(self) -> dict[str, list[str]]:
        """Every warning kind mapped to the affected labels; empty kinds stay present."""
        return {
            SchemathesisWarning.MISSING_AUTH.value: sorted(
                {label for labels in self.missing_auth.values() for label in labels}
            ),
            SchemathesisWarning.BASE_URL_MISMATCH.value: sorted(self.base_url_mismatch),
            SchemathesisWarning.MISSING_TEST_DATA.value: sorted(self.missing_test_data),
            SchemathesisWarning.VALIDATION_MISMATCH.value: sorted(self.validation_mismatch),
            SchemathesisWarning.MISSING_DESERIALIZER.value: sorted(
                {label for group in self.missing_deserializer.values() for label in group}
            ),
            SchemathesisWarning.UNUSED_OPENAPI_AUTH.value: sorted(self.unused_openapi_auth),
            SchemathesisWarning.UNSUPPORTED_REGEX.value: sorted(self.unsupported_regex),
            SchemathesisWarning.METHOD_NOT_ALLOWED.value: sorted(self.method_not_allowed),
            SchemathesisWarning.CONSTANTS_EXTRACTION.value: sorted(self.constants_extraction),
            SchemathesisWarning.UNMATCHED_FILTER.value: sorted(self.unmatched_filter),
            SchemathesisWarning.UNRESOLVABLE_REFERENCE.value: sorted(self.unresolvable_reference),
            SchemathesisWarning.UNSUPPORTED_FIELD.value: sorted(self.unsupported_field),
            SchemathesisWarning.LOW_VALID_RATE.value: sorted(self.low_valid_rate_reported),
            SchemathesisWarning.RATE_LIMITED.value: sorted(self.rate_limited),
            SchemathesisWarning.NOT_SERVED.value: sorted(self.not_served),
            SchemathesisWarning.STATE_CONFLICT.value: sorted(self.state_conflict),
            SchemathesisWarning.DICTIONARY_MISMATCH.value: sorted(self.dictionary_mismatch),
        }

    @property
    def is_empty(self) -> bool:
        return not any(self.as_labels().values())

    @property
    def kind_count(self) -> int:
        return sum(1 for labels in self.as_labels().values() if labels)


@dataclass(slots=True)
class WarningItem:
    text: str
    # Lines shown under the item, e.g. the patterns an operation could not use.
    details: list[str] = field(default_factory=list)
    # Label of the operation the item is about, if any.
    operation: str | None = None


@dataclass(slots=True)
class WarningGroup:
    items: list[WarningItem]
    heading: str | None = None
    # `None` when the tips that apply follow a later group.
    tips: list[str] | None = None


@dataclass(slots=True)
class WarningBlock:
    title: str
    count: int
    entity: str
    # Completes the sentence that starts with the count, e.g. " returned only 401/403 responses".
    suffix: str
    # Terse form of `suffix` for the one-line summary entry, e.g. "returned only 401/403 responses".
    short_suffix: str
    groups: list[WarningGroup]
    # Whether the results may not mean what the verdict says, e.g. every response was 401.
    affects_verdict: bool = False

    @property
    def summary(self) -> str:
        return f"{pluralize(self.count, self.entity)}{self.suffix}"


@dataclass(slots=True)
class OperationsSummary:
    total: int
    selected: int
    tested: int
    errored: int
    skipped: int
    skip_reasons: list[str]


@dataclass(slots=True)
class TestCasesSummary:
    generated: int
    with_failures: int
    unique_failures: int
    without_checks: int
    errored: int


@dataclass(slots=True)
class FailureSummary:
    # `Failure` subclass name; the stable identifier to group and filter on.
    type: str
    code: str
    title: str
    severity: Severity
    count: int
    operations: list[str]


@dataclass(slots=True)
class BaselineSummary:
    """How the run lined up with the recorded known failures."""

    known: int
    new: int
    # Entries `--baseline-update` added to the file; `None` when the run did not update it.
    recorded: int | None
    # Entries `--baseline-prune` dropped; `None` when the run did not prune.
    pruned: list[str] | None
    # Entries the run never hit. Not evidence they are fixed - the run may not have reached them.
    unobserved: int
    known_ids: list[str]
    unobserved_ids: list[str]
    # Entries whose `expires` date has passed, so they no longer suppress anything.
    expired_ids: list[str]
    # Why the run could not save the baseline file; `None` when it saved it or had nothing to save.
    write_error: str | None


@dataclass(slots=True)
class ErrorSummary:
    title: str
    count: int
    operations: list[str]


@dataclass(slots=True)
class SummaryData:
    # `None` when the schema never loaded, which is not the same as zero operations.
    operations: OperationsSummary | None
    # Empty for `st fuzz`, which has no phase concept.
    phases: PhaseStatuses
    test_cases: TestCasesSummary
    failures: list[FailureSummary]
    errors: list[ErrorSummary]
    warnings: WarningData
    # `None` when no baseline is configured.
    baseline: BaselineSummary | None
    # Failures dropped by `filter_failure` hooks.
    filtered: int

    @classmethod
    def from_run(
        cls,
        *,
        api_statistic: ApiStatistic | None,
        statistic: Statistic,
        errors: set[events.NonFatalError],
        phases: PhaseStatuses,
        skip_reasons: dict[str, set[str]],
        stop_reason: StopReason | None,
        warnings: WarningData,
        baseline_recorded: int | None = None,
        baseline_pruned: list[str] | None = None,
        baseline_write_error: str | None = None,
        error_phases: tuple[PhaseName, ...] | None = TESTING_PHASES,
    ) -> SummaryData:
        return cls(
            operations=_summarize_operations(
                api_statistic=api_statistic,
                statistic=statistic,
                errors=errors,
                phases=phases,
                skip_reasons=skip_reasons,
                stop_reason=stop_reason,
                error_phases=error_phases,
            )
            if api_statistic is not None
            else None,
            phases=phases,
            test_cases=summarize_test_cases(statistic),
            failures=summarize_failures(statistic),
            errors=summarize_errors(errors),
            warnings=warnings,
            baseline=summarize_baseline(
                statistic, recorded=baseline_recorded, pruned=baseline_pruned, write_error=baseline_write_error
            ),
            filtered=statistic.filtered_failures,
        )


def _summarize_operations(
    *,
    api_statistic: ApiStatistic,
    statistic: Statistic,
    errors: set[events.NonFatalError],
    phases: PhaseStatuses,
    skip_reasons: dict[str, set[str]],
    stop_reason: StopReason | None,
    error_phases: tuple[PhaseName, ...] | None,
) -> OperationsSummary:
    errored = len(
        statistic.errored_operations - statistic.tested_operations
        | {
            error.label
            for error in errors
            # Some API operations may have some tests before they have an error
            if (error_phases is None or error.phase in error_phases)
            and error.label not in statistic.tested_operations
            and error.related_to_operation
        }
    )
    # API operations that are skipped due to fail-fast are counted here as well
    skipped = api_statistic.operations.selected - len(statistic.tested_operations) - errored
    # An operation tested in one phase may have been skipped in another; its reason does not explain
    # the operations counted above, which were never tested at all.
    explained = {label: reasons for label, reasons in skip_reasons.items() if label not in statistic.tested_operations}
    reasons = {reason for values in explained.values() for reason in values}
    # Cases ran, but no selected check applied to them. Operations tested elsewhere are not in the count above.
    without_checks = statistic.operations_without_checks - statistic.tested_operations
    if without_checks:
        reasons.add("No checks ran")
    if skipped > len(explained.keys() | without_checks):
        if stop_reason is None:
            reasons.add("Stopped by an error")
        elif stop_reason.skip_explanation is not None:
            reasons.add(stop_reason.skip_explanation)
        elif any(status == Status.ERROR for status, _ in phases.values()):
            reasons.add("Phase errored")
    return OperationsSummary(
        total=api_statistic.operations.total,
        selected=api_statistic.operations.selected,
        tested=len(statistic.tested_operations),
        errored=errored,
        skipped=skipped,
        skip_reasons=sorted(reasons),
    )


def summarize_baseline(
    statistic: Statistic,
    *,
    recorded: int | None = None,
    pruned: list[str] | None = None,
    write_error: str | None = None,
) -> BaselineSummary | None:
    if statistic.baseline is None:
        return None
    today = date.today()
    observed = set(statistic.known_failures.values())
    known_ids = sorted(observed)
    # Pruned entries are gone from the file, so they do not count as unobserved.
    seen = observed.union(pruned or ())
    unobserved = [entry.id for entry in statistic.baseline.entries if entry.id not in seen]
    return BaselineSummary(
        known=len(statistic.known_failures),
        new=len(statistic.unique_failures_map),
        recorded=recorded,
        pruned=pruned,
        unobserved=len(unobserved),
        known_ids=known_ids,
        unobserved_ids=sorted(unobserved),
        expired_ids=sorted(entry.id for entry in statistic.baseline.entries if entry.is_expired(today)),
        write_error=write_error,
    )


def summarize_test_cases(statistic: Statistic) -> TestCasesSummary:
    # `after_run` checks are not tied to cases, so they are counted in the "Failures" block, not here.
    unique_failures = sum(
        len(group.failures)
        for label, grouped in statistic.failures.items()
        if label != RUN_CHECKS_LABEL
        for group in grouped.values()
    )
    return TestCasesSummary(
        generated=statistic.total_cases,
        with_failures=statistic.cases_with_failures,
        unique_failures=unique_failures,
        without_checks=statistic.cases_without_checks,
        errored=statistic.errored_cases,
    )


def summarize_failures(statistic: Statistic) -> list[FailureSummary]:
    # Grouped by title, matching the terminal. `type` comes from the first failure in each group;
    # titles are derived from the failure class, so the two stay in step.
    groups: dict[str, FailureSummary] = {}
    for label, grouped in statistic.failures.items():
        for entry in grouped.values():
            for failure in entry.failures:
                group = groups.get(failure.title)
                if group is None:
                    group = FailureSummary(
                        type=failure.__class__.__name__,
                        code=failure.code,
                        title=failure.title,
                        severity=failure.severity,
                        count=0,
                        operations=[],
                    )
                    groups[failure.title] = group
                group.count += 1
                # Run-level checks are not tied to an API operation.
                if label != RUN_CHECKS_LABEL and label not in group.operations:
                    group.operations.append(label)
    for group in groups.values():
        group.operations.sort()
    return sorted(groups.values(), key=lambda group: (group.severity, group.title))


def summarize_errors(errors: set[events.NonFatalError]) -> list[ErrorSummary]:
    groups: dict[str, ErrorSummary] = {}
    for error in errors:
        group = groups.setdefault(error.info.title, ErrorSummary(title=error.info.title, count=0, operations=[]))
        group.count += 1
        if error.related_to_operation and error.label not in group.operations:
            group.operations.append(error.label)
    for group in groups.values():
        group.operations.sort()
    return sorted(groups.values(), key=lambda group: group.title)


def running_time(started_at: float | None, finished: events.EngineFinished | None) -> float | None:
    if finished is not None:
        return finished.running_time
    if started_at is None:
        return None
    return time.time() - started_at

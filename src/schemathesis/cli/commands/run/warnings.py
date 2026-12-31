from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from schemathesis.cli.commands.run.filters import describe_filter
from schemathesis.config import ProjectConfig, SchemathesisWarning, WarningsConfig
from schemathesis.core import SpecificationFeature
from schemathesis.core.errors import RefResolutionError
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.statistic import ApiStatistic
from schemathesis.core.transport import CallOutcome, StatusClass
from schemathesis.engine import Status, events
from schemathesis.engine.recorder import RecordedScenario
from schemathesis.engine.run import UNIT_PHASES, PhaseName
from schemathesis.engine.run.outcomes import (
    OperationResponses,
    aggregate_status_codes,
    is_positive,
    positive_call_outcomes,
    record_operation_responses,
)
from schemathesis.engine.summary import StateConflict, ValidRate, WarningData
from schemathesis.generation.meta import CoveragePhaseData, CoverageScenario
from schemathesis.generation.modes import GenerationMode

if TYPE_CHECKING:
    from schemathesis.cli.context import BaseExecutionContext
    from schemathesis.core.schema_analysis import SchemaWarning
    from schemathesis.schemas import APIOperation, BaseSchema


@dataclass(slots=True)
class StatusCodeStatistic:
    """Statistics about response status codes in a scenario."""

    counts: dict[int, int]
    total: int
    classify_status: Callable[[int], StatusClass]

    @classmethod
    def from_recorder(
        cls,
        recorder: RecordedScenario,
        classify_status: Callable[[int], StatusClass],
        *,
        positive_only: bool = False,
        keep_auth_and_rate_limits: bool = False,
    ) -> StatusCodeStatistic:
        counts = aggregate_status_codes(
            recorder, classify_status, positive_only=positive_only, keep_auth_and_rate_limits=keep_auth_and_rate_limits
        )
        return cls(counts=counts, total=sum(counts.values()), classify_status=classify_status)

    def add(self, other: StatusCodeStatistic) -> None:
        for code, count in other.counts.items():
            self.counts[code] = self.counts.get(code, 0) + count
        self.total += other.total

    def ratio_for(self, status_class: StatusClass) -> float:
        return self._count(status_class) / self.total

    def codes_of(self, status_class: StatusClass) -> list[int]:
        return [code for code in self.counts if self.classify_status(code) is status_class]

    def _count(self, *status_classes: StatusClass) -> int:
        return sum(count for code, count in self.counts.items() if self.classify_status(code) in status_classes)

    def _is_only_4xx_or_internal_error(self) -> bool:
        """Whether all responses are client errors, internal server errors aside."""
        classes = {self.classify_status(code) for code in self.counts}
        return all(status_class.is_client_error for status_class in classes - {StatusClass.INTERNAL_ERROR})

    def _can_warn_about_4xx(self) -> bool:
        if self.total == 0:
            return False
        classes = {self.classify_status(code) for code in self.counts}
        if classes <= {StatusClass.UNAUTHENTICATED, StatusClass.FORBIDDEN, StatusClass.INTERNAL_ERROR}:
            return False
        return self._is_only_4xx_or_internal_error()

    def _is_significant(self, *classes: StatusClass) -> bool:
        """Whether `classes` make up enough client errors, leaving out auth, conflict and rate-limit responses."""
        if not self._can_warn_about_4xx():
            return False
        total = self._count(StatusClass.NOT_FOUND, StatusClass.CLIENT_ERROR, StatusClass.METHOD_NOT_ALLOWED)
        return total > 0 and self._count(*classes) / total >= OTHER_CLIENT_ERRORS_THRESHOLD

    def should_warn_about_missing_test_data(self) -> bool:
        """Whether not-found responses are significant enough to warn about missing test data."""
        return self._is_significant(StatusClass.NOT_FOUND)

    def should_warn_about_validation_mismatch(self) -> bool:
        """Whether 400/422 responses are significant enough to warn about a validation mismatch."""
        return self._is_significant(StatusClass.CLIENT_ERROR, StatusClass.METHOD_NOT_ALLOWED)


@dataclass(slots=True)
class PhaseResponses:
    """Responses to an operation's positive cases across every scenario a phase tested it in."""

    operation: APIOperation | None
    warnings: WarningsConfig
    positive: StatusCodeStatistic
    # Every status positive cases got, auth and rate-limit responses included.
    statuses: StatusCodeStatistic
    generated_positive: bool = False
    accepted: bool = False
    failed: bool = False

    @property
    def all_positive_are_rejected(self) -> bool:
        return self.generated_positive and not self.accepted


AUTH_ERRORS_THRESHOLD = 0.9
RATE_LIMITED_THRESHOLD = 0.9
OTHER_CLIENT_ERRORS_THRESHOLD = 0.1
# Fewer calls than this and the share accepted is noise rather than a rate.
MIN_CALLS_FOR_VALID_RATE = 10


def tells_rejection_reasons(operation: APIOperation | None) -> bool:
    return operation is None or operation.schema.specification.supports_feature(SpecificationFeature.REJECTION_REASONS)


def auth_error_codes(statistic: StatusCodeStatistic, recorder: RecordedScenario) -> tuple[int, ...]:
    """Auth status codes that dominate the scenario."""
    cases = list(recorder.cases.values())
    if len(cases) == 1:
        meta = cases[0].value.meta
        # A scenario that only omits `Authorization` is expected to be rejected.
        if (
            meta is not None
            and isinstance(meta.phase.data, CoveragePhaseData)
            and meta.phase.data.scenario == CoverageScenario.MISSING_PARAMETER
            and meta.phase.data.parameter == "Authorization"
            and meta.phase.data.parameter_location == ParameterLocation.HEADER
        ):
            return ()
    return tuple(
        code
        for status_class in (StatusClass.UNAUTHENTICATED, StatusClass.FORBIDDEN)
        if statistic.ratio_for(status_class) >= AUTH_ERRORS_THRESHOLD
        for code in statistic.codes_of(status_class)
    )


def missing_base_path(operation: APIOperation) -> str | None:
    """The path the schema declares that the configured base URL leaves out, if any.

    `--url` is the full base URL, nothing is merged from the schema; if every request 404s, this is the likely cause.
    """
    schema = operation.schema
    configured = schema.config.base_url
    if configured is None:
        return None
    declared = schema.declared_base_path().rstrip("/")
    if not declared:
        return None
    return declared if not urlsplit(configured).path.rstrip("/").endswith(declared) else None


def takes_input(operation: APIOperation) -> bool:
    """Whether the operation has anything a run could have got wrong."""
    return bool(
        operation.path_parameters or operation.query or operation.headers or operation.cookies or operation.body
    )


def auth_flow_suggestion(schema: BaseSchema) -> str | None:
    """Config that logs in through the sign-up and login operations the schema declares, if any."""
    flow = schema.auth_flow()
    if flow is None or flow.is_auth_provided():
        return None
    snippet = "\n".join(f"    {line}" for line in flow.config_lines())
    return (
        f"{flow.spec.register_operation} and {flow.spec.login_operation} look like a sign-up and login flow. "
        f"Register an account, then add to schemathesis.toml:\n\n{snippet}"
    )


def _schema_warning_recorder(data: WarningData, warning: SchemaWarning) -> Callable[[], None]:
    """How to record a schema-level warning in `data`."""
    label = warning.operation_label
    message = warning.message
    kind = warning.kind
    if kind is SchemathesisWarning.MISSING_DESERIALIZER:
        return partial(_add_by_group, data.missing_deserializer, warning.group, label, message)
    if kind is SchemathesisWarning.UNUSED_OPENAPI_AUTH:
        # Schema-level warning without an operation label
        return partial(data.unused_openapi_auth.add, message)
    if kind is SchemathesisWarning.UNSUPPORTED_REGEX:
        return partial(_add_by_label, data.unsupported_regex, label, message)
    if kind is SchemathesisWarning.UNRESOLVABLE_REFERENCE:
        return partial(_add_by_label, data.unresolvable_reference, label, message)
    if kind is SchemathesisWarning.UNSUPPORTED_FIELD:
        return partial(_add_by_label, data.unsupported_field, label, message)
    if kind is SchemathesisWarning.DICTIONARY_MISMATCH:
        return partial(data.dictionary_mismatch.add, message)
    if kind is SchemathesisWarning.CONSTANTS_EXTRACTION:
        return partial(data.constants_extraction.add, message)
    raise NotImplementedError


def _add_by_label(messages: dict[str, set[str]], label: str | None, message: str) -> None:
    assert label is not None
    messages.setdefault(label, set()).add(message)


def _add_by_group(messages: dict[str, dict[str, set[str]]], group: str | None, label: str | None, message: str) -> None:
    # Missing deserializer warnings always have an operation label and a media type group.
    assert group is not None
    _add_by_label(messages.setdefault(group, {}), label, message)


def any_positive_is_accepted(recorder: RecordedScenario) -> bool:
    """Whether the API served any positive test case; an undocumented method may be served when the operation is not."""
    for case in recorder.cases.values():
        if not is_positive(case):
            continue
        interaction = recorder.interactions.get(case.value.id)
        if interaction is not None and interaction.call_outcome is CallOutcome.ACCEPTED:
            return True
    return any(
        cached.is_positive and cached.call_outcome is CallOutcome.ACCEPTED for cached in recorder.cached_outcomes
    )


def none_served(recorder: RecordedScenario) -> bool:
    """Whether the server responded to every request saying it does not serve the operation."""
    for interaction in recorder.interactions.values():
        if interaction.call_outcome is not CallOutcome.NOT_SERVED:
            return False
    return all(cached.call_outcome is CallOutcome.NOT_SERVED for cached in recorder.cached_outcomes)


def all_positive_are_rejected(recorder: RecordedScenario) -> bool:
    """Whether the scenario generated positive test cases and the API served none of them."""
    has_positive = any(is_positive(case) for case in recorder.cases.values()) or any(
        cached.is_positive for cached in recorder.cached_outcomes
    )
    return has_positive and not any_positive_is_accepted(recorder)


class WarningCollector:
    config: ProjectConfig
    data: WarningData
    # Operations that got past authentication at some point in the run.
    authenticated: set[str]
    # Operations that served positive data at some point in the run.
    served: set[str]
    # Whether a warning configured with `fail-on` was recorded that nothing withdraws later.
    fails: bool
    # Operations whose missing-auth warning is configured with `fail-on`; a later success withdraws them.
    fails_on_auth: set[str]
    # Operations whose missing-test-data warning is configured with `fail-on`; a later success withdraws them.
    fails_on_missing_test_data: set[str]
    # Warnings config of each operation with a valid-input rate, to check the rate once the run is over.
    valid_rate_warning_configs: dict[str, WarningsConfig]
    # Positive responses per operation and phase, to check rejections once the run is over.
    phase_responses: dict[tuple[str, PhaseName], PhaseResponses]
    # Responses per operation in every phase, to check conflicts once the run is over.
    operation_responses: defaultdict[str, OperationResponses]
    # Schema of an operation that lacked test data, to read its links once the run is over.
    schema: BaseSchema | None

    def __init__(self, config: ProjectConfig) -> None:
        self.config = config
        self.data = WarningData()
        self.authenticated = set()
        self.served = set()
        self.fails = False
        self.fails_on_auth = set()
        self.fails_on_missing_test_data = set()
        self.valid_rate_warning_configs = {}
        self.phase_responses = {}
        self.operation_responses = defaultdict(OperationResponses)
        self.schema = None

    def fails_the_run(self) -> bool:
        """Whether a warning configured with `fail-on` still stands."""
        return self.fails or bool(self.fails_on_auth) or bool(self.fails_on_missing_test_data)

    def on_engine_finished(self) -> None:
        # Read only now, since the stateful phase adds inferred links when it starts.
        if self.schema is not None:
            self.data.linked_operations = self.schema.operations_with_incoming_links()
        # One scenario that served positive data cancels the rejection warning for the phase's other scenarios.
        for (label, _), responses in self.phase_responses.items():
            if responses.all_positive_are_rejected:
                self._check_rejections(label, responses)
        self._check_state_conflicts()
        self._check_never_accepted()
        for label in self.data.missing_test_data:
            self.data.missing_test_data_codes |= self.operation_responses[label].not_found_codes
        # A phase can test an operation in several scenarios, so its rate is known only once the run is over.
        for label, phases in self.data.valid_rates.items():
            warnings = self.valid_rate_warning_configs[label]
            if any(
                rate.accepted
                and rate.total >= MIN_CALLS_FOR_VALID_RATE
                and rate.rate < warnings.low_valid_rate.threshold
                for rate in phases.values()
            ):
                self._handle_warning(
                    SchemathesisWarning.LOW_VALID_RATE, partial(self.data.low_valid_rate.add, label), warnings
                )

    def on_startup_warning(self, kind: SchemathesisWarning) -> None:
        if self.config.warnings.should_fail(kind):
            self.fails = True

    def on_scenario_finished(self, ctx: BaseExecutionContext, event: events.ScenarioFinished) -> None:
        if event.phase in UNIT_PHASES:
            self._check_warnings(ctx, event)
        elif (
            event.phase == PhaseName.STATEFUL_TESTING
            and not event.is_final
            and event.status not in (Status.INTERRUPTED, Status.SKIP, None)
        ):
            self._record_stateful_responses(ctx, event)

    def on_setup_warnings(self, event: events.SetupWarnings) -> None:
        """Process schema-level warnings emitted outside of scenarios."""
        for warning in event.warnings:
            self._handle_warning(warning.kind, _schema_warning_recorder(self.data, warning))

    def _check_warnings(self, ctx: BaseExecutionContext, event: events.ScenarioFinished) -> None:
        if event.skip_warning is not None and event.label is not None:
            self._record_skip_warning(ctx, event)
            # Synthetic skip scenarios have no interactions to inspect.
            return

        statistic = StatusCodeStatistic.from_recorder(event.recorder, ctx.classify_status)

        if statistic.total == 0:
            return

        record_operation_responses(event.recorder, ctx.classify_status, self.operation_responses)
        # Warnings that explain why valid input was rejected look only at valid input.
        positive = StatusCodeStatistic.from_recorder(event.recorder, ctx.classify_status, positive_only=True)

        assert event.label is not None
        try:
            operation = ctx.find_operation(event.label)
        except RefResolutionError:
            # Reported elsewhere
            return None

        warnings = self.config.warnings_for(operation=operation)

        accepted = any_positive_is_accepted(event.recorder)
        if accepted:
            self._mark_authenticated(event.recorder.label)
            self._mark_served(event.recorder.label)

        auth_codes = auth_error_codes(statistic, event.recorder)
        self._record_missing_auth(event.recorder.label, auth_codes, operation, warnings)

        if statistic.ratio_for(StatusClass.RATE_LIMITED) >= RATE_LIMITED_THRESHOLD and warnings.should_display(
            SchemathesisWarning.RATE_LIMITED
        ):
            self._handle_warning(
                SchemathesisWarning.RATE_LIMITED,
                lambda: self.data.rate_limited.add(event.recorder.label),
                warnings,
            )

        if warnings.should_display(SchemathesisWarning.NOT_SERVED) and none_served(event.recorder):
            self._handle_warning(
                SchemathesisWarning.NOT_SERVED, lambda: self.data.not_served.add(event.recorder.label), warnings
            )

        generates_positive = (
            GenerationMode.POSITIVE in self.config.generation_for(operation=operation, phase=event.phase.value).modes
        )
        if generates_positive:
            key = (event.recorder.label, event.phase)
            responses = self.phase_responses.get(key)
            if responses is None:
                responses = self.phase_responses[key] = PhaseResponses(
                    operation=operation,
                    warnings=warnings,
                    positive=StatusCodeStatistic(counts={}, total=0, classify_status=ctx.classify_status),
                    statuses=StatusCodeStatistic(counts={}, total=0, classify_status=ctx.classify_status),
                )
            responses.positive.add(positive)
            responses.statuses.add(
                StatusCodeStatistic.from_recorder(
                    event.recorder, ctx.classify_status, positive_only=True, keep_auth_and_rate_limits=True
                )
            )
            responses.generated_positive |= any(is_positive(case) for case in event.recorder.cases.values())
            responses.accepted |= accepted
            responses.failed |= event.status != Status.SUCCESS

        # All positive test cases got 4xx and no failure was found
        if (
            event.status == Status.SUCCESS
            and warnings.should_display(SchemathesisWarning.MISSING_TEST_DATA)
            and generates_positive
            and all_positive_are_rejected(event.recorder)
        ):
            if positive.should_warn_about_missing_test_data():
                self._handle_warning(
                    SchemathesisWarning.MISSING_TEST_DATA,
                    lambda: self._record_missing_test_data(event.recorder.label, operation),
                    warnings,
                )
            # When served and refused requests share a status, only the response bodies tell them apart.
            if (
                operation is not None
                and not auth_codes
                and not operation.schema.specification.supports_feature(SpecificationFeature.STATUS_CODE_ANALYSIS)
            ):
                self._handle_warning(
                    SchemathesisWarning.MISSING_TEST_DATA,
                    lambda: self._record_missing_test_data(event.recorder.label, operation),
                    warnings,
                )

        # Without positive generation, the few positive cases other phases add give no valid-input rate worth reporting.
        if not generates_positive:
            return

        outcomes = positive_call_outcomes(event.recorder)
        if outcomes.total:
            phases = self.data.valid_rates.setdefault(event.recorder.label, {})
            phases.setdefault(event.phase.value, ValidRate()).add(outcomes)
            self.valid_rate_warning_configs[event.recorder.label] = warnings

    def _check_rejections(self, label: str, responses: PhaseResponses) -> None:
        operation = responses.operation
        warnings = responses.warnings
        positive = responses.positive
        # Checked even on failures, unlike the mismatch below: a wrong base URL 404s everything and fails other checks.
        if (
            warnings.should_display(SchemathesisWarning.BASE_URL_MISMATCH)
            and positive.should_warn_about_missing_test_data()
        ):
            # A server that says 410 knows the operation, so the base URL is right.
            missing = missing_base_path(operation) if operation is not None and 410 not in positive.counts else None
            if missing is not None:
                assert operation is not None
                self.data.base_url_suggestion = f"{(operation.schema.config.base_url or '').rstrip('/')}{missing}"
                self._handle_warning(
                    SchemathesisWarning.BASE_URL_MISMATCH, partial(self.data.base_url_mismatch.add, label), warnings
                )
        if (
            not responses.failed
            and tells_rejection_reasons(operation)
            and positive.should_warn_about_validation_mismatch()
        ):
            self._handle_warning(
                SchemathesisWarning.VALIDATION_MISMATCH, partial(self.data.validation_mismatch.add, label), warnings
            )

    def _check_state_conflicts(self) -> None:
        """Warn about operations that refused most valid requests over the state of a resource."""
        self.data.linked_data_usable = {
            label
            for label, responses in self.operation_responses.items()
            if responses.linked_found and not responses.linked_not_found
        }
        for (label, _), phase in self.phase_responses.items():
            responses = self.operation_responses[label]
            if not phase.generated_positive or not responses.is_blocked_by_conflicts:
                continue
            # The resources exist, so test data is not what is missing.
            self._withdraw_missing_test_data(label)
            codes = tuple(code for code, _ in responses.conflicts.most_common())
            conflict = StateConflict(
                codes=codes,
                is_only=not responses.other,
                example=responses.conflict_examples.get(codes[0]),
                has_body=responses.conflicts_with_body,
            )
            self._handle_warning(
                SchemathesisWarning.STATE_CONFLICT,
                partial(self.data.state_conflict.__setitem__, label, conflict),
                phase.warnings,
            )

    def _check_never_accepted(self) -> None:
        """Warn about operations that never accepted a valid request and that no other warning explains."""
        statuses: dict[str, StatusCodeStatistic] = {}
        sources: dict[str, PhaseResponses] = {}
        failed: set[str] = set()
        for (label, _), responses in self.phase_responses.items():
            if label in self.served or not responses.generated_positive:
                continue
            if responses.failed:
                failed.add(label)
            statistic = statuses.get(label)
            if statistic is None:
                classify_status = responses.statuses.classify_status
                statistic = statuses[label] = StatusCodeStatistic(counts={}, total=0, classify_status=classify_status)
                sources[label] = responses
            statistic.add(responses.statuses)
        explained = (
            {label for labels in self.data.missing_auth.values() for label in labels}
            | self.data.rate_limited
            | self.data.missing_test_data
            | self.data.validation_mismatch
            | self.data.base_url_mismatch
            | self.data.not_served
            | self.data.method_not_allowed
            | {label for label, responses in self.operation_responses.items() if responses.is_blocked_by_conflicts}
        )
        for label, statistic in statuses.items():
            if label in explained or not statistic.counts:
                continue
            operation = sources[label].operation
            # Where servers say why they reject a request, the failures cover valid requests they reject.
            if label in failed and tells_rejection_reasons(operation):
                continue
            warnings = sources[label].warnings
            # Rejections add up per warning kind: 401 and 403 together, and every other 4xx together.
            auth_codes = statistic.codes_of(StatusClass.UNAUTHENTICATED) + statistic.codes_of(StatusClass.FORBIDDEN)
            rejections = {
                SchemathesisWarning.MISSING_AUTH: statistic._count(StatusClass.UNAUTHENTICATED, StatusClass.FORBIDDEN),
                SchemathesisWarning.RATE_LIMITED: statistic._count(StatusClass.RATE_LIMITED),
                SchemathesisWarning.MISSING_TEST_DATA: statistic._count(StatusClass.NOT_FOUND),
                SchemathesisWarning.VALIDATION_MISMATCH: statistic._count(
                    StatusClass.CLIENT_ERROR, StatusClass.METHOD_NOT_ALLOWED, StatusClass.CONFLICT
                ),
            }
            kind = max(rejections, key=rejections.__getitem__)
            if not rejections[kind]:
                continue
            if kind is SchemathesisWarning.VALIDATION_MISMATCH and not tells_rejection_reasons(operation):
                kind = SchemathesisWarning.MISSING_TEST_DATA
            if kind is SchemathesisWarning.MISSING_AUTH:
                self._record_missing_auth(label, auth_codes, operation, warnings)
            elif kind is SchemathesisWarning.RATE_LIMITED:
                self._handle_warning(kind, partial(self.data.rate_limited.add, label), warnings)
            elif kind is SchemathesisWarning.MISSING_TEST_DATA:
                self._handle_warning(kind, partial(self._record_missing_test_data, label, operation), warnings)
            else:
                self._handle_warning(kind, partial(self.data.validation_mismatch.add, label), warnings)

    def _record_missing_auth(
        self, label: str, status_codes: Iterable[int], operation: APIOperation | None, warnings: WarningsConfig
    ) -> None:
        if not warnings.should_display(SchemathesisWarning.MISSING_AUTH) or label in self.authenticated:
            return
        for status_code in status_codes:
            self.data.missing_auth.setdefault(status_code, set()).add(label)
            if self.data.auth_flow_suggestion is None and operation is not None:
                self.data.auth_flow_suggestion = auth_flow_suggestion(operation.schema)
            if warnings.should_fail(SchemathesisWarning.MISSING_AUTH):
                self.fails_on_auth.add(label)

    def _record_missing_test_data(self, label: str, operation: APIOperation | None) -> None:
        """Record the operation, capturing the link graph the first time one warns."""
        if label in self.served:
            return
        if operation is not None:
            self.schema = operation.schema
            if self.data.resource_producers is None:
                self.data.resource_producers = operation.schema.resource_producers()
            if not takes_input(operation):
                self.data.parameterless.add(label)
        self.data.missing_test_data.add(label)

    def _mark_authenticated(self, label: str) -> None:
        """Take an operation out of the auth warning, and keep it out for the rest of the run."""
        self.authenticated.add(label)
        self.fails_on_auth.discard(label)
        for status_code, labels in list(self.data.missing_auth.items()):
            labels.discard(label)
            if not labels:
                del self.data.missing_auth[status_code]

    def _mark_served(self, label: str) -> None:
        """Take an operation out of the missing-test-data warning, and keep it out for the rest of the run."""
        self.served.add(label)
        self._withdraw_missing_test_data(label)

    def _withdraw_missing_test_data(self, label: str) -> None:
        self.data.missing_test_data.discard(label)
        self.fails_on_missing_test_data.discard(label)

    def _handle_warning(
        self, kind: SchemathesisWarning, record_callback: Callable[[], None], warnings: WarningsConfig | None = None
    ) -> None:
        """Handle a warning by checking display/fail config and recording it."""
        if warnings is None:
            warnings = self.config.warnings
        if not warnings.should_display(kind):
            return
        already_missing = set(self.data.missing_test_data)
        record_callback()
        if warnings.should_fail(kind):
            if kind is SchemathesisWarning.MISSING_TEST_DATA:
                # Only operations recorded under this config fail the run; others may not set `fail-on`.
                self.fails_on_missing_test_data.update(self.data.missing_test_data - already_missing)
            else:
                self.fails = True

    def _record_skip_warning(self, ctx: BaseExecutionContext, event: events.ScenarioFinished) -> None:
        """Record a warning surfaced via a supervisor-driven scenario skip."""
        assert event.skip_warning is not None
        assert event.label is not None
        operation = ctx.find_operation(event.label)
        warnings = self.config.warnings_for(operation=operation)
        if event.skip_warning is SchemathesisWarning.METHOD_NOT_ALLOWED and warnings.should_display(
            SchemathesisWarning.METHOD_NOT_ALLOWED
        ):
            self.data.method_not_allowed.add(event.label)
            if warnings.should_fail(SchemathesisWarning.METHOD_NOT_ALLOWED):
                self.fails = True
        elif event.skip_warning is SchemathesisWarning.NOT_SERVED:
            self._handle_warning(
                SchemathesisWarning.NOT_SERVED, partial(self.data.not_served.add, event.label), warnings
            )

    def on_unmatched_filters(self, statistic: ApiStatistic) -> None:
        """Record filter expressions that no operation matched."""
        for entry in statistic.unmatched_filters:
            message = describe_filter(entry)
            if entry.suggestion is not None:
                message += f" (did you mean {entry.suggestion!r}?)"
            self._handle_warning(SchemathesisWarning.UNMATCHED_FILTER, partial(self.data.unmatched_filter.add, message))

    def _record_stateful_responses(self, ctx: BaseExecutionContext, event: events.ScenarioFinished) -> None:
        record_operation_responses(event.recorder, ctx.classify_status, self.operation_responses)
        # Stateful responses that served an operation withdraw its missing-test-data warning
        for key, node in event.recorder.cases.items():
            label = node.value.operation.label
            self.data.stateful_exercised.add(label)
            interaction = event.recorder.interactions.get(key)
            if (
                label in self.data.missing_test_data
                and interaction is not None
                and interaction.call_outcome is CallOutcome.ACCEPTED
            ):
                self._mark_served(label)

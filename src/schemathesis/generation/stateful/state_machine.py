from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Container
from dataclasses import dataclass
from random import Random
from typing import TYPE_CHECKING, Any, ClassVar, Final

import hypothesis
from hypothesis import strategies as st
from hypothesis.errors import InvalidDefinition
from hypothesis.stateful import Rule, RuleBasedStateMachine, RuleStrategy

from schemathesis.auths import reauth_and_replay
from schemathesis.checks import CheckFunction
from schemathesis.core import DEFAULT_MAX_SCENARIO_STEPS
from schemathesis.core.errors import (
    STATEFUL_TESTING_GUIDE_URL,
    InvalidSchema,
    NoLinksFound,
    SerializationNotPossible,
    UnsupportedType,
)
from schemathesis.core.failures import Failure, reported_failures
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.result import Ok, Result
from schemathesis.core.timing import Instant
from schemathesis.core.transport import Response
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.generation import GenerationMode
from schemathesis.generation.case import Case
from schemathesis.generation.hypothesis.reporting import UnsatisfiableSchema
from schemathesis.generation.stateful import STATEFUL_TESTS_LABEL, StatefulCallbackMark, StatefulSchemaMark
from schemathesis.generation.stateful.control import TransitionController, UnbuildableOperationFound

if TYPE_CHECKING:
    import hypothesis
    from hypothesis.internal.conjecture.data import ConjectureData
    from hypothesis.stateful import RuleStrategy
    from hypothesis.strategies._internal.featureflags import FeatureFlags
    from requests.structures import CaseInsensitiveDict

    from schemathesis.checks import CheckResult
    from schemathesis.core.parameters import ContainerName
    from schemathesis.generation.stateful.control import BundleTransitions, Transitions
    from schemathesis.hooks import HookContext
    from schemathesis.schemas import APIOperation, BaseSchema


DEFAULT_STATE_MACHINE_SETTINGS = hypothesis.settings(
    phases=[hypothesis.Phase.generate],
    deadline=None,
    stateful_step_count=DEFAULT_MAX_SCENARIO_STEPS,
    suppress_health_check=list(hypothesis.HealthCheck),
)

# Percentage of negative cases per step
NEGATIVE_CASES_PERCENT = 10

# Chance a rule generates a fresh id-typed argument instead of drawing from the bundle, to find bugs with unknown ids.
BASE_EXPLORATION_RATE: Final = 0.15

# Hypothesis looks for an allowed value among slightly fewer than the first 10,000 candidates and gives up after that.
MAX_SEARCHED_RULES: Final = 9_000


def _hidden_unless_pytest_8(excinfo: object) -> bool:
    # pytest 8 crashes rendering a check failure group whose traceback entries are all hidden
    import pytest

    return pytest.version_tuple >= (9,)


class _ScenarioReports:
    """Hands finished scenarios to the report writers, holding failing ones back until Hypothesis finishes.

    Hypothesis replays the minimal failing scenario last, so only the latest scenario of each failure is reported.
    """

    __slots__ = ("_callback", "_failing", "_numbers")

    def __init__(self, callback: Callable[[ScenarioRecorder, float], None]) -> None:
        self._callback = callback
        self._failing: dict[Failure, tuple[int, ScenarioRecorder, float]] = {}
        self._numbers = itertools.count()

    def add(self, recorder: ScenarioRecorder, elapsed: float) -> None:
        number = next(self._numbers)
        failures = [
            check.failure_info.failure
            for checks in recorder.checks.values()
            for check in checks
            if check.failure_info is not None
        ]
        for failure in failures:
            self._failing[failure] = (number, recorder, elapsed)
        if not failures:
            self._callback(recorder, elapsed)

    def flush(self) -> None:
        scenarios = {number: (recorder, elapsed) for number, recorder, elapsed in self._failing.values()}
        for number in sorted(scenarios):
            self._callback(*scenarios[number])


@dataclass
class StepInput:
    case: Case
    transition: Transition | None  # None for initial steps
    # `(location, parameter name)` of each value the link substituted; a `None` name means the whole body.
    # Empty when extraction failed or the transition was skipped to widen coverage of non-stateful inputs.
    applied_parameters: list[tuple[ParameterLocation, str | None]]

    __slots__ = ("case", "transition", "applied_parameters")

    @classmethod
    def initial(cls, case: Case) -> StepInput:
        return cls(case=case, transition=None, applied_parameters=[])

    @property
    def is_applied(self) -> bool:
        if self.transition is not None and not self.transition.parameters and self.transition.request_body is None:
            return True
        return bool(self.applied_parameters)


@dataclass
class Transition:
    # ID of the transition (e.g. link name)
    id: str
    parent_id: str
    is_inferred: bool
    parameters: dict[ContainerName, dict[str, ExtractedParam]]
    request_body: ExtractedParam | None

    __slots__ = ("id", "parent_id", "is_inferred", "parameters", "request_body")


@dataclass
class ExtractedParam:
    definition: Any
    value: Result[Any, Exception]
    is_required: bool

    __slots__ = ("definition", "value", "is_required")


@dataclass(frozen=True, slots=True)
class LinkCandidate:
    """Request that a link makes possible with values from an earlier response."""

    target: APIOperation
    # Strategy arguments with the linked values.
    overrides: dict[str, Any]
    transition: Transition


@dataclass
class ExtractionFailure:
    # e.g., "GetUser"
    id: str
    case_id: str
    # e.g., "POST /users"
    source: str
    # e.g., "GET /users/{userId}"
    target: str
    # e.g., "userId"
    parameter_name: str
    # e.g., "$response.body#/id"
    expression: str
    # Earlier cases in the chain with their responses, newest first
    history: list[tuple[Case, Response]]
    # Response that caused the failure
    response: Response
    error: Exception | None

    __slots__ = ("id", "case_id", "source", "target", "parameter_name", "expression", "history", "response", "error")

    def __eq__(self, other: object) -> bool:
        assert isinstance(other, ExtractionFailure)
        return (
            self.source == other.source
            and self.target == other.target
            and self.id == other.id
            and self.parameter_name == other.parameter_name
            and self.expression == other.expression
        )

    def __hash__(self) -> int:
        return hash(
            (
                self.source,
                self.target,
                self.id,
                self.parameter_name,
                self.expression,
            )
        )


@dataclass
class StepOutput:
    response: Response
    case: Case

    __slots__ = ("response", "case")


def normalize_name(name: str) -> str:
    return re.sub(r"\W|^(?=\d)", "_", name).replace("__", "_")


def unique_rule_name(name: str, taken: Container[str]) -> str:
    """Operations differing only in punctuation (`/users` vs `/users/`) normalize alike; keep them separate rules."""
    if name not in taken:
        return name
    suffix = 2
    while f"{name}_{suffix}" in taken:
        suffix += 1
    return f"{name}_{suffix}"


class _ValidRuleFallbackFlags:
    """Rule flags that enable every valid rule when the drawn flags disable all of them.

    Swarm testing disables a random subset of rules per scenario. API state machines usually have only one or two
    rules valid at a step, so a subset that disables all of them would reject the whole scenario.
    """

    __slots__ = ("flags", "rules", "_any_valid_enabled")

    def __init__(self, flags: FeatureFlags, rules: RuleStrategy) -> None:
        self.flags = flags
        self.rules = rules
        self._any_valid_enabled: bool | None = None

    def is_enabled(self, name: str) -> bool:
        if self.flags.is_enabled(name):
            return True
        if self._any_valid_enabled is None:
            self._any_valid_enabled = any(
                self.flags.is_enabled(rule.function.__name__) for rule in self.rules.rules if self.rules.is_valid(rule)
            )
        return not self._any_valid_enabled


class _ValidRulesStrategy(RuleStrategy):
    """Picks each step among the rules valid at that point, however many rules the API has."""

    def do_draw(self, data: ConjectureData) -> tuple[Rule, dict[str, Any]]:
        all_rules = self.rules
        valid = [rule for rule in all_rules if self.is_valid(rule)]
        # Without valid rules, Hypothesis reports the full list in its error.
        if valid:
            _use_rules(self, valid, st.sampled_from(valid))
        try:
            return super().do_draw(data)
        finally:
            self.rules = all_rules


def _use_rules(strategy: RuleStrategy, rules: list[Rule], sampled: st.SearchStrategy[Rule]) -> None:
    strategy.rules = rules
    strategy.rules_strategy = sampled
    # Newer Hypothesis versions also draw rules from this strategy.
    if hasattr(strategy, "_enabled_rules_strategy"):
        strategy._enabled_rules_strategy = sampled.filter(strategy._rule_is_enabled)


def _shuffle_root_rules(strategy: RuleStrategy, machine: type[APIStateMachine], seed: int) -> None:
    """Shuffle the order in which Hypothesis picks scenario-starting rules, keeping every other rule in place.

    Hypothesis's simplest rule choice is the first valid rule, and every suite opens with its simplest scenarios,
    so a fixed order makes one root operation start most scenarios across suites.
    """
    cached = machine.__dict__.get("_shuffled_rules")
    if cached is None or cached[0] != seed:
        ordered = list(strategy.rules)
        positions = [index for index, rule in enumerate(ordered) if rule.function.__name__ in machine.root_rules]
        roots = [ordered[index] for index in positions]
        Random(seed).shuffle(roots)
        for index, rule in zip(positions, roots, strict=True):
            ordered[index] = rule
        cached = (seed, ordered, st.sampled_from(ordered))
        machine._shuffled_rules = cached
    _, ordered, sampled = cached
    _use_rules(strategy, ordered, sampled)


def release_state_machines(*classes: type) -> None:
    """Drop Hypothesis' per-class caches for state machine classes that will not run again."""
    # Both are private to Hypothesis; if either moves, the classes stay cached.
    per_class = getattr(RuleBasedStateMachine, "_setup_state_per_class", None)
    if isinstance(per_class, dict):
        for cls in classes:
            per_class.pop(cls, None)
    setup_for = getattr(RuleStrategy, "_setup_for", None)
    cache_clear = getattr(setup_for, "cache_clear", None)
    if cache_clear is not None:
        # An `lru_cache` cannot drop one key; other live classes recompute their rule list once.
        cache_clear()


class APIStateMachine(RuleBasedStateMachine):
    """State machine that executes API operation sequences based on inferred transitions.

    Generates test scenarios by chaining API operations along spec-specific relationships,
    such as OpenAPI links or GraphQL producer/consumer inference.
    """

    # Shares its name with a `RuleBasedStateMachine` instance attribute; Hypothesis overrides that one.
    bundles: ClassVar[dict[str, CaseInsensitiveDict]]  # type: ignore[misc, assignment]
    schema: BaseSchema
    # Names of rules that can start a scenario.
    root_rules: ClassVar[frozenset[str]] = frozenset()
    # Seeds a shuffle of the root rule order; `None` keeps Hypothesis's order by rule name.
    rule_order_seed: ClassVar[int | None] = None
    _shuffled_rules: ClassVar[tuple[int, list[Rule], st.SearchStrategy[Rule]] | None] = None

    def __init__(self) -> None:
        try:
            super().__init__()
        except InvalidDefinition as exc:
            if "defines no rules" in str(exc):
                suggestion = None
                unusable_bodies = [
                    result.ok().label
                    for result in self.schema.get_all_operations()
                    if isinstance(result, Ok) and result.ok().has_skipped_required_body
                ]
                if not self.schema.statistic.transitions.total:
                    message = "Schema contains no link definitions required for stateful testing"
                elif self.schema.statistic.transitions.selected and unusable_bodies:
                    message = (
                        "Linked operations have required request bodies that could not be parsed:\n\n"
                        + "\n".join(f"  - {label}" for label in unusable_bodies)
                    )
                    suggestion = "Fix the request body schemas of these operations to test their links"
                else:
                    message = "All link definitions required for stateful testing are excluded by filters"
                    suggestion = "Review your endpoint filters to include linked operations"
                message += f"\n\nLearn how to define links: {STATEFUL_TESTING_GUIDE_URL}"
                raise NoLinksFound(message, suggestion) from None
            raise
        rules = self._rules_strategy
        if len(rules.rules) > MAX_SEARCHED_RULES:
            rules = self._rules_strategy = _ValidRulesStrategy(self)
        if self.rule_order_seed is not None and self.root_rules:
            _shuffle_root_rules(rules, type(self), self.rule_order_seed)
        # Hypothesis only calls `is_enabled` on the drawn flags, which the fallback provides.
        rules.enabled_rules_strategy = rules.enabled_rules_strategy.map(
            lambda flags: _ValidRuleFallbackFlags(flags, rules)  # type: ignore[arg-type, return-value]
        )
        self.setup()

    # Hypothesis memoizes the base method with `lru_cache`; this one caches on the class instead.
    @classmethod
    def _to_test_case(cls) -> type:  # type: ignore[override,unused-ignore]
        # Memoized on the class itself: Hypothesis reads `TestCase` whenever it instantiates a machine,
        # and a process-wide cache would keep every state machine class alive.
        cached = cls.__dict__.get("_test_case_class")
        if cached is not None:
            return cached
        from schemathesis.generation.stateful import run_state_machine_as_test

        # `TestCase` is a descriptor that Hypothesis resolves to a `unittest.TestCase` subclass.
        class StateMachineTestCase(RuleBasedStateMachine.TestCase):  # type: ignore[valid-type, misc]
            settings = DEFAULT_STATE_MACHINE_SETTINGS

            def runTest(self) -> None:
                # The pytest plugin attaches a callback that connects this class to configured report writers
                callback = StatefulCallbackMark.get(self.__class__)
                if callback is not None:
                    reports = _ScenarioReports(callback)

                    # Captures interactions into the recorder, then hands it to the report writers' callback
                    # via schema-scoped hooks.
                    class _Capturing(cls):  # type: ignore[valid-type, misc]
                        def __init__(self) -> None:
                            self._started_at = Instant()
                            super().__init__()
                            _recorder = self.recorder

                            def _on_after_validate(
                                context: HookContext,
                                case: Case,
                                response: Response,
                                results: list[CheckResult],
                            ) -> None:
                                _recorder.record_check_results(case, response, results)

                            self._on_after_validate = _on_after_validate
                            self.schema.hooks.register_hook_with_name(_on_after_validate, "after_validate")

                        def teardown(self) -> None:
                            self.schema.hooks.unregister(self._on_after_validate)
                            elapsed = self._started_at.elapsed
                            reports.add(self.recorder, elapsed)
                            super().teardown()

                    machine: type[APIStateMachine] = _Capturing
                else:
                    machine = cls
                try:
                    with reported_failures():
                        run_state_machine_as_test(machine, settings=self.settings)
                finally:
                    if machine is not cls:
                        reports.flush()
                        release_state_machines(machine)

            runTest.is_hypothesis_test = True  # type: ignore[attr-defined]

        StateMachineTestCase.__name__ = cls.__name__ + ".TestCase"
        StateMachineTestCase.__qualname__ = cls.__qualname__ + ".TestCase"
        StatefulSchemaMark.set(StateMachineTestCase, cls.schema)
        cls._test_case_class = StateMachineTestCase
        return StateMachineTestCase

    def _new_name(self, target: str) -> str:
        target = normalize_name(target)
        # Private Hypothesis method without annotations.
        return super()._new_name(target)  # type: ignore[no-untyped-call]

    # Bundles hold responses keyed by name, not Hypothesis variable references.
    def bundle(self, name: str) -> CaseInsensitiveDict | tuple[()]:  # type: ignore[override]
        # Availability checks should not populate response storage with empty entries.
        return self.bundles.get(name, ())

    def _has_dependent_step(self) -> bool:
        """Whether any rule that takes a value from an earlier step can run."""
        strategy = self._rules_strategy
        return any(rule.bundles and strategy.is_valid(rule) for rule in strategy.rules)

    def _get_target_for_result(self, result: StepOutput) -> str | None:
        raise NotImplementedError

    def _add_result_to_targets(self, targets: tuple[str, ...], result: StepOutput | None) -> None:
        if result is None:
            return
        target = self._get_target_for_result(result)
        if target is not None:
            # Hypothesis <=6.131.15 only; newer versions call `_add_results_to_targets`.
            super()._add_result_to_targets((target,), result)  # type: ignore[misc]

    def _add_results_to_targets(self, targets: tuple[str, ...], results: list[StepOutput | None]) -> None:
        # Hypothesis >6.131.15
        for result in results:
            if result is None:
                continue
            target = self._get_target_for_result(result)
            if target is not None:
                # Private Hypothesis method without annotations.
                super()._add_results_to_targets((target,), [result])  # type: ignore[no-untyped-call]

    @classmethod
    def run(cls, *, settings: hypothesis.settings | None = None) -> None:
        """Execute the state machine test scenarios.

        Args:
            settings: Hypothesis settings for test execution.

        """
        from . import run_state_machine_as_test

        __tracebackhide__ = True
        return run_state_machine_as_test(cls, settings=settings)

    def setup(self) -> None:
        """Called once at the beginning of each test scenario."""

    def teardown(self) -> None:
        """Called once at the end of each test scenario."""

    # To provide the return type in the rendered documentation
    teardown.__doc__ = RuleBasedStateMachine.teardown.__doc__

    def _step(self, input: StepInput) -> StepOutput | None:
        __tracebackhide__ = True
        return self.step(input)

    def step(self, input: StepInput) -> StepOutput:
        __tracebackhide__ = True
        self.before_call(input.case)
        kwargs = self.get_call_kwargs(input.case)
        response = self.call(input.case, **kwargs)
        # Replay before validation so checks see the recovered response, not the stale-token one.
        response = reauth_and_replay(
            input.case, response, self.schema.reauth_state, lambda: self.call(input.case, **kwargs)
        )
        self.after_call(response, input.case)
        self.validate_response(response, input.case, **kwargs)
        return StepOutput(response, input.case)

    def before_call(self, case: Case) -> None:
        """Called before each API operation in the scenario.

        Args:
            case: Test case data for the operation.

        """

    def after_call(self, response: Response, case: Case) -> None:
        """Called after each API operation in the scenario.

        Args:
            response: HTTP response from the operation.
            case: Test case data that was executed.

        """

    def call(self, case: Case, **kwargs: Any) -> Response:
        return case.call(**kwargs)

    def get_call_kwargs(self, case: Case) -> dict[str, Any]:
        """Returns keyword arguments for the API call.

        Args:
            case: Test case being executed.

        Returns:
            Dictionary passed to the `case.call()` method.

        """
        return {}

    def validate_response(
        self, response: Response, case: Case, additional_checks: list[CheckFunction] | None = None, **kwargs: Any
    ) -> None:
        """Validates the API response using configured checks.

        Args:
            response: HTTP response to validate.
            case: Test case that generated the response.
            additional_checks: Extra validation functions to run.
            kwargs: Transport-level keyword arguments.

        Raises:
            FailureGroup: When validation checks fail.

        """
        __tracebackhide__ = True
        case.validate_response(response, additional_checks=additional_checks, transport_kwargs=kwargs)


class RecordingStateMachine(APIStateMachine):
    """Records every step of a scenario so stateful checks can look up earlier cases and responses."""

    _transitions: ClassVar[Transitions]
    # Labels of operations whose rules start a chain without data from earlier steps.
    _root_labels: ClassVar[frozenset[str]] = frozenset()

    def __init__(self) -> None:
        self.control = TransitionController(self._transitions, self._root_labels)
        self.recorder = ScenarioRecorder(label=STATEFUL_TESTS_LABEL, config=self.schema.config.output)
        super().__init__()

    def _record_and_send(self, step_input: StepInput) -> StepOutput | None:
        """Send one step; `None` when an identical input already passed and the step is skipped."""
        __tracebackhide__ = True
        transition = step_input.transition
        self.recorder.record_case(
            parent_id=transition.parent_id if transition is not None else None,
            case=step_input.case,
            transition=transition,
            is_transition_applied=transition is not None and step_input.is_applied,
        )
        self.control.record_step(step_input, self.recorder)
        return APIStateMachine._step(self, input=step_input)

    def after_call(self, response: Response, case: Case) -> None:
        # Always record responses so stateful checks can look up prior responses
        self.recorder.record_response(case_id=case.id, response=response)

    def validate_response(
        self,
        response: Response,
        case: Case,
        additional_checks: list[CheckFunction] | None = None,
        **kwargs: Any,
    ) -> None:
        __tracebackhide__ = _hidden_unless_pytest_8
        case.validate_response(
            response,
            additional_checks=additional_checks,
            transport_kwargs=kwargs or None,
            recorder=self.recorder,
        )


def cases_in_modes(strategies: dict[GenerationMode, st.SearchStrategy[Case]]) -> st.SearchStrategy[Case]:
    """Cases for one step from strategies by their mode, mostly valid ones if there are both."""
    if len(strategies) == 1:
        return next(iter(strategies.values()))
    return _mixed_mode_case(strategies)


@st.composite
def _mixed_mode_case(draw: st.DrawFn, strategies: dict[GenerationMode, st.SearchStrategy[Case]]) -> Case:
    if draw(st.integers(min_value=0, max_value=99)) < NEGATIVE_CASES_PERCENT:
        return draw(strategies[GenerationMode.NEGATIVE])
    return draw(strategies[GenerationMode.POSITIVE])


def draw_step_case(
    draw: Callable[[st.SearchStrategy[Case]], Case],
    strategy: st.SearchStrategy[Case],
    operation: APIOperation,
    machine: RecordingStateMachine | None = None,
) -> Case:
    """Draw a case for a step of `machine`, by default the one that is running."""
    try:
        return draw(strategy)
    except (InvalidSchema, UnsatisfiableSchema, SerializationNotPossible, UnsupportedType) as exc:
        running: object = draw(st.runner(default=None)) if machine is None else machine
        # When the run records such operations, it reports this one and continues without it
        if isinstance(running, RecordingStateMachine) and running.control.drop_unbuildable(operation, exc):
            raise UnbuildableOperationFound from exc
        raise


class BundleStateMachine(RecordingStateMachine):
    """State machine whose rules pass values from earlier responses to later requests through Hypothesis bundles."""

    _transitions: ClassVar[BundleTransitions]

    def _add_result_to_targets(self, targets: tuple[str, ...], result: Any) -> None:  # pragma: no cover
        # Hypothesis <=6.131.15 only; newer versions call `_add_results_to_targets`.
        RuleBasedStateMachine._add_result_to_targets(self, targets, result)  # type: ignore[attr-defined]

    def _add_results_to_targets(self, targets: tuple[str, ...], results: list[Any]) -> None:
        # Private Hypothesis method without annotations.
        RuleBasedStateMachine._add_results_to_targets(self, targets, results)  # type: ignore[no-untyped-call]

    def _run_case(
        self,
        case: Case,
        *,
        rule_name: str,
        parent_id: str | None,
        applied_parameters: list[tuple[ParameterLocation, str | None]] | None = None,
        linked: dict[str, ExtractedParam] | None = None,
    ) -> StepOutput | None:
        """Send `case` as one step, following its parent when there is one.

        `linked` maps each body field the step took from its parent's response to where it came from, so replay
        can take it again.
        """
        __tracebackhide__ = True
        if parent_id is None:
            return self._record_and_send(StepInput.initial(case))
        transition = Transition(
            id=rule_name,
            parent_id=parent_id,
            is_inferred=False,
            parameters={"body": linked} if linked else {},
            request_body=None,
        )
        applied = applied_parameters or [(ParameterLocation.BODY, name) for name in linked or {}]
        return self._record_and_send(StepInput(case=case, transition=transition, applied_parameters=applied))

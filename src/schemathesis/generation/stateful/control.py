from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.engine.supervisor import SchedulingDirective

if TYPE_CHECKING:
    from requests.structures import CaseInsensitiveDict

    from schemathesis.engine.supervisor import Supervisor
    from schemathesis.generation.stateful.state_machine import StepInput
    from schemathesis.schemas import APIOperation


class _Endpoint(Protocol):
    @property
    def label(self) -> str: ...  # pragma: no cover


class _Edge(Protocol):
    @property
    def source(self) -> _Endpoint: ...  # pragma: no cover

    @property
    def target(self) -> _Endpoint: ...  # pragma: no cover


class _OperationTransitions(Protocol):
    @property
    def incoming(self) -> Sequence[_Edge]: ...  # pragma: no cover

    @property
    def outgoing(self) -> Sequence[_Edge]: ...  # pragma: no cover


class Transitions(Protocol):
    """Spec-agnostic transition graph contract."""

    @property
    def operations(self) -> Mapping[str, _OperationTransitions]: ...  # pragma: no cover

    def producer_labels_for_bundle(self, bundle_name: str) -> Iterable[str]:  # pragma: no cover
        """Yield operation labels that emit values into the named bundle."""
        ...


@dataclass(slots=True)
class TransitionEndpoint:
    label: str


@dataclass(slots=True)
class TransitionEdge:
    source: TransitionEndpoint
    target: TransitionEndpoint


@dataclass(slots=True)
class OperationTransitions:
    incoming: list[TransitionEdge] = field(default_factory=list)
    outgoing: list[TransitionEdge] = field(default_factory=list)


@dataclass(slots=True)
class BundleTransitions:
    """Transition graph of a state machine that passes values between operations through bundles."""

    operations: dict[str, OperationTransitions]
    # Bundle name -> producer operation labels emitting into that bundle.
    bundle_sources: dict[str, list[str]]

    def producer_labels_for_bundle(self, bundle_name: str) -> Iterator[str]:
        yield from self.bundle_sources.get(bundle_name, ())


# An interrupt, so Hypothesis neither records nor replays the scenario that raised it.
class UnbuildableOperationFound(KeyboardInterrupt):
    """Ends the suite once an operation whose data cannot be generated is left out, so later suites never draw it."""


# Never limit a source to fewer calls: two are enough to catch double-click issues
MIN_OPERATIONS_PER_SOURCE_LIMIT = 2
# A root is always allowed up to this many calls, e.g. active users in the system
UNCONDITIONAL_CALLS_PER_ROOT = 2


def _scenario_step_count() -> int:
    """Steps per scenario configured for the Hypothesis run that creates the state machine."""
    import hypothesis

    # A running Hypothesis test exposes its own settings as the default ones.
    current = hypothesis.settings.default
    # Hypothesis always has a loaded profile.
    assert current is not None
    return current.stateful_step_count


def _get_max_operations_per_source(transitions: Transitions) -> int:
    """Global per-source call limit, sized to diversify the API calls a scenario makes."""
    sources = len(transitions.operations)

    if sources == 0:
        return MIN_OPERATIONS_PER_SOURCE_LIMIT

    return max(MIN_OPERATIONS_PER_SOURCE_LIMIT, _scenario_step_count() // sources)


@dataclass
class TransitionController:
    __slots__ = (
        "transitions",
        "roots",
        "max_operations_per_source",
        "statistic",
        "productive_roots",
        "supervisor",
        "unbuildable",
    )

    def __init__(self, transitions: Transitions, roots: Collection[str]) -> None:
        self.transitions = transitions
        # Labels of operations that can start a chain without data from earlier steps
        self.roots = roots
        self.max_operations_per_source = _get_max_operations_per_source(transitions)
        # source -> derived API calls
        self.statistic: dict[str, dict[str, Counter[str]]] = {}
        # Roots whose responses gave later steps a value to use in this scenario
        self.productive_roots: set[str] = set()
        # Set by the engine so transitions to operations with a SKIP verdict are filtered out.
        self.supervisor: Supervisor | None = None
        # Optional engine-side record of operations whose data cannot be generated, by label; they are never scheduled.
        self.unbuildable: dict[str, tuple[APIOperation, Exception]] | None = None

    def is_unbuildable(self, label: str) -> bool:
        return self.unbuildable is not None and label in self.unbuildable

    def _is_skipped(self, label: str) -> bool:
        if self.is_unbuildable(label):
            return True
        return self.supervisor is not None and self.supervisor.verdict(label).directive is SchedulingDirective.SKIP

    def drop_unbuildable(self, operation: APIOperation, error: Exception) -> bool:
        """Stop scheduling an operation whose data cannot be generated; `False` when nothing records such errors."""
        if self.unbuildable is None:
            return False
        self.unbuildable[operation.label] = (operation, error)
        return True

    def record_step(self, input: StepInput, recorder: ScenarioRecorder) -> None:
        case = input.case

        if (
            case.operation.label in self.transitions.operations
            and self.transitions.operations[case.operation.label].outgoing
        ):
            # Operations with outgoing transitions count as sources
            entry = self.statistic.setdefault(input.case.operation.label, {})
            entry[input.case.id] = Counter()

        if input.transition is not None:
            parent = recorder.cases[input.transition.parent_id]
            source = parent.value.operation.label
            case_id = parent.value.id

            if source in self.statistic and case_id in self.statistic[source]:
                self.statistic[source][case_id][case.operation.label] += 1

    def record_productive_root(self, label: str) -> None:
        """Record that a root call returned data that later steps can use."""
        self.productive_roots.add(label)

    def _root_calls(self, label: str) -> int:
        return len(self.statistic.get(label, {}))

    def allow_root_transition(
        self, source: str, bundles: dict[str, CaseInsensitiveDict], has_dependent_step: Callable[[], bool]
    ) -> bool:
        if self._is_skipped(source):
            return False
        if self._root_calls(source) < UNCONDITIONAL_CALLS_PER_ROOT:
            return True

        # If all non-root operations are blocked, then allow root ones to make progress
        history: set[str] = set()
        for name, values in bundles.items():
            if values:
                history.update(self.transitions.producer_labels_for_bundle(name))
        has_open_transition = any(
            incoming.source.label in history and self.allow_transition(incoming.source.label, incoming.target.label)
            for transitions in self.transitions.operations.values()
            for incoming in transitions.incoming
        )
        available = [root for root in self.roots if not self._is_skipped(root)]
        has_new_root = any(self._root_calls(root) < UNCONDITIONAL_CALLS_PER_ROOT for root in available)
        # An open transition may still be impossible, e.g. if it also needs a value that no response has returned
        if has_open_transition and (has_new_root or has_dependent_step()):
            return False
        if source in self.productive_roots:
            return True
        # Calling a root again after it gave later steps nothing tends to repeat the same dead end,
        # so prefer any other root and spread calls evenly once every root is in that state.
        if has_new_root or any(root in self.productive_roots for root in available):
            return False
        return self._root_calls(source) == min(self._root_calls(root) for root in available)

    def allow_transition(self, source: str, target: str) -> bool:
        if self._is_skipped(target):
            return False
        existing = self.statistic.get(source, {})
        total = sum(metric.get(target, 0) for metric in existing.values())
        return total < self.max_operations_per_source

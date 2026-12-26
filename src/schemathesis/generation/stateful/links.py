"""State machine that sends values from responses of some operations in request bodies of others."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from hypothesis import strategies as st
from hypothesis.stateful import Bundle, MultipleResults, multiple, precondition, rule

from schemathesis.core import NOT_SET
from schemathesis.core.errors import NoLinksFound
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.result import Ok
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis import add_database_key
from schemathesis.generation.meta import TestPhase
from schemathesis.generation.stateful.control import (
    BundleTransitions,
    OperationTransitions,
    TransitionEdge,
    TransitionEndpoint,
)
from schemathesis.generation.stateful.state_machine import (
    BundleStateMachine,
    ExtractedParam,
    LinkCandidate,
    Transition,
    cases_in_modes,
    draw_step_case,
    normalize_name,
    unique_rule_name,
)

if TYPE_CHECKING:
    from schemathesis.core.jsonschema.types import JsonValue
    from schemathesis.generation.case import Case
    from schemathesis.generation.feedback import FeedbackSources
    from schemathesis.generation.stateful.state_machine import StepOutput
    from schemathesis.schemas import APIOperation, BaseSchema


@dataclass(frozen=True, slots=True)
class BodyLink:
    """Request body fields of `target` filled with response fields of `source`."""

    # Operation labels; an operation linked to itself repeats its own request with the new value.
    source: str
    target: str
    # Name in generated bodies of the target -> where the response has the value, as `resolve_link_value` reads it.
    fields: dict[str, str]


@dataclass(frozen=True, slots=True)
class LinkedField:
    """Value a link takes from a response."""

    # Where the response has it, as `resolve_link_value` reads it, so replay can take it again.
    definition: str
    value: JsonValue


# Links take values from this many first items of a returned list.
MAX_LINKED_ITEMS = 10
# The range is fixed, as a repeated scenario can return lists of other lengths.
_ITEM_POSITIONS = st.integers(min_value=0, max_value=MAX_LINKED_ITEMS - 1)


def link_candidate(
    link: BodyLink, target: APIOperation, *, parent: Case, body: Any, linked: Mapping[str, LinkedField]
) -> LinkCandidate:
    """Request that follows `link` with `body`, which has `linked` values from the response to `parent`."""
    transition = Transition(
        id=f"{link.source} -> {link.target}",
        parent_id=parent.id,
        is_inferred=False,
        parameters={"body": _extracted_fields(linked)},
        request_body=None,
    )
    return LinkCandidate(target=target, overrides={"body": body}, transition=transition)


def _extracted_fields(linked: Mapping[str, LinkedField]) -> dict[str, ExtractedParam]:
    return {
        name: ExtractedParam(definition=field.definition, value=Ok(field.value), is_required=True)
        for name, field in linked.items()
    }


class LinkedBodyStateMachine(BundleStateMachine):
    """State machine whose steps follow `BodyLink`s."""

    def _produce(self, output: StepOutput | None, fields: tuple[str, ...]) -> MultipleResults[StepOutput]:
        if output is None or not self.schema.linked_items({field: field for field in fields}, output):
            return multiple()
        return multiple(output)


def usable_links(
    operations: Mapping[str, APIOperation], links: Sequence[BodyLink], *, allows_negative: bool
) -> list[BodyLink]:
    """Links between operations that the stateful phase can send requests to."""
    usable = {label for label, operation in operations.items() if _modes_for(operation, allows_negative)}
    return [link for link in links if link.source in usable and link.target in usable]


def _modes_for(operation: APIOperation, allows_negative: bool) -> list[GenerationMode]:
    """Modes of the requests to `operation`; none if only negative ones are configured and there are none to send."""
    generation = operation.schema.config.generation_for(operation=operation, phase=TestPhase.STATEFUL.value)
    return [mode for mode in generation.modes if mode.is_positive or allows_negative]


def create_linked_body_state_machine(
    schema: BaseSchema,
    operations: Mapping[str, APIOperation],
    links: Sequence[BodyLink],
    feedback: FeedbackSources | None,
    *,
    # Whether the specification has requests that break the schema.
    allows_negative: bool,
) -> type[LinkedBodyStateMachine]:
    """State machine with a rule for each source operation and for each link; `operations` are keyed by label."""
    links = usable_links(operations, links, allows_negative=allows_negative)
    if not links:
        raise NoLinksFound(
            f"Stateful testing sends only valid requests to {schema.specification.name} operations",
            "Set the generation mode of linked operations to `positive` or `all`",
        )
    # Source label -> response fields its links read, in link order and without repeats.
    fields_by_source: dict[str, dict[str, None]] = {}
    for link in links:
        fields_by_source.setdefault(link.source, {}).update(dict.fromkeys(link.fields.values()))
    source_fields = {label: tuple(fields) for label, fields in fields_by_source.items()}
    bundles = {label: Bundle(f"{label}.produced") for label in source_fields}
    transitions = BundleTransitions(
        operations={label: OperationTransitions() for label in operations},
        bundle_sources={bundle.name: [label] for label, bundle in bundles.items()},
    )
    attrs: dict[str, object] = {
        "schema": schema,
        "_transitions": transitions,
        "_root_labels": frozenset(source_fields),
    }
    strategies = {
        label: _case_strategy(operation, _modes_for(operation, allows_negative), feedback)
        for label, operation in operations.items()
    }
    root_rules = []
    for label, fields in source_fields.items():
        attrs[bundles[label].name] = bundles[label]
        name = unique_rule_name(normalize_name(label), attrs)
        attrs[name] = _root_rule(name, operations[label], fields, bundles[label], strategies[label])
        root_rules.append(name)
    attrs["root_rules"] = frozenset(root_rules)
    for link in links:
        edge = TransitionEdge(source=TransitionEndpoint(link.source), target=TransitionEndpoint(link.target))
        transitions.operations[link.source].outgoing.append(edge)
        transitions.operations[link.target].incoming.append(edge)
        name = unique_rule_name(normalize_name(f"{link.source}_to_{link.target}"), attrs)
        attrs[name] = _link_rule(
            name,
            link,
            operations[link.target],
            bundles[link.source],
            bundles.get(link.target),
            source_fields,
            strategies[link.target],
        )
    machine = type(LinkedBodyStateMachine.__name__, (LinkedBodyStateMachine,), attrs)
    add_database_key(machine, "\n".join(attrs))
    return machine


def _case_strategy(
    operation: APIOperation, modes: list[GenerationMode], feedback: FeedbackSources | None
) -> st.SearchStrategy[Case]:
    # Built on the first draw, so an operation whose schema is invalid does not affect the others.
    return st.deferred(
        lambda: cases_in_modes(
            {
                mode: operation.as_strategy(generation_mode=mode, phase=TestPhase.STATEFUL, feedback=feedback)
                for mode in modes
            }
        )
    )


def _root_rule(
    rule_name: str,
    operation: APIOperation,
    fields: tuple[str, ...],
    target: Bundle,
    strategy: st.SearchStrategy[Case],
) -> Callable[..., MultipleResults[StepOutput]]:
    label = operation.label

    def body(self: LinkedBodyStateMachine, data: st.DataObject) -> MultipleResults[StepOutput]:
        case = draw_step_case(data.draw, strategy, operation, self)
        output = self._run_case(case, rule_name=rule_name, parent_id=None)
        result = self._produce(output, fields)
        if result.values:
            self.control.record_productive_root(label)
        return result

    def allowed(self: LinkedBodyStateMachine) -> bool:
        return self.control.allow_root_transition(label, self.bundles, self._has_dependent_step)

    body.__name__ = rule_name
    return precondition(allowed)(rule(target=target, data=st.data())(body))


def _link_rule(
    rule_name: str,
    link: BodyLink,
    operation: APIOperation,
    source: Bundle,
    target: Bundle | None,
    source_fields: dict[str, tuple[str, ...]],
    strategy: st.SearchStrategy[Case],
) -> Callable[..., MultipleResults[StepOutput] | None]:
    # E.g. a page token is only valid with the arguments of the request that got it.
    repeats_request = link.source == link.target

    def call(self: LinkedBodyStateMachine, data: st.DataObject, parent: StepOutput) -> StepOutput | None:
        position = data.draw(_ITEM_POSITIONS)
        items = self.schema.linked_items(link.fields, parent)
        if not items:
            return None
        linked = items[position % len(items)]
        case = draw_step_case(data.draw, strategy, operation, self)
        if repeats_request:
            case.body = parent.case.body
        for name, field in linked.items():
            self.schema.write_link_value(case, ParameterLocation.BODY, name, NOT_SET, field.value)
        return self._run_case(case, rule_name=rule_name, parent_id=parent.case.id, linked=_extracted_fields(linked))

    def allowed(self: LinkedBodyStateMachine) -> bool:
        return self.control.allow_transition(link.source, link.target)

    if target is None:

        def consume(self: LinkedBodyStateMachine, data: st.DataObject, parent: StepOutput) -> None:
            call(self, data, parent)

        consume.__name__ = rule_name
        return precondition(allowed)(rule(data=st.data(), parent=source)(consume))

    def forward(self: LinkedBodyStateMachine, data: st.DataObject, parent: StepOutput) -> MultipleResults[StepOutput]:
        return self._produce(call(self, data, parent), source_fields[link.target])

    forward.__name__ = rule_name
    return precondition(allowed)(rule(target=target, data=st.data(), parent=source)(forward))

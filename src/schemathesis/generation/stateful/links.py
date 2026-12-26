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
from schemathesis.core.transforms import UNRESOLVABLE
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
    draw_step_case,
    normalize_name,
    unique_rule_name,
)

if TYPE_CHECKING:
    from schemathesis.core import Body, NotSet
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
class ProducedValues:
    """Values a call returned for later steps, with the request that got them."""

    case_id: str
    body: Body | NotSet
    # Source field -> value.
    values: dict[str, object]


def link_candidate(
    link: BodyLink, target: APIOperation, *, parent: Case, body: Any, values: Mapping[str, object]
) -> LinkCandidate:
    """Request that follows `link` with `body`, where `values` come from the response to `parent`."""
    transition = Transition(
        id=f"{link.source} -> {link.target}",
        parent_id=parent.id,
        is_inferred=False,
        parameters={"body": _extracted_fields(link, values)},
        request_body=None,
    )
    return LinkCandidate(target=target, overrides={"body": body}, transition=transition)


def _extracted_fields(link: BodyLink, values: Mapping[str, object]) -> dict[str, ExtractedParam]:
    """`values` with their places in the parent's response, so replay can take them again."""
    return {
        name: ExtractedParam(definition=link.fields[name], value=Ok(value), is_required=True)
        for name, value in values.items()
    }


class LinkedBodyStateMachine(BundleStateMachine):
    """State machine whose steps follow `BodyLink`s."""

    def _produce(self, output: StepOutput | None, fields: tuple[str, ...]) -> MultipleResults[ProducedValues]:
        if output is None:
            return multiple()
        values = {
            field: value
            for field in fields
            if (value := self.schema.resolve_link_value(field, output, NOT_SET)) is not UNRESOLVABLE
        }
        if not values:
            return multiple()
        return multiple(ProducedValues(case_id=output.case.id, body=output.case.body, values=values))


def usable_links(operations: Mapping[str, APIOperation], links: Sequence[BodyLink]) -> list[BodyLink]:
    """Links between operations that take valid requests in the stateful phase, the only ones it can send to them."""
    usable = {label for label, operation in operations.items() if not _is_negative_only(operation)}
    return [link for link in links if link.source in usable and link.target in usable]


def _is_negative_only(operation: APIOperation) -> bool:
    generation = operation.schema.config.generation_for(operation=operation, phase=TestPhase.STATEFUL.value)
    return generation.modes == [GenerationMode.NEGATIVE]


def create_linked_body_state_machine(
    schema: BaseSchema,
    operations: Mapping[str, APIOperation],
    links: Sequence[BodyLink],
    feedback: FeedbackSources | None,
) -> type[LinkedBodyStateMachine]:
    """State machine with a rule for each source operation and for each link; `operations` are keyed by label."""
    links = usable_links(operations, links)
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
    root_rules = []
    for label, fields in source_fields.items():
        attrs[bundles[label].name] = bundles[label]
        name = unique_rule_name(normalize_name(label), attrs)
        attrs[name] = _root_rule(name, operations[label], fields, bundles[label], feedback)
        root_rules.append(name)
    attrs["root_rules"] = frozenset(root_rules)
    for link in links:
        edge = TransitionEdge(source=TransitionEndpoint(link.source), target=TransitionEndpoint(link.target))
        transitions.operations[link.source].outgoing.append(edge)
        transitions.operations[link.target].incoming.append(edge)
        name = unique_rule_name(normalize_name(f"{link.source}_to_{link.target}"), attrs)
        attrs[name] = _link_rule(
            name, link, operations[link.target], bundles[link.source], bundles.get(link.target), source_fields, feedback
        )
    machine = type(LinkedBodyStateMachine.__name__, (LinkedBodyStateMachine,), attrs)
    add_database_key(machine, "\n".join(attrs))
    return machine


def _case_strategy(operation: APIOperation, feedback: FeedbackSources | None) -> st.SearchStrategy[Case]:
    # Built on the first draw, so an operation whose schema is invalid does not affect the others.
    return st.deferred(lambda: operation.as_strategy(phase=TestPhase.STATEFUL, feedback=feedback))


def _root_rule(
    rule_name: str, operation: APIOperation, fields: tuple[str, ...], target: Bundle, feedback: FeedbackSources | None
) -> Callable[..., MultipleResults[ProducedValues]]:
    label = operation.label
    strategy = _case_strategy(operation, feedback)

    def body(self: LinkedBodyStateMachine, data: st.DataObject) -> MultipleResults[ProducedValues]:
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
    feedback: FeedbackSources | None,
) -> Callable[..., MultipleResults[ProducedValues] | None]:
    strategy = _case_strategy(operation, feedback)
    # E.g. a page token is only valid with the arguments of the request that got it.
    repeats_request = link.source == link.target

    def call(self: LinkedBodyStateMachine, data: st.DataObject, parent: ProducedValues) -> StepOutput | None:
        values = {name: parent.values[field] for name, field in link.fields.items() if field in parent.values}
        if not values:
            return None
        case = draw_step_case(data.draw, strategy, operation, self)
        if repeats_request:
            case.body = parent.body
        for name, value in values.items():
            self.schema.write_link_value(case, ParameterLocation.BODY, name, NOT_SET, value)
        return self._run_case(
            case, rule_name=rule_name, parent_id=parent.case_id, linked=_extracted_fields(link, values)
        )

    def allowed(self: LinkedBodyStateMachine) -> bool:
        return self.control.allow_transition(link.source, link.target)

    if target is None:

        def consume(self: LinkedBodyStateMachine, data: st.DataObject, parent: ProducedValues) -> None:
            call(self, data, parent)

        consume.__name__ = rule_name
        return precondition(allowed)(rule(data=st.data(), parent=source)(consume))

    def forward(
        self: LinkedBodyStateMachine, data: st.DataObject, parent: ProducedValues
    ) -> MultipleResults[ProducedValues]:
        return self._produce(call(self, data, parent), source_fields[link.target])

    forward.__name__ = rule_name
    return precondition(allowed)(rule(target=target, data=st.data(), parent=source)(forward))

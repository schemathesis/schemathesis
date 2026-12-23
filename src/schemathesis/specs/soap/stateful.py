"""Stateful testing for SOAP: response elements of one operation fill request elements of another."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable, Collection
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from hypothesis import strategies as st
from hypothesis.stateful import Bundle, MultipleResults, multiple, precondition, rule
from xmlschema.validators import XsdComplexType, XsdElement, XsdGroup, XsdSimpleType

from schemathesis.core.errors import NoLinksFound
from schemathesis.core.result import Ok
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
    normalize_name,
    unique_rule_name,
)
from schemathesis.specs.soap.converter import content_keys, repeats
from schemathesis.specs.soap.envelope import MalformedEnvelope, read_envelope
from schemathesis.specs.soap.wsdl import local_name

if TYPE_CHECKING:
    from xmlschema.validators import XsdType

    from schemathesis.core import Body, NotSet
    from schemathesis.core.jsonschema.types import JsonValue
    from schemathesis.core.transport import Response
    from schemathesis.generation.feedback import FeedbackSources
    from schemathesis.generation.stateful.state_machine import StepOutput
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.soap.schemas import SoapSchema
    from schemathesis.specs.soap.wsdl import Message, Operation


@dataclass(frozen=True, slots=True)
class SoapLink:
    """A request element of `target` filled with the response element of `source` that has the same name and type."""

    source: str
    target: str
    # Key of the element in generated bodies, and its local name in responses.
    key: str
    # Local names that lead from the response message to the element, joined with `/`.
    path: str


@dataclass(frozen=True, slots=True)
class Produced:
    """Values a call returned for later steps."""

    case_id: str
    # Element key -> value as generated bodies hold it.
    values: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class Member:
    """An element inside a message or a type."""

    # Local name in XML. The key of a repeated declaration differs from it.
    name: str
    type: XsdType
    repeats: bool


def _message_members(operation: Operation, message: Message | None) -> dict[str, Member]:
    """Elements directly inside the only child of a SOAP body, by key."""
    if message is None or message.use != "literal":
        return {}
    if operation.style == "rpc":
        return {
            part.name: Member(part.name, part.type, repeats=False) for part in message.parts if part.type is not None
        }
    if len(message.parts) != 1 or message.parts[0].element is None:
        return {}
    return _type_members(message.parts[0].element.type)


def _type_members(type_: XsdType) -> dict[str, Member]:
    """Elements a type declares directly, by key."""
    if not isinstance(type_, XsdComplexType):
        return {}
    content = type_.content
    if not isinstance(content, XsdGroup):
        return {}
    return {
        key: Member(particle.local_name or "", particle.type, repeats(particle))
        for key, particle in content_keys(content)
        if isinstance(particle, XsdElement)
    }


def accepted_elements(operation: Operation) -> dict[str, XsdSimpleType]:
    """Elements with simple content that appear at most once at the top of a request, by key."""
    return {
        key: member.type
        for key, member in _message_members(operation, operation.input).items()
        if isinstance(member.type, XsdSimpleType) and not member.repeats
    }


def returned_elements(operation: Operation) -> dict[str, tuple[str, XsdSimpleType]]:
    """Path and type of the elements with simple content at any depth of a response, by local name.

    Of the elements that share a name, the one closest to the top counts.
    """
    found: dict[str, tuple[str, XsdSimpleType]] = {}
    queue = deque([("", _message_members(operation, operation.output))])
    # Types can contain themselves.
    seen: set[int] = set()
    while queue:
        prefix, members = queue.popleft()
        for key, member in members.items():
            if key != member.name:
                # A repeated declaration reads as the first one.
                continue
            path = f"{prefix}{key}"
            if isinstance(member.type, XsdSimpleType):
                found.setdefault(key, (path, member.type))
            elif id(member.type) not in seen:
                seen.add(id(member.type))
                queue.append((f"{path}/", _type_members(member.type)))
    return found


def infer_links(operations: Collection[APIOperation]) -> list[SoapLink]:
    """Links from operations that return an element they do not take to operations that take it.

    Elements match when they have the same name and the same named type.
    """
    inputs = {operation.label: accepted_elements(operation.definition.raw) for operation in operations}
    outputs = {operation.label: returned_elements(operation.definition.raw) for operation in operations}
    links: list[SoapLink] = []
    for source, returned in outputs.items():
        for key, (path, type_) in returned.items():
            if type_.name is None or key in inputs[source]:
                continue
            links.extend(
                SoapLink(source, target, key, path)
                for target, taken in inputs.items()
                if target != source and taken.get(key) is type_
            )
    return links


def response_value(operation: APIOperation, response: Response, path: str) -> JsonValue:
    """The first element at `path` of a successful response as bodies hold it; `None` for a fault or no such element."""
    names = path.split("/")
    raw: Operation = operation.definition.raw
    members = _message_members(raw, raw.output)
    type_: XsdType | None = None
    for name in names:
        if name not in members:
            return None
        type_ = members[name].type
        members = _type_members(type_)
    if not isinstance(type_, XsdSimpleType):
        return None
    try:
        message = read_envelope(response)
    except MalformedEnvelope:
        return None
    if message.fault is not None or message.payload is None:
        return None
    nodes = [message.payload]
    for name in names:
        nodes = [child for node in nodes for child in node if local_name(child.tag) == name]
    text = next((node.text for node in nodes if node.text), None)
    if text is None:
        return None
    try:
        value = type_.decode(text)
    except ValueError:
        return None
    # Generated bodies hold numbers and booleans as such, and every other value as its text.
    if isinstance(value, Decimal):
        # A float would round a long identifier.
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return text
    return value if isinstance(value, (bool, int, float)) else text


def with_value(body: Body | NotSet, key: str, value: JsonValue) -> Body:
    return {**body, key: value} if isinstance(body, dict) else {key: value}


class SoapStateMachine(BundleStateMachine):
    """State machine that passes returned elements between SOAP operations."""

    schema: SoapSchema

    def _produce(self, output: StepOutput | None, paths: dict[str, str]) -> MultipleResults[Produced]:
        if output is None:
            return multiple()
        case = output.case
        values: dict[str, JsonValue] = {
            key: value
            for key, path in paths.items()
            if (value := response_value(case.operation, output.response, path)) is not None
        }
        if not values:
            return multiple()
        return multiple(Produced(case_id=case.id, values=values))


def create_state_machine(schema: SoapSchema, feedback: FeedbackSources | None = None) -> type[SoapStateMachine]:
    operations = {result.ok().label: result.ok() for result in schema.get_all_operations() if isinstance(result, Ok)}
    links = infer_links(operations.values())
    if not links:
        raise NoLinksFound(
            "No operations pass values to each other",
            "Stateful testing passes an element one operation returns to operations that take an element with the "
            "same name and type",
        )
    # Source label -> key and path of the response elements its links read.
    produced: dict[str, dict[str, str]] = {}
    for link in links:
        produced.setdefault(link.source, {})[link.key] = link.path
    bundles = {label: Bundle(f"{label}.produced") for label in produced}
    transitions = BundleTransitions(
        operations={label: OperationTransitions() for label in operations},
        bundle_sources={bundle.name: [label] for label, bundle in bundles.items()},
    )
    attrs: dict[str, object] = {
        "schema": schema,
        "_transitions": transitions,
        "_root_labels": frozenset(produced),
    }
    root_rules = []
    for label, paths in produced.items():
        attrs[bundles[label].name] = bundles[label]
        name = unique_rule_name(normalize_name(label), attrs)
        attrs[name] = _root_rule(name, operations[label], paths, bundles[label], feedback)
        root_rules.append(name)
    attrs["root_rules"] = frozenset(root_rules)
    for link in links:
        edge = TransitionEdge(source=TransitionEndpoint(link.source), target=TransitionEndpoint(link.target))
        transitions.operations[link.source].outgoing.append(edge)
        transitions.operations[link.target].incoming.append(edge)
        name = unique_rule_name(normalize_name(f"{link.source}_to_{link.target}"), attrs)
        attrs[name] = _link_rule(
            name, link, operations[link.target], bundles[link.source], bundles.get(link.target), produced, feedback
        )
    machine = type("SoapStateMachine", (SoapStateMachine,), attrs)
    add_database_key(machine, "\n".join(attrs))
    return machine


def _root_rule(
    rule_name: str, operation: APIOperation, paths: dict[str, str], target: Bundle, feedback: FeedbackSources | None
) -> Callable[..., MultipleResults[Produced]]:
    label = operation.label
    strategy = operation.as_strategy(phase=TestPhase.STATEFUL, feedback=feedback)

    def body(self: SoapStateMachine, data: st.DataObject) -> MultipleResults[Produced]:
        case = data.draw(strategy)
        output = self._run_case(case, rule_name=rule_name, parent_id=None)
        result = self._produce(output, paths)
        if result.values:
            self.control.record_productive_root(label)
        return result

    def allowed(self: SoapStateMachine) -> bool:
        return self.control.allow_root_transition(label, self.bundles)

    body.__name__ = rule_name
    return precondition(allowed)(rule(target=target, data=st.data())(body))


def _link_rule(
    rule_name: str,
    link: SoapLink,
    operation: APIOperation,
    source: Bundle,
    target: Bundle | None,
    produced: dict[str, dict[str, str]],
    feedback: FeedbackSources | None,
) -> Callable[..., MultipleResults[Produced] | None]:
    strategy = operation.as_strategy(phase=TestPhase.STATEFUL, feedback=feedback)

    def call(self: SoapStateMachine, data: st.DataObject, parent: Produced) -> StepOutput | None:
        value = parent.values.get(link.key)
        if value is None:
            return None
        case = data.draw(strategy)
        case.body = with_value(case.body, link.key, value)
        # Replay takes the value again from the same element of the parent's response.
        linked = {link.key: ExtractedParam(definition=link.path, value=Ok(value), is_required=True)}
        return self._run_case(case, rule_name=rule_name, parent_id=parent.case_id, linked=linked)

    def allowed(self: SoapStateMachine) -> bool:
        return self.control.allow_transition(link.source, link.target)

    if target is None:

        def consume(self: SoapStateMachine, data: st.DataObject, parent: Produced) -> None:
            call(self, data, parent)

        consume.__name__ = rule_name
        return precondition(allowed)(rule(data=st.data(), parent=source)(consume))

    def forward(self: SoapStateMachine, data: st.DataObject, parent: Produced) -> MultipleResults[Produced]:
        return self._produce(call(self, data, parent), produced[link.target])

    forward.__name__ = rule_name
    return precondition(allowed)(rule(target=target, data=st.data(), parent=source)(forward))

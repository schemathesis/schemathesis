from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from itertools import chain, repeat
from typing import TYPE_CHECKING, Any, ClassVar

import jsonschema_rs
from hypothesis import strategies as st
from hypothesis.stateful import RULE_MARKER, Bundle, Rule

from schemathesis.core import NOT_SET
from schemathesis.core.errors import (
    InvalidSchema,
    InvalidStateMachine,
    InvalidTransition,
    RefResolutionError,
)
from schemathesis.core.jsonschema import schema_with_bundle
from schemathesis.core.jsonschema.types import to_json_type_name
from schemathesis.core.parameters import NAMED_PARAMETER_LOCATIONS, ContainerName, ParameterLocation, plain_str_values
from schemathesis.core.result import Ok
from schemathesis.core.transforms import UNRESOLVABLE, format_body_path, split_body_path, to_wire_string
from schemathesis.engine.link_calibration import DEFAULT_USE_PROBABILITY, LinkCalibrationState
from schemathesis.generation import GenerationMode
from schemathesis.generation.body_overrides import resolve_body_overrides
from schemathesis.generation.case import Case
from schemathesis.generation.dictionaries import resolve_body_leaf_schema, walk_substitute
from schemathesis.generation.feedback import NO_FEEDBACK, FeedbackSources
from schemathesis.generation.hypothesis import add_database_key, uniform_randoms
from schemathesis.generation.hypothesis.examples import can_generate
from schemathesis.generation.meta import CaseMetadata, ComponentInfo, TestPhase
from schemathesis.generation.stateful.state_machine import (
    APIStateMachine,
    RecordingStateMachine,
    StepInput,
    StepOutput,
    Transition,
    cases_in_modes,
    draw_step_case,
    normalize_name,
    unique_rule_name,
)
from schemathesis.generation.value import prune_overwritten_body_constants
from schemathesis.schemas import APIOperation
from schemathesis.specs.openapi.sent_parameters import sent_parameter_reads_as_valid
from schemathesis.specs.openapi.stateful.dependencies.inputs import is_optional_body_field
from schemathesis.specs.openapi.stateful.link_values import (
    plan_link_values,
    without_generated_values,
    without_read_only_fields,
)
from schemathesis.specs.openapi.stateful.links import OpenApiLink, malformed_links_error
from schemathesis.specs.openapi.utils import decoded_path_values, read_from_wire

if TYPE_CHECKING:
    from schemathesis.core.jsonschema.types import JsonSchemaObject, JsonValue
    from schemathesis.generation.stateful.state_machine import StepOutput
    from schemathesis.specs.openapi.adapter.parameters import OpenApiBody
    from schemathesis.specs.openapi.schemas import OpenApiSchema
    from schemathesis.specs.openapi.stateful.dependencies.models import DependencyGraph, InputSlot, OperationNode


class OpenAPIStateMachine(RecordingStateMachine):
    _response_matchers: dict[str, Callable[[StepOutput], str | None]]
    _transitions: ClassVar[ApiTransitions]

    def _get_target_for_result(self, result: StepOutput) -> str | None:
        matcher = self._response_matchers.get(result.case.operation.label)
        if matcher is None:
            return None
        return matcher(result)

    def _feeds_later_steps(self, output: StepOutput) -> bool:
        """True if a link that can follow this response extracts a value from it."""
        bundle_name = self._get_target_for_result(output)
        if bundle_name is None:
            return False
        source = output.case.operation.label
        return any(
            _extracts_value(link.extract(output))
            for link in self._transitions.operations[source].outgoing
            if f"{source} -> {link.status_code}" == bundle_name
        )


def _extracts_value(transition: Transition) -> bool:
    values = [extracted.value for container in transition.parameters.values() for extracted in container.values()]
    if transition.request_body is not None:
        values.append(transition.request_body.value)
    # A link without parameters or body needs no data to be followed
    return not values or any(isinstance(value, Ok) and value.ok() not in (None, UNRESOLVABLE) for value in values)


@dataclass
class OperationTransitions:
    __slots__ = ("incoming", "outgoing")

    def __init__(self) -> None:
        self.incoming: list[OpenApiLink] = []
        self.outgoing: list[OpenApiLink] = []


@dataclass
class ApiTransitions:
    __slots__ = ("operations",)

    def __init__(self) -> None:
        # operation label -> its transitions
        self.operations: dict[str, OperationTransitions] = {}

    def add_link(self, source: str, link: OpenApiLink) -> None:
        self.operations.setdefault(source, OperationTransitions()).outgoing.append(link)
        self.operations.setdefault(link.target.label, OperationTransitions()).incoming.append(link)

    def producer_labels_for_bundle(self, bundle_name: str) -> Iterator[str]:
        # Bundle names are "<source label> -> <status code>"
        source, separator, _ = bundle_name.partition(" -> ")
        if separator:
            yield source


@dataclass
class RootOperations:
    """Operations that can start a scenario."""

    __slots__ = ("reliable", "fallback")

    def __init__(self) -> None:
        # Operations likely to succeed and provide data for other transitions
        self.reliable: set[str] = set()
        # Less likely to succeed; roots only when there are no reliable ones
        self.fallback: set[str] = set()


def collect_transitions(operations: list[APIOperation]) -> ApiTransitions:
    transitions = ApiTransitions()

    selected_labels = {operation.label for operation in operations}
    operation_cache: dict[str, APIOperation] = {}
    errors = []
    for operation in operations:
        for status_code, response in operation.responses.items():
            keyword = response.adapter.links_keyword
            links = response.source.get(keyword)
            if links is not None and not isinstance(links, dict):
                message = f"`{keyword}` must be an object, got {to_json_type_name(links)}"
                errors.append(malformed_links_error(keyword, operation.label, status_code, message))
                continue
            for name, definition in response.iter_links():
                try:
                    link = OpenApiLink(name, status_code, definition, operation, operation_cache)
                    if link.target.label in selected_labels:
                        transitions.add_link(operation.label, link)
                except InvalidTransition as exc:
                    errors.append(exc)
                except RefResolutionError:
                    # A target with an unresolvable reference is reported as a schema error and never tested
                    continue

    if errors:
        raise InvalidStateMachine(errors)

    return transitions


def _step_case_strategy(
    target: APIOperation,
    modes: list[GenerationMode],
    *,
    feedback: FeedbackSources,
    path_parameters: dict[str, object] | None = None,
    query: dict[str, object] | None = None,
    headers: dict[str, object] | None = None,
    cookies: dict[str, object] | None = None,
    body: object = NOT_SET,
) -> st.SearchStrategy[Case]:
    strategies = {
        mode: target.as_strategy(
            generation_mode=mode,
            phase=TestPhase.STATEFUL,
            feedback=feedback,
            path_parameters=path_parameters,
            query=query,
            headers=headers,
            cookies=cookies,
            body=body,
        )
        for mode in modes
    }
    return cases_in_modes(strategies)


@st.composite
def _initial_step(draw: st.DrawFn, strategy: st.SearchStrategy[Case], operation: APIOperation) -> StepInput:
    return StepInput.initial(draw_step_case(draw, strategy, operation))


def create_state_machine(
    schema: OpenApiSchema,
    *,
    feedback: FeedbackSources = NO_FEEDBACK,
    link_calibration: LinkCalibrationState | None = None,
) -> type[APIStateMachine]:
    operations = [
        result.ok()
        for result in schema.get_all_operations()
        if isinstance(result, Ok) and not result.ok().has_skipped_required_body
    ]
    bundles = {}
    transitions = collect_transitions(operations)
    _response_matchers: dict[str, Callable[[StepOutput], str | None]] = {}

    for operation in operations:
        bundle_names = set()

        if operation.label in transitions.operations:
            for link in transitions.operations[operation.label].outgoing:
                bundle_name = f"{operation.label} -> {link.status_code}"
                bundles[bundle_name] = Bundle(bundle_name)
                bundle_names.add(bundle_name)

        if bundle_names:
            _response_matchers[operation.label] = make_response_matcher(frozenset(bundle_names))

    rules: dict[str, Callable[..., StepOutput | None]] = {}
    root_rules: set[str] = set()
    catch_all = Bundle("catch_all")

    # Roots run on random data, so only operations likely to succeed start scenarios; the rest get data from links
    roots = classify_root_operations(operations, transitions, schema.analysis.dependency_graph)
    root_labels: set[str] = set()

    for target in operations:
        if target.label in transitions.operations:
            if not schema.config.phases_for(operation=target).stateful.enabled:
                continue
            incoming = transitions.operations[target.label].incoming
            config = schema.config.generation_for(operation=target, phase="stateful")
            if incoming:
                for link in incoming:
                    bundle_name = f"{link.source.label} -> {link.status_code}"
                    name = unique_rule_name(normalize_name(link.full_name), rules)
                    rules[name] = make_step_rule(
                        name=name,
                        target=catch_all,
                        source_bundle=bundles[bundle_name],
                        precondition=transition_precondition(link.source.label, target.label),
                        input=bundles[bundle_name].flatmap(
                            step_input_builder(
                                target=target,
                                link=link,
                                modes=config.modes,
                                feedback=feedback,
                                link_calibration=link_calibration,
                            )
                        ),
                    )
            if target.label in roots.reliable or (not roots.reliable and target.label in roots.fallback):
                name = unique_rule_name(normalize_name(f"RANDOM -> {target.label}"), rules)
                case_strategy = _step_case_strategy(
                    target,
                    config.modes,
                    feedback=feedback,
                )
                rules[name] = make_step_rule(
                    name=name,
                    target=catch_all,
                    precondition=root_precondition(target.label),
                    input=_initial_step(case_strategy, target),
                )
                root_rules.add(name)
                root_labels.add(target.label)

    machine = type(
        "APIWorkflow",
        (OpenAPIStateMachine,),
        {
            "schema": schema,
            "bundles": bundles,
            "_response_matchers": _response_matchers,
            "_transitions": transitions,
            "root_rules": frozenset(root_rules),
            "_root_labels": frozenset(root_labels),
            **rules,
        },
    )
    add_database_key(machine, "\n".join(rules))
    return machine


def classify_root_operations(
    operations: list[APIOperation], transitions: ApiTransitions, graph: DependencyGraph
) -> RootOperations:
    """Split operations with outgoing links into reliable and fallback roots."""
    roots = RootOperations()
    produced_anywhere = {output.resource.name for node in graph.operations.values() for output in node.outputs}

    for operation in operations:
        operation_transitions = transitions.operations.get(operation.label)
        if not operation_transitions or not operation_transitions.outgoing:
            continue

        if is_reliable_root(operation, graph.operations.get(operation.label), produced_anywhere):
            roots.reliable.add(operation.label)
        else:
            roots.fallback.add(operation.label)

    return roots


def is_reliable_root(operation: APIOperation, node: OperationNode | None, produced_anywhere: set[str]) -> bool:
    # Consumers of a resource no operation produces fail on random data; links can still reach them
    if node is not None and any(
        slot.resource_field is not None
        and slot.resource.name not in produced_anywhere
        and not _is_omittable(operation, slot)
        for slot in node.inputs
    ):
        return False

    # POST operations are likely to create resources
    if operation.method == "post":
        return True

    # GET operations without path parameters are likely to return lists
    return operation.method == "get" and not operation.path_parameters


def _is_omittable(operation: APIOperation, slot: InputSlot) -> bool:
    """Whether requests can leave out the input the slot fills, such as a list filter or an optional body field."""
    if slot.parameter_location == ParameterLocation.BODY:
        # A nested field goes away with the top-level field holding it.
        field = slot.body_path[0] if slot.body_path else slot.parameter_name
        return isinstance(field, str) and is_optional_body_field(operation, field)
    # Path parameters are always sent, whatever `required` says.
    return slot.parameter_location != ParameterLocation.PATH and any(
        parameter.name == slot.parameter_name and not parameter.is_required
        for parameter in operation.get_parameter_set(slot.parameter_location)
    )


def step_input_builder(
    *,
    target: APIOperation,
    link: OpenApiLink,
    modes: list[GenerationMode],
    feedback: FeedbackSources = NO_FEEDBACK,
    link_calibration: LinkCalibrationState | None = None,
) -> Callable[[StepOutput], st.SearchStrategy[StepInput]]:
    def builder(_output: StepOutput) -> st.SearchStrategy[StepInput]:
        @st.composite
        def inner(draw: st.DrawFn, output: StepOutput) -> StepInput:
            random = draw(uniform_randoms())

            transition = link.extract(output)

            if link_calibration is not None:
                use_probability = link_calibration.use_probability(transition.id)
                calibrated = link_calibration.is_calibrated(transition.id)
            else:
                use_probability = DEFAULT_USE_PROBABILITY
                calibrated = False
            plan = plan_link_values(
                transition,
                merge_body=link.merge_body,
                use_probability=use_probability,
                calibrated=calibrated,
                random=random,
            )
            case = draw_step_case(
                draw,
                _step_case_strategy(
                    target,
                    modes,
                    feedback=feedback,
                    path_parameters=plan.overrides.get("path_parameters"),
                    query=plan.overrides.get("query"),
                    headers=plan.overrides.get("headers"),
                    cookies=plan.overrides.get("cookies"),
                    body=plan.body,
                ),
                target,
            )
            _label_invalid_link_parameters(case, plan.overrides)
            if plan.body is not NOT_SET:
                label_invalid_link_body(case)
            if plan.body_to_merge is not NOT_SET:
                LinkedBody(plan.body_to_merge, plan.body_definition, link.is_inferred).apply(
                    draw, case, TestPhase.STATEFUL
                )
            return StepInput(
                case=case,
                transition=without_generated_values(transition, case, plan.applied_parameters),
                applied_parameters=plan.applied_parameters,
            )

        return inner(output=_output)

    return builder


def _label_invalid_link_parameters(case: Case, overrides: dict[ContainerName, dict[str, object]]) -> None:
    """Mark the step negative when a link sends a parameter value its schema rejects."""
    meta = case._meta
    if meta is None:
        return
    for location in NAMED_PARAMETER_LOCATIONS:
        values = overrides.get(location.container_name)
        if not values or _are_valid_parameter_values(case.operation, location, values):
            continue
        if not meta.is_negative_at(location):
            meta.link_violations |= {location}
        _mark_negative(case, meta, location)


def label_invalid_link_body(case: Case) -> None:
    """Mark the step negative when a link sends a whole request body its schema rejects."""
    meta = case._meta
    if meta is None:
        return
    body = case.operation.get_body_for_media_type(case.media_type)
    if body is None:
        return
    try:
        if body.get_validator().is_valid(case.body):
            return
    except jsonschema_rs.ValidationError:
        # A schema invalid under its own draft cannot validate the value.
        return
    meta.link_violations |= {ParameterLocation.BODY}
    _mark_negative(case, meta, ParameterLocation.BODY)


def label_invalid_link_values(case: Case, overrides: dict[str, Any]) -> None:
    """Mark the step negative when parameters or a whole body that a link provided break the schema."""
    parameters: dict[ContainerName, dict[str, object]] = {
        location.container_name: overrides[location.container_name]
        for location in NAMED_PARAMETER_LOCATIONS
        if location.container_name in overrides
    }
    _label_invalid_link_parameters(case, parameters)
    body = overrides.get("body", NOT_SET)
    # A merged body is labelled when it is applied.
    if body is not NOT_SET and not isinstance(body, LinkedBody):
        label_invalid_link_body(case)


def _mark_negative(case: Case, meta: CaseMetadata, location: ParameterLocation) -> None:
    meta.components[location] = ComponentInfo(mode=GenerationMode.NEGATIVE)
    meta.update_validated_hash(location, case._hash_container(case.get_container(location)))
    meta.generation.mode = GenerationMode.NEGATIVE


def _are_valid_parameter_values(
    operation: APIOperation, location: ParameterLocation, values: dict[str, object]
) -> bool:
    container = operation.get_parameter_set(location)
    sent = values = plain_str_values(values)
    if location == ParameterLocation.PATH:
        values = decoded_path_values(values)
    # Parameters are sent as text, so `"5"` from a response header reaches an integer parameter as `5`.
    from_wire = read_from_wire(operation, location, values)
    for name, value in values.items():
        parameter = container.get(name)
        if parameter is None:
            continue
        try:
            validator = parameter.get_validator()
        except jsonschema_rs.ValidationError:
            # A schema that is invalid under its own draft cannot validate the value.
            continue
        if validator.is_valid(value) or validator.is_valid(from_wire[name]):
            continue
        # Arrays and objects arrive joined into text, e.g. `1,2` for the array `[1, 2]`.
        if isinstance(value, str) and sent_parameter_reads_as_valid(parameter, sent) is True:
            continue
        # Numbers and booleans are sent as text too, so the integer `5` reaches a string parameter as `"5"`.
        if not isinstance(value, (bool, int, float)) or not validator.is_valid(to_wire_string(value)):
            return False
    return True


@dataclass(frozen=True, slots=True)
class LinkedBody:
    """Request body values a link sets on top of a generated body."""

    value: JsonValue
    # What the link has in place of `value`: constants and expressions
    definition: object
    is_inferred: bool

    def apply(self, draw: st.DrawFn, case: Case, phase: TestPhase) -> Case:
        was_negative = case._meta is not None and case._meta.is_negative_at(ParameterLocation.BODY)
        generated: object = case.body
        value = self.value
        if self.is_inferred:
            value = without_read_only_fields(case, value)
        parameter = case.operation.get_body_for_media_type(case.media_type)
        if parameter is not None and not was_negative:
            generated = _generate_missing_parents(
                generated, value, self.definition, (), partial(_draw_body_part, draw, case, parameter, phase)
            )
        case.body = merge_link_body(generated, value, self.definition)
        # Reading `meta` revalidates the merged body.
        meta = case.meta
        if meta is not None:
            meta.constants_draws = prune_overwritten_body_constants(meta.constants_draws, case.body)
            if not was_negative and meta.is_negative_at(ParameterLocation.BODY):
                meta.link_violations |= {ParameterLocation.BODY}
        return case


@st.composite
def linked_cases(draw: st.DrawFn, strategy: st.SearchStrategy[Case], linked: LinkedBody, phase: TestPhase) -> Case:
    """Cases from `strategy` with the linked body values applied."""
    return linked.apply(draw, draw(strategy), phase)


def _generate_missing_parents(
    generated: object,
    linked: JsonValue,
    definition: object,
    path: tuple[str, ...],
    draw_part: Callable[[tuple[str, ...], JsonSchemaObject], object],
) -> object:
    """Generate objects and arrays whose fields and items are written in the link where `generated` lacks them."""
    if isinstance(definition, dict) and isinstance(linked, dict) and linked:
        part = generated if isinstance(generated, dict) else draw_part(path, {"type": "object"})
        if not isinstance(part, dict):
            return generated
        completed = dict(part)
        for name, value in linked.items():
            child = _generate_missing_parents(
                completed.get(name, NOT_SET), value, definition.get(name), (*path, name), draw_part
            )
            if child is not NOT_SET:
                completed[name] = child
        return completed
    if isinstance(definition, list) and isinstance(linked, list) and linked:
        is_long_enough = isinstance(generated, list) and len(generated) >= len(linked)
        part = generated if is_long_enough else draw_part(path, {"type": "array", "minItems": len(linked)})
        if not isinstance(part, list):
            return generated
        items = [
            _generate_missing_parents(item, value, item_definition, (*path, "*"), draw_part)
            for item, value, item_definition in zip(part, linked, definition, strict=False)
        ]
        return items + part[len(items) :]
    return generated


def _draw_body_part(
    draw: st.DrawFn,
    case: Case,
    parameter: OpenApiBody,
    phase: TestPhase,
    path: tuple[str, ...],
    constraints: JsonSchemaObject,
) -> object:
    """A value for the part of the body at `path`, or `NOT_SET` when its schema allows none under `constraints`."""
    from schemathesis.specs.openapi._hypothesis import make_positive_strategy

    operation = case.operation
    root = parameter.optimized_schema
    schema = resolve_body_leaf_schema(root, format_body_path(path)) if path else root
    if schema is None:
        return NOT_SET
    try:
        strategy = make_positive_strategy(
            schema_with_bundle({"allOf": [schema], **constraints}, root),
            operation.label,
            ParameterLocation.BODY,
            parameter.media_type,
            operation.schema.config.generation_for(operation=operation, phase=phase.value),
            operation.schema.adapter.jsonschema_validator_cls,
        )
    except InvalidSchema:
        return NOT_SET
    if not can_generate(strategy):
        return NOT_SET
    value = draw(strategy)
    for pointer, literal in resolve_body_overrides(operation=operation, body_schema=root).items():
        segments = split_body_path(pointer)
        if tuple(segments[: len(path)]) == path:
            value = walk_substitute(value, segments[len(path) :], literal)
    return value


def merge_link_body(generated: object, linked: JsonValue, definition: object) -> JsonValue:
    """Apply link values onto the generated body, keeping generated fields of nested objects and array items.

    `definition` is what the link has in place of `linked`.
    """
    if isinstance(generated, dict) and isinstance(linked, dict):
        fields = definition if isinstance(definition, dict) else {}
        merged = dict(generated)
        for key, value in linked.items():
            merged[key] = merge_link_body(generated[key], value, fields.get(key)) if key in generated else value
        return merged
    if isinstance(generated, list) and isinstance(linked, list):
        items = definition if isinstance(definition, list) else []
        merged_items = [
            merge_link_body(item, value, item_definition)
            for item, value, item_definition in zip(generated, linked, chain(items, repeat(None)), strict=False)
        ]
        # Items written in the link set fields of the generated ones; an array from a response is complete.
        unmatched = generated[len(linked) :] if isinstance(definition, list) else []
        return merged_items + unmatched + linked[len(generated) :]
    return linked


def transition_precondition(source: str, target: str) -> Callable[[OpenAPIStateMachine], bool]:
    def inner(machine: OpenAPIStateMachine) -> bool:
        return machine.control.allow_transition(source, target)

    return inner


def root_precondition(label: str) -> Callable[[OpenAPIStateMachine], bool]:
    def inner(machine: OpenAPIStateMachine) -> bool:
        return machine.control.allow_root_transition(label, machine.bundles, machine._has_dependent_step)

    return inner


def make_step_rule(
    *,
    name: str,
    target: Bundle,
    source_bundle: Bundle | None = None,
    input: st.SearchStrategy[StepInput],
    precondition: Callable[[OpenAPIStateMachine], bool],
) -> Callable[..., StepOutput | None]:
    def step_function(self: OpenAPIStateMachine, input: StepInput) -> StepOutput | None:
        output = self._record_and_send(input)
        if input.transition is None and output is not None and self._feeds_later_steps(output):
            self.control.record_productive_root(input.case.operation.label)
        return output

    step_function.__name__ = name
    step_function.__qualname__ = name
    # Hypothesis' `@rule` and `@precondition` leak one exec'd module per rule; link-heavy schemas define thousands
    rule = Rule(
        targets=(target.name,),
        function=step_function,
        arguments={"input": input},
        preconditions=(precondition,),
    )
    if source_bundle is not None:
        rule.bundles = (source_bundle,)
    setattr(step_function, RULE_MARKER, rule)
    return step_function


def make_response_matcher(bundle_names: frozenset[str]) -> Callable[[StepOutput], str | None]:
    # Response definitions stay fixed while the state machine runs, so each status code is resolved once
    targets: dict[int, str | None] = {}

    def find_bundle_name(result: StepOutput) -> str | None:
        status_code = result.response.status_code
        if status_code not in targets:
            # Only links of the response definition that describes this status code can follow it
            operation = result.case.operation
            definition = operation.responses.find_by_status_code(status_code)
            bundle_name = None if definition is None else f"{operation.label} -> {definition.status_code}"
            targets[status_code] = bundle_name if bundle_name in bundle_names else None
        return targets[status_code]

    return find_bundle_name

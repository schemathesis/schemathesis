from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, replace
from itertools import chain, repeat
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from schemathesis.core import NOT_SET
from schemathesis.core.jsonschema import BUNDLE_STORAGE_KEY, is_unsatisfiable, iter_composed
from schemathesis.core.parameters import CONTAINER_TO_LOCATION, ContainerName, ParameterLocation
from schemathesis.core.result import Ok
from schemathesis.core.transforms import UNRESOLVABLE, content_key, to_wire_string
from schemathesis.core.validation import contains_lone_surrogate, is_sendable_header
from schemathesis.generation.stateful.state_machine import BASE_EXPLORATION_RATE
from schemathesis.specs.openapi.expressions import MultiMatch, may_be_percent_encoded, prefer_recorded
from schemathesis.transport.serialization import quote_path_segment

if TYPE_CHECKING:
    from random import Random

    from schemathesis.core.jsonschema.types import JsonSchemaObject, JsonValue
    from schemathesis.generation.case import Case
    from schemathesis.generation.stateful.state_machine import ExtractedParam, Transition


@dataclass(frozen=True, slots=True)
class LinkPlan:
    """Values a link sets on the next request, chosen before the request is generated."""

    # Container name -> parameter name -> linked value
    overrides: dict[ContainerName, dict[str, Any]]
    # Linked request body sent instead of a generated one; `NOT_SET` generates one
    body: Any
    # Linked values applied on top of the request body; `NOT_SET` keeps it as is
    body_to_merge: Any
    # What the link has in place of the linked request body and its fields
    body_definition: object
    applied_parameters: list[tuple[ParameterLocation, str | None]]


def count_matches(value: Any) -> int:
    if isinstance(value, MultiMatch):
        return len(value.values)
    if isinstance(value, dict):
        return max(map(count_matches, value.values()), default=1)
    if isinstance(value, list):
        return max(map(count_matches, value), default=1)
    return 1


def select_match(value: Any, index: int) -> Any:
    # Values matched from the same array stay paired by their position in it.
    if isinstance(value, MultiMatch):
        return value.values[index % len(value.values)]
    if isinstance(value, dict):
        return {key: select_match(item, index) for key, item in value.items()}
    if isinstance(value, list):
        return [select_match(item, index) for item in value]
    return value


def plan_link_values(
    transition: Transition, *, merge_body: bool, use_probability: float, calibrated: bool, random: Random
) -> LinkPlan:
    """Choose which values extracted by the link the next request uses."""
    # Picks bypass Hypothesis draws: mutable API state can change response shapes on replay, flagged as inconsistent.
    index = _choose_match_index(transition, random)
    overrides, applied_parameters = _plan_parameters(
        transition, index, use_probability=use_probability, calibrated=calibrated, random=random
    )
    fields = overrides.pop("body", {})
    request_body = _linked_request_body(transition, index)
    if merge_body:
        body = NOT_SET
        body_to_merge, applied_body = _plan_body_to_merge(request_body, use_probability, random)
    else:
        body, applied_body = _plan_body(request_body, use_probability, random)
        body_to_merge = NOT_SET
    definition = linked_body_definition(transition, fields)
    return LinkPlan(
        overrides=overrides,
        body=body,
        body_to_merge=with_body_fields(body_to_merge, fields, definition),
        body_definition=definition,
        applied_parameters=applied_parameters + applied_body,
    )


def linked_body_definition(transition: Transition, fields: Collection[str]) -> object:
    """What the link has for the request body, with its `body.<name>` parameters for `fields` on top."""
    definition = transition.request_body.definition if transition.request_body is not None else None
    if not fields:
        return definition
    parameters = transition.parameters["body"]
    return {
        **(definition if isinstance(definition, dict) else {}),
        **{name: parameters[name].definition for name in fields},
    }


def with_body_fields(body: Any, fields: dict[str, Any], definition: object) -> Any:
    """`body` with the values of `body.<name>` link parameters on top; they never stand in for the whole body."""
    if not fields:
        return body
    if body is NOT_SET:
        return fields
    # Imported on use: the stateful package imports this module while it loads
    from schemathesis.specs.openapi.stateful import merge_link_body

    return merge_link_body(body, fields, definition)


def without_generated_values(
    transition: Transition, case: Case, applied_parameters: Collection[tuple[ParameterLocation, str | None]]
) -> Transition:
    """`transition` without extracted values that the link did not set and `case` does not have.

    Generation reuses values of earlier responses, so `case` may have the linked value anyway.
    """
    parameters = {
        container: {
            name: extracted
            for name, extracted in data.items()
            if (CONTAINER_TO_LOCATION[container], name) in applied_parameters
            or not _is_generated_parameter(case, CONTAINER_TO_LOCATION[container], name, extracted)
        }
        for container, data in transition.parameters.items()
    }
    return replace(
        transition,
        parameters=parameters,
        request_body=_without_generated_fields(transition.request_body, case.body, applied_parameters),
    )


def _is_generated_parameter(case: Case, location: ParameterLocation, name: str, extracted: ExtractedParam) -> bool:
    if not isinstance(extracted.value, Ok) or extracted.value.ok() is UNRESOLVABLE:
        return False
    values = case.get_container(location)
    if not isinstance(values, Mapping) or name not in values:
        return True
    linked = extracted.value.ok()
    if location == ParameterLocation.BODY:
        return not _has_linked_value(values[name], linked, extracted.definition)
    sent = to_wire_string(values[name])
    if location == ParameterLocation.PATH:
        # Cases store path values percent-encoded, while responses hold them as is
        sent = unquote(sent)
    matches = linked.values if isinstance(linked, MultiMatch) else [linked]
    return sent not in map(to_wire_string, matches)


def _without_generated_fields(
    extracted: ExtractedParam | None, body: object, applied_parameters: Collection[tuple[ParameterLocation, str | None]]
) -> ExtractedParam | None:
    linked = extracted.value.ok() if extracted is not None and isinstance(extracted.value, Ok) else None
    if extracted is None or not isinstance(linked, dict) or not isinstance(extracted.definition, dict):
        return extracted
    sent = body if isinstance(body, dict) else {}
    definition = {
        name: item
        for name, item in extracted.definition.items()
        # A name written as an expression is not in the extracted value
        if name not in linked
        or (ParameterLocation.BODY, name) in applied_parameters
        or (name in sent and _has_linked_value(sent[name], linked[name], item))
    }
    return replace(extracted, definition=definition or None)


def _has_linked_value(sent: object, linked: Any, definition: object) -> bool:
    from schemathesis.specs.openapi.stateful import merge_link_body

    match: Any = prefer_recorded(linked, sent)
    return merge_link_body(sent, match, definition) == sent


def without_read_only_fields(case: Case, linked: JsonValue, recorded: object = NOT_SET) -> JsonValue:
    """`linked` without fields the request body schema forbids, such as `readOnly` ones, unless `recorded` has them."""
    parameter = case.operation.get_body_for_media_type(case.media_type)
    if parameter is None or not isinstance(parameter.optimized_schema, dict):
        return linked
    schema = parameter.optimized_schema
    return _without_forbidden_fields(linked, schema, schema.get(BUNDLE_STORAGE_KEY), recorded)


def _without_forbidden_fields(
    value: JsonValue, schema: JsonSchemaObject, bundled: object, recorded: object
) -> JsonValue:
    if not isinstance(value, (dict, list)):
        return value
    applied = list(iter_composed(schema, bundled, ("allOf",)))
    applied_ids = {id(node) for node in applied}
    # The value has to match only some of these.
    alternatives = [node for node in iter_composed(schema, bundled) if id(node) not in applied_ids]
    if isinstance(value, list):
        item_schema = {
            "allOf": [node["items"] for node in applied if "items" in node],
            "anyOf": [node["items"] for node in alternatives if "items" in node],
        }
        recorded_items = recorded if isinstance(recorded, list) else []
        return [
            _without_forbidden_fields(item, item_schema, bundled, recorded_item)
            for item, recorded_item in zip(value, chain(recorded_items, repeat(NOT_SET)), strict=False)
        ]
    recorded_fields = recorded if isinstance(recorded, dict) else {}
    kept = {}
    for name, item in value.items():
        required = _property_schemas(applied, name)
        optional = _property_schemas(alternatives, name)
        is_forbidden = any(map(is_unsatisfiable, required)) or (bool(optional) and all(map(is_unsatisfiable, optional)))
        if not is_forbidden or name in recorded_fields:
            kept[name] = _without_forbidden_fields(
                item, {"allOf": required, "anyOf": optional}, bundled, recorded_fields.get(name, NOT_SET)
            )
    return kept


def _property_schemas(schemas: list[JsonSchemaObject], name: str) -> list[object]:
    """What each of `schemas` declares for the property `name`."""
    declared = [schema["properties"] for schema in schemas if isinstance(schema.get("properties"), dict)]
    return [properties[name] for properties in declared if name in properties]


def sendable_value(location: ParameterLocation, name: str, definition: object, value: Any) -> Any:
    """Linked parameter `value` as cases store it, or `UNRESOLVABLE` when `location` cannot hold it."""
    if location == ParameterLocation.PATH:
        return _encode_path_value(definition, value)
    if location == ParameterLocation.HEADER and not is_sendable_header(name, value):
        return UNRESOLVABLE
    return value


def _encode_path_value(definition: object, value: Any) -> Any:
    """`value` percent-encoded, so an id like `a%41` is sent as `a%2541`, not `aA`."""
    if (
        not isinstance(value, str)
        or not isinstance(definition, str)
        or may_be_percent_encoded(definition)
        # Cannot be sent; generation rejects it later.
        or contains_lone_surrogate(value)
    ):
        return value
    return quote_path_segment(value)


def _choose_match_index(transition: Transition, random: Random) -> int:
    """Position of the list item that every wildcard value of this transition is taken from."""
    extracted = [param for container in transition.parameters.values() for param in container.values()]
    if transition.request_body is not None:
        extracted.append(transition.request_body)
    values = [param.value.ok() for param in extracted if isinstance(param.value, Ok)]
    matches = count_matches(values)
    if matches <= 1:
        return 0
    # Ranked by content, so a list returned in a different order still gives a fixed seed the same item
    ranked = sorted(range(matches), key=lambda index: content_key(select_match(values, index)))
    return ranked[random.randrange(matches)]


def _linked_request_body(transition: Transition, index: int) -> Any:
    """Request body extracted by the link with wildcard values taken from the list item at `index`."""
    body = transition.request_body
    if body is None or not isinstance(body.value, Ok) or body.value.ok() is UNRESOLVABLE:
        return NOT_SET
    return select_match(body.value.ok(), index)


def _plan_parameters(
    transition: Transition, index: int, *, use_probability: float, calibrated: bool, random: Random
) -> tuple[dict[ContainerName, dict[str, Any]], list[tuple[ParameterLocation, str | None]]]:
    overrides: dict[ContainerName, dict[str, Any]] = {container: {} for container in transition.parameters}
    applied_parameters: list[tuple[ParameterLocation, str | None]] = []
    for container, name, extracted, value in _usable_parameters(transition):
        probability = _parameter_use_probability(
            container, extracted.is_required, use_probability=use_probability, calibrated=calibrated
        )
        if not _biased_coin(random, probability):
            continue
        location = CONTAINER_TO_LOCATION[container]
        selected = sendable_value(location, name, extracted.definition, select_match(value, index))
        if selected is UNRESOLVABLE:
            continue
        overrides[container][name] = selected
        applied_parameters.append((location, name))
    return overrides, applied_parameters


def _usable_parameters(transition: Transition) -> Iterator[tuple[ContainerName, str, ExtractedParam, Any]]:
    """Extracted parameters whose value resolved to something other than null."""
    for container, data in transition.parameters.items():
        for name, extracted in data.items():
            if isinstance(extracted.value, Ok) and extracted.value.ok() not in (None, UNRESOLVABLE):
                yield container, name, extracted, extracted.value.ok()


def _parameter_use_probability(
    container: ContainerName, is_required: bool, *, use_probability: float, calibrated: bool
) -> float:
    if calibrated:
        return use_probability
    # No data yet: path (routing) and required parameters follow links more, optional ones explore more.
    exploration_rate = BASE_EXPLORATION_RATE
    if container == "path_parameters":
        exploration_rate *= 0.5
    if is_required:
        exploration_rate *= 0.5
    else:
        exploration_rate *= 3.0
    return 1.0 - exploration_rate


def _plan_body(
    request_body: Any, use_probability: float, random: Random
) -> tuple[Any, list[tuple[ParameterLocation, str | None]]]:
    """Linked request body that replaces the generated one, with the body fields it sets."""
    if request_body is NOT_SET or not _biased_coin(random, use_probability):
        return NOT_SET, []
    if isinstance(request_body, dict):
        return request_body, [(ParameterLocation.BODY, field) for field in request_body]
    return request_body, [(ParameterLocation.BODY, None)]


def _plan_body_to_merge(
    request_body: Any, use_probability: float, random: Random
) -> tuple[Any, list[tuple[ParameterLocation, str | None]]]:
    """Linked values applied on top of the generated body, with the body fields they set."""
    if request_body is NOT_SET:
        return NOT_SET, []
    if isinstance(request_body, dict):
        selected = {
            field: value
            for field, value in request_body.items()
            if value is not UNRESOLVABLE and _biased_coin(random, use_probability)
        }
        return selected or NOT_SET, [(ParameterLocation.BODY, field) for field in selected]
    if _biased_coin(random, use_probability):
        return request_body, [(ParameterLocation.BODY, None)]
    return NOT_SET, []


def _biased_coin(random: Random, probability: float) -> bool:
    return random.random() < probability

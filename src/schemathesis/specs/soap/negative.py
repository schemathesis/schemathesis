"""Requests that break the types the WSDL declares for them."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from hypothesis import reject
from hypothesis import strategies as st

from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY, REFERENCE_TO_BUNDLE_PREFIX
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.timing import Instant
from schemathesis.core.transforms import deepclone, transform
from schemathesis.generation import GenerationMode
from schemathesis.generation.body_cases import draw_case
from schemathesis.generation.meta import TestPhase, build_phase_data
from schemathesis.hooks import HookContext, apply_container_hooks
from schemathesis.specs.openapi.negative import (
    reject_without_negated_values,
    wrap_before_generate_hook_for_generated_value,
    wrap_filter_hook_for_generated_value,
    wrap_flatmap_hook_for_generated_value,
    wrap_map_hook_for_generated_value,
)
from schemathesis.specs.soap.converter import DEFINITIONS, TEXT_KEY
from schemathesis.specs.soap.formats import invalid_message_values

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    from schemathesis.auths import AuthStorage
    from schemathesis.config import GenerationConfig
    from schemathesis.core.jsonschema.types import JsonSchemaObject, JsonValue
    from schemathesis.core.parameters import ContainerName
    from schemathesis.generation.case import Case
    from schemathesis.generation.jsonschema.context import Alphabet
    from schemathesis.generation.value import GeneratedValue
    from schemathesis.hooks import HookDispatcher
    from schemathesis.schemas import APIOperation

HOOK_WRAPPERS = {
    "before_generate": wrap_before_generate_hook_for_generated_value,
    "filter": wrap_filter_hook_for_generated_value,
    "map": wrap_map_hook_for_generated_value,
    "flatmap": wrap_flatmap_hook_for_generated_value,
}


def invalid_bodies(
    schema: JsonSchemaObject, label: str, characters: Alphabet, generation: GenerationConfig
) -> SearchStrategy[GeneratedValue]:
    """Request bodies that a message schema does not allow."""
    bundled, locations = _bundle_definitions(schema)
    values = invalid_message_values(bundled, locations, label, characters, generation)
    return values.map(lambda generated: generated.map_value(_as_object))


def allow_values_written_as_text(schema: JsonSchemaObject) -> JsonSchemaObject:
    """The schema with text parts that take every value XML has text for."""

    def widen(node: JsonSchemaObject) -> JsonSchemaObject:
        return {"type": ["string", "number", "boolean", "null", "array"]} if node == {"type": "string"} else node

    return transform(deepclone(schema), widen)


def _as_object(value: JsonValue) -> JsonValue:
    # Hooks and links work with bodies that are objects.
    return value if isinstance(value, dict) else {TEXT_KEY: value}


def _bundle_definitions(schema: JsonSchemaObject) -> tuple[JsonSchemaObject, dict[str, str]]:
    """The schema with its definitions stored as Open API schemas have them, and their locations by the new name."""
    # The new names need no escaping in references.
    names = {name: f"schema{index}" for index, name in enumerate(schema.get("$defs", {}), 1)}

    def rename_reference(node: JsonSchemaObject) -> JsonSchemaObject:
        if "$ref" in node:
            name = names[unquote(node["$ref"].removeprefix(DEFINITIONS))]
            node["$ref"] = f"{REFERENCE_TO_BUNDLE_PREFIX}/{name}"
        return node

    bundled = transform(deepclone(schema), rename_reference)
    definitions = bundled.pop("$defs", {})
    bundled[BUNDLE_STORAGE_KEY] = {names[name]: definition for name, definition in definitions.items()}
    return bundled, {name: f"#/{original}" for original, name in names.items()}


@st.composite
def negative_cases(
    draw: Callable,
    *,
    operation: APIOperation,
    # `None` if the operation has nothing to negate.
    bodies: SearchStrategy[GeneratedValue] | None,
    # How the XML of a body breaks the WSDL, if it does.
    describe: Callable[[object], str | None],
    parameters: Mapping[ContainerName, dict[str, Any] | None],
    hooks: HookDispatcher | None,
    auth_storage: AuthStorage | None,
    generation: GenerationConfig,
    phase: TestPhase,
) -> Case:
    """Test cases with a request that the WSDL does not allow."""
    if bodies is None:
        reject_without_negated_values(generation)
    started_at = Instant()
    context = HookContext(operation=operation)
    mode = GenerationMode.NEGATIVE
    generated = draw(
        apply_container_hooks(operation, context, hooks, bodies, "body", generation_mode=mode, wrappers=HOOK_WRAPPERS)
    )
    mutations = generated.meta
    description = describe(generated.value) if mutations is not None else None
    if description is None:
        # XML has one form for several JSON values, e.g. for `1` and `"1"`, and hooks can repair the value.
        reject()
    return draw_case(
        draw,
        operation=operation,
        context=context,
        hooks=hooks,
        auth_storage=auth_storage,
        body=generated.value,
        parameters=parameters,
        mode=mode,
        phase=phase,
        started_at=started_at,
        phase_data=build_phase_data(
            phase,
            description,
            parameter=mutations.parameter,
            parameter_location=ParameterLocation.BODY,
            location=mutations.location,
            mutations=mutations.mutations,
        ),
    )

from __future__ import annotations

from typing import TYPE_CHECKING

from hypothesis import strategies as st

from schemathesis.config._dictionaries import BODY_PREFIX, ParameterDictionaryBinding, parse_body_path
from schemathesis.core.jsonschema.types import JsonSchema, JsonValue
from schemathesis.core.transforms import split_body_path
from schemathesis.generation.dictionaries import path_matches_pattern, resolve_body_leaf_schema, walk_substitute
from schemathesis.generation.value import GeneratedValue
from schemathesis.transport.serialization import contains_binary

if TYPE_CHECKING:
    from collections.abc import Iterator

    import jsonschema_rs

    from schemathesis.schemas import APIOperation


def configured_body_values(operation: APIOperation) -> Iterator[tuple[str, JsonValue]]:
    """Paths in request bodies with their fixed values, the ones of the operation first."""
    config = operation.schema.config
    operation_config = config.operations.get_for_operation(operation)
    # An operation's entry vetoes the global one under the same key, whatever its form.
    parameters = {**operation_config.parameters, **config.parameters, **operation_config.parameters}
    for key, value in parameters.items():
        if key.startswith(BODY_PREFIX) and not isinstance(value, ParameterDictionaryBinding):
            yield parse_body_path(key), value


def resolve_body_overrides(*, operation: APIOperation, body_schema: JsonSchema) -> dict[str, JsonValue]:
    resolved: dict[str, JsonValue] = {}
    for pointer, value in configured_body_values(operation):
        if resolve_body_leaf_schema(body_schema, pointer) is not None:
            resolved.setdefault(pointer, value)
    return resolved


def build_body_override_overlay_strategy(
    inner: st.SearchStrategy,
    *,
    overrides: dict[str, JsonValue],
    validator: jsonschema_rs.Validator | None,
) -> st.SearchStrategy:
    items = tuple(overrides.items())
    override_segments = [split_body_path(pointer) for pointer in overrides]

    def apply(value: JsonValue) -> JsonValue:
        for pointer, literal in items:
            value = walk_substitute(value, split_body_path(pointer), literal)
        return value

    def is_overridden_path(path: tuple[str | int, ...]) -> bool:
        return any(path_matches_pattern(path, segments) for segments in override_segments)

    @st.composite
    def overlay(draw: st.DrawFn) -> GeneratedValue | JsonValue:
        produced = draw(inner)
        if isinstance(produced, GeneratedValue):
            value = apply(produced.value)
            meta = produced.meta
            if meta is not None:
                meta = meta.without(lambda mutation: is_overridden_path(mutation.path))
                # Overriding a field also undoes mutations of its parents, e.g. a removed required field or a changed type.
                if (
                    meta is not None
                    and validator is not None
                    and not contains_binary(value)
                    and validator.is_valid(value)
                ):
                    meta = None
            dictionary_draws = tuple(
                d
                for d in produced.dictionary_draws
                if d.body_path is None or not is_overridden_path(tuple(split_body_path(d.body_path)))
            )
            constants_draws = tuple(
                d
                for d in produced.constants_draws
                if d.body_path is None or not is_overridden_path(tuple(split_body_path(d.body_path)))
            )
            return GeneratedValue(
                value=value,
                meta=meta,
                pool_draws=produced.pool_draws,
                semantic_draws=produced.semantic_draws,
                dictionary_draws=dictionary_draws,
                constants_draws=constants_draws,
            )
        return apply(produced)

    return overlay()

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import urlencode

import jsonschema_rs
from hypothesis import reject
from hypothesis import strategies as st
from hypothesis.errors import InvalidArgument

from schemathesis.config import GenerationConfig
from schemathesis.core.control import SkipTest
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.jsonschema import (
    ALL_KEYWORDS,
    CANONICALIZE_DRAFT_BY_VALIDATOR,
    FANCY_REGEX_OPTIONS,
    STANDARD_FORMATS,
    VALIDATED_FORMATS_BY_DRAFT,
    property_schemas,
    resolve_ref_keeping_bundle,
    supplemental_formats,
)
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue, as_object_schema
from schemathesis.core.media_types import is_json, is_json_sequence, is_xml_lenient
from schemathesis.core.mutations import MutationMetadata, OperatorKind
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import deepclone, query_value_as_sent, to_wire_string, to_wire_text
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis import uniform_randoms
from schemathesis.generation.jsonschema.builder import build, unreadable_schema_error
from schemathesis.generation.jsonschema.context import Alphabet, FormatLengths
from schemathesis.generation.jsonschema.strategy import UNSUPPORTED_SCHEMA_ERRORS
from schemathesis.generation.value import GeneratedValue
from schemathesis.specs.openapi.adapter.parameters import _constant_values_at_draws, _prune_modified_constants
from schemathesis.specs.openapi.formats import HEADER_FORMAT, alphabet_for, format_lengths_for
from schemathesis.specs.openapi.negative.mutations import (
    Mutation,
    MutationChannel,
    MutationContext,
    MutationTargetDescriptor,
    compute_mutation_targets,
)
from schemathesis.specs.openapi.negative.value_channel import (
    apply_value_channel,
    collect_value_targets,
    has_value_targets,
)
from schemathesis.specs.openapi.serialization import (
    expanded_member,
    inner_array_separator,
    inner_array_text,
    sends_members_as_query_parameters,
)
from schemathesis.specs.openapi.utils import (
    array_separator,
    parameter_types,
    sent_text_is_valid,
    wire_items_are_valid,
    xml_null_readings,
)
from schemathesis.transport.serialization import Binary, contains_binary, json_sequence_readings

SYNTAX_FUZZING_PROBABILITY = 0.25
VALUE_CHANNEL_PROBABILITY = 0.3

if TYPE_CHECKING:
    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameter
    from schemathesis.specs.openapi.negative.types import Draw, Schema


def _is_not_valid_json(data: bytes) -> bool:
    try:
        json.loads(data)
        return False
    except (json.JSONDecodeError, UnicodeDecodeError):
        return True


def _random_non_json_bytes() -> st.SearchStrategy[bytes]:
    return st.binary(min_size=1, max_size=1024).filter(_is_not_valid_json)


def wrap_filter_hook_for_generated_value(hook: Callable) -> Callable:
    """Adapter so user-provided filter hooks see plain values when negative-mode wraps them.

    The result stays unwrapped: a `GeneratedValue` is always truthy.
    """

    def wrapper(value: Any) -> bool:
        if isinstance(value, GeneratedValue):
            return hook(value.value)
        return hook(value)

    return wrapper


def wrap_map_hook_for_generated_value(hook: Callable, *, prune_constants: bool = True) -> Callable:
    """Adapter so user-provided map hooks see plain values when negative-mode wraps them."""

    def wrapper(value: Any) -> Any:
        if not isinstance(value, GeneratedValue):
            return hook(value)
        if not prune_constants:
            return value.map_value(hook)
        previous_constants = _constant_values_at_draws(value.constants_draws, value.value)
        return _rewrap(value, previous_constants, hook(value.value))

    return wrapper


def wrap_flatmap_hook_for_generated_value(hook: Callable) -> Callable:
    """Adapter so user-provided flatmap hooks see plain values when negative-mode wraps them.

    Each value the hook's strategy draws gets re-wrapped with the original metadata.
    """

    def wrapper(value: Any) -> st.SearchStrategy:
        if isinstance(value, GeneratedValue):
            previous_constants = _constant_values_at_draws(value.constants_draws, value.value)
            return hook(value.value).map(lambda result: _rewrap(value, previous_constants, result))
        return hook(value)

    return wrapper


def wrap_before_generate_hook_for_generated_value(hook: Callable) -> Callable:
    """Adapter so user-provided `before_generate_*` hooks get a strategy of plain values, not `GeneratedValue` wrappers.

    Each value the hook's strategy yields gets the metadata of the value it last drew from the original strategy.
    """

    def wrapper(strategy: st.SearchStrategy) -> st.SearchStrategy:
        drawn: list[tuple[GeneratedValue, tuple[object, ...]]] = []

        def unwrap(value: Any) -> Any:
            if isinstance(value, GeneratedValue):
                # Captured now: the hook may modify the value in place before it is re-wrapped.
                drawn.append((value, _constant_values_at_draws(value.constants_draws, value.value)))
                return value.value
            return value

        hooked = hook(strategy.map(unwrap))

        @st.composite
        def rewrapped(draw: st.DrawFn) -> Any:
            # An aborted draw leaves its values behind; they must not label the next draw.
            drawn.clear()
            value = draw(hooked)
            if not drawn:
                return value
            source, previous_constants = drawn[-1]
            return _rewrap(source, previous_constants, value)

        return rewrapped()

    return wrapper


def _rewrap(source: GeneratedValue, previous_constants: tuple[object, ...], value: Any) -> GeneratedValue:
    """Wrap `value` with the metadata of `source`, dropping constant draws that `value` no longer holds."""
    return GeneratedValue(
        value=value,
        meta=source.meta,
        pool_draws=source.pool_draws,
        semantic_draws=source.semantic_draws,
        dictionary_draws=source.dictionary_draws,
        constants_draws=_prune_modified_constants(source.constants_draws, previous_constants, value),
    )


@dataclass(slots=True)
class CacheKey:
    """Cache key for an operation and location; the schema rides along but stays out of the hash."""

    operation_label: str
    location: str
    schema: JsonSchema
    validator_cls: type[jsonschema_rs.Validator]
    custom_format_names: frozenset[str]

    def __hash__(self) -> int:
        return hash((self.operation_label, self.location, self.custom_format_names))


def _always_invalid(value: object) -> bool:
    return False


# Open API formats the validator does not check, so every value passes.
_UNCHECKED_FORMATS = frozenset({"binary", "byte"})


def _is_unconstrained_binary_schema(schema: JsonSchema) -> bool:
    """Whether the schema is `binary`/`byte` without `type`, so it accepts any JSON value."""
    if not isinstance(schema, dict):
        return False
    return schema.get("format") in _UNCHECKED_FORMATS and "type" not in schema


@lru_cache
def _standard_format_check(name: str) -> Callable[[str], bool]:
    return jsonschema_rs.Draft202012Validator({"format": name}, validate_formats=True).is_valid


@lru_cache
def get_validator_rejecting_custom_formats(cache_key: CacheKey) -> jsonschema_rs.Validator:
    """Check standard formats for real and fail the rest (enables format-violating fuzzing); skip `binary`/`byte`."""
    formats: dict[str, Any] = dict(supplemental_formats(cache_key.validator_cls) or {})
    natively_validated = VALIDATED_FORMATS_BY_DRAFT.get(cache_key.validator_cls, frozenset())
    for name in cache_key.custom_format_names - _UNCHECKED_FORMATS - natively_validated - formats.keys():
        formats[name] = _standard_format_check(name) if name in STANDARD_FORMATS else _always_invalid
    return cache_key.validator_cls(
        cache_key.schema,
        formats=formats,
        validate_formats=True,
        pattern_options=FANCY_REGEX_OPTIONS,
    )


def _negates_format(metadata: MutationMetadata) -> bool:
    return any("format" in mutation.keywords for mutation in metadata.mutations)


@lru_cache
def get_validator_ignoring_custom_formats(cache_key: CacheKey) -> jsonschema_rs.Validator:
    """A validator without the always-invalid format hook.

    The value channel confirms a body breaks the original schema, so a still-valid sibling format must pass.
    """
    return cache_key.validator_cls(
        cache_key.schema,
        formats=supplemental_formats(cache_key.validator_cls),
        validate_formats=True,
        pattern_options=FANCY_REGEX_OPTIONS,
    )


@lru_cache
def split_schema(cache_key: CacheKey) -> tuple[Schema, Schema]:
    """Split the schema into validation keywords and everything else."""
    keywords, non_keywords = {}, {}
    schema = {} if isinstance(cache_key.schema, bool) else cache_key.schema
    for keyword, value in schema.items():
        if keyword in ALL_KEYWORDS:
            keywords[keyword] = value
        else:
            non_keywords[keyword] = value
    return keywords, non_keywords


def _strip_binary(value: Any) -> Any:
    # `format: binary` is annotation-only, so "" passes it while structural constraints still apply
    if isinstance(value, Binary):
        return ""
    if isinstance(value, dict):
        return {k: _strip_binary(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_binary(v) for v in value]
    return value


def _sent_array_separator(definition: JsonSchemaObject, location: ParameterLocation) -> str | None:
    # Exploded label-style arrays join items with `.`, which is never percent-encoded.
    if definition.get("style") == "label" and definition.get("explode", False):
        return "."
    return array_separator(definition, location)


def _array_reads_as_valid(
    item: object,
    separator: str | None,
    inner_separator: str | None,
    schema: JsonSchema,
    is_valid: Callable[[object], bool],
) -> bool:
    items = item if isinstance(item, list) else [] if item is None else [item]
    if separator is None and any(isinstance(element, (dict, list)) for element in items):
        return False
    # Joined items go out as text, an object or array among them as JSON unless arrays have their own separator.
    texts = [
        to_wire_text(element) if inner_separator is None else inner_array_text(element, inner_separator)
        for element in items
    ]
    if separator is not None:
        texts = separator.join(texts).split(separator)
    return (texts in ([], [""]) and is_valid([])) or wire_items_are_valid(
        texts, is_valid, schema, inner_separator=inner_separator
    )


def _object_reads_as_valid(item: object, is_valid: Callable[[object], bool]) -> bool:
    text = "" if item is None else to_wire_text(item)
    return (text == "" and is_valid({})) or is_valid({"": text})


def reject_without_negated_values(generation_config: GenerationConfig) -> NoReturn:
    """Leave out a case of an operation that has nothing to negate, or its whole test in negative-only mode."""
    if generation_config.modes == [GenerationMode.NEGATIVE]:
        raise SkipTest("Impossible to generate negative test cases")
    reject()


def negative_strategy(
    schema: JsonSchema,
    operation_label: str,
    location: ParameterLocation,
    media_type: str | None,
    generation_config: GenerationConfig,
    *,
    custom_formats: dict[str, st.SearchStrategy[str]],
    validator_cls: type[jsonschema_rs.Validator],
    validation_schema: JsonSchema | None = None,
    name_to_uri: dict[str, str] | None = None,
    target_descriptors: tuple[MutationTargetDescriptor, ...] | None = None,
    parameters: Sequence[OpenApiParameter] = (),
    alphabet: Alphabet | None = None,
    format_lengths: dict[str, FormatLengths] | None = None,
) -> st.SearchStrategy:
    """Strategy for `GeneratedValue` instances that do not match `schema`, with mutation metadata.

    `validation_schema`, with `prefixItems` intact, only builds the runtime validator; defaults to `schema`.
    `parameters` tell how the server splits a value sent for an array or object parameter.
    `alphabet` and `format_lengths` replace the ones of Open API values.
    """
    # Draws from the mutated schema are filtered against the original one
    cache_key = CacheKey(operation_label, location, schema, validator_cls, frozenset(custom_formats))
    # Build the validator from the form with `prefixItems` intact so meta-validation accepts it.
    validator_cache_key = (
        cache_key
        if validation_schema is None or validation_schema is schema
        else CacheKey(operation_label, location, validation_schema, validator_cls, frozenset(custom_formats))
    )
    try:
        validator = get_validator_rejecting_custom_formats(validator_cache_key)
    except jsonschema_rs.ValidationError:
        raise
    except ValueError as exc:
        raise unreadable_schema_error(exc) from None
    keywords, non_keywords = split_schema(cache_key)

    # Unconstrained binary schemas accept any value, leaving nothing to filter
    skip_validation_filter = _is_unconstrained_binary_schema(schema)

    if location == ParameterLocation.QUERY:

        def filter_values(value: Any, validator: jsonschema_rs.Validator) -> bool:
            return is_non_empty_query(value) and (
                skip_validation_filter or contains_binary(value) or not validator.is_valid(value)
            )

    else:

        def filter_values(value: Any, validator: jsonschema_rs.Validator) -> bool:
            return skip_validation_filter or contains_binary(value) or not validator.is_valid(value)

    # Parameters reach the server as text, so a mutated one whose text is an accepted value is not negative.
    is_sent_as_text = location != ParameterLocation.BODY
    # A JSON sequence body is negative only if every way a server may read it is
    is_sent_as_sequence = location == ParameterLocation.BODY and is_json_sequence(media_type)
    # The same goes for nulls in an XML body
    is_sent_as_xml = location == ParameterLocation.BODY and is_xml_lenient(media_type)
    body_schema = schema
    if is_sent_as_text:
        container = validation_schema if validation_schema is not None else schema
        assert isinstance(container, dict)
        # Without `required`, a single parameter is checked against its own schema.
        parameter_cache_key = CacheKey(
            operation_label,
            location,
            {key: value for key, value in container.items() if key != "required"},
            validator_cls,
            frozenset(custom_formats),
        )
        schemas_by_parameter = property_schemas(container)
        types_by_parameter = {name: parameter_types(subschema) for name, subschema in schemas_by_parameter.items()}
        separators_by_array_parameter = {
            parameter.name: _sent_array_separator(parameter.definition, parameter.location)
            for parameter in parameters
            if "array" in types_by_parameter.get(parameter.name, [])
        }
        inner_separators_by_array_parameter = {
            parameter.name: inner_array_separator(parameter.definition)
            for parameter in parameters
            if parameter.name in separators_by_array_parameter
        }
        exploded_object_parameters = {
            parameter.name
            for parameter in parameters
            if location == ParameterLocation.QUERY and sends_members_as_query_parameters(parameter.definition)
        }

    def array_reads_as_valid(key: str, item: object, is_valid: Callable[[object], bool]) -> bool:
        return _array_reads_as_valid(
            item,
            separators_by_array_parameter[key],
            inner_separators_by_array_parameter[key],
            schemas_by_parameter[key],
            is_valid,
        )

    def parameter_reads_as_valid(name: str | int, item: object, validator: jsonschema_rs.Validator) -> bool:
        key = str(name)
        types = types_by_parameter.get(key, [])
        # Without a style that joins items or splits members, the value goes out as the transport writes it.
        if (
            location == ParameterLocation.QUERY
            and separators_by_array_parameter.get(key) is None
            and "object" not in types
        ):
            item = query_value_as_sent(item)

        def is_valid(reading: object) -> bool:
            return validator.is_valid({name: reading})

        if key in exploded_object_parameters and isinstance(item, dict):
            # Members go out as separate parameters, a nested object as bracketed keys the server reads apart.
            return is_valid(
                {
                    sent: value
                    for member, child in item.items()
                    for sent, value in expanded_member(member, child).items()
                }
            )
        if item is not None and not isinstance(item, (str, int, float, list)):
            # Only a parameter declared as an array sends an object, as one item written as JSON.
            return (
                key in separators_by_array_parameter
                and resolve_ref_keeping_bundle(as_object_schema(schemas_by_parameter[key])).get("type") == "array"
                and array_reads_as_valid(key, item, is_valid)
            )
        if not isinstance(item, list) and sent_text_is_valid(to_wire_string(item), is_valid, types):
            return True
        # Serialization reshapes a value for a container: `0` for an array goes out as `[0]`, for an object as `{"": 0}`.
        if key in separators_by_array_parameter and array_reads_as_valid(key, item, is_valid):
            return True
        return "object" in types and _object_reads_as_valid(item, is_valid)

    def mutated_parameter_reads_as_valid(
        value: dict[str, Any], metadata: MutationMetadata, validator: jsonschema_rs.Validator
    ) -> bool:
        return any(
            parameter_reads_as_valid(mutation.path[0], value[mutation.path[0]], validator)
            for mutation in metadata.mutations
            if mutation.path and mutation.path[0] in value
        )

    # Header names and values follow the same character rules for every caller.
    if alphabet is None:
        alphabet = alphabet_for(location, generation_config, is_xml=is_xml_lenient(media_type))
    if location.is_in_header:
        custom_formats = {name: strategy for name, strategy in custom_formats.items() if name != HEADER_FORMAT}

    if format_lengths is None:
        format_lengths = format_lengths_for(custom_formats)

    def generate_value_with_metadata(value: tuple[dict, MutationMetadata]) -> st.SearchStrategy:
        schema, metadata = value
        try:
            strategy = build(
                schema,
                draft=CANONICALIZE_DRAFT_BY_VALIDATOR[validator_cls],
                formats=custom_formats,
                format_lengths=format_lengths,
                alphabet=alphabet,
            )
        except UNSUPPORTED_SCHEMA_ERRORS:
            # This mutation's negated form can't be drawn from; decline it like any other branch.
            return st.nothing()
        # Failing every format on principle only speaks for a negated `format`; elsewhere it hides
        # that the mutation left the value conforming.
        negates_format = _negates_format(metadata)
        chosen = validator if negates_format else get_validator_ignoring_custom_formats(validator_cache_key)
        if is_sent_as_text:
            parameter_validator = (
                get_validator_rejecting_custom_formats(parameter_cache_key)
                if negates_format
                else get_validator_ignoring_custom_formats(parameter_cache_key)
            )
            strategy = strategy.filter(
                lambda value: (
                    filter_values(value, chosen)
                    # Parameter containers are always objects.
                    and not mutated_parameter_reads_as_valid(
                        cast("dict[str, Any]", value), metadata, parameter_validator
                    )
                )
            )
        elif is_sent_as_sequence:
            strategy = strategy.filter(
                lambda value: all(filter_values(reading, chosen) for reading in json_sequence_readings(value))
            )
        elif is_sent_as_xml:
            strategy = strategy.filter(
                lambda value: (
                    filter_values(value, chosen)
                    and all(filter_values(reading, chosen) for reading in xml_null_readings(value, body_schema))
                )
            )
        else:
            strategy = strategy.filter(lambda value: filter_values(value, chosen))
        return strategy.map(lambda value: GeneratedValue(value, metadata))

    if target_descriptors is None:
        target_descriptors = compute_mutation_targets(schema)

    mutated_strategy = mutated_schemas(
        keywords=keywords,
        non_keywords=non_keywords,
        location=location,
        media_type=media_type,
        allow_extra_parameters=generation_config.allow_extra_parameters,
        name_to_uri=name_to_uri,
        target_descriptors=target_descriptors,
    ).flatmap(generate_value_with_metadata)

    value_schema = schema if isinstance(schema, dict) else {}
    # Root `required` breaks of parameters are always declined below.
    breakable = (
        {key: value for key, value in value_schema.items() if key != "required"} if is_sent_as_text else value_schema
    )
    # A valid value with nothing to break only delays the schema channel.
    positive_strategy = (
        _positive_strategy(
            schema, validator_cls, custom_formats=custom_formats, format_lengths=format_lengths, alphabet=alphabet
        )
        if has_value_targets(breakable)
        else None
    )
    if positive_strategy is not None:

        def is_visible_to_server(value: JsonValue, mutation: Mutation) -> bool:
            if not is_sent_as_text:
                return True
            # Missing required parameters come from the schema channel, which lists them.
            if not mutation.path:
                return False
            # An emptied path parameter leaves a URL of another operation.
            if location == ParameterLocation.PATH and mutation.new_value == "":
                return False
            container = cast("dict[str, Any]", value)
            name = mutation.path[0]
            return name not in container or not parameter_reads_as_valid(
                name, container[name], get_validator_ignoring_custom_formats(parameter_cache_key)
            )

        # Failing every format would pass an unchanged valid value with a format field as negative data
        mutated_strategy = _with_value_channel(
            mutated_strategy,
            positive_strategy,
            value_schema,
            get_validator_ignoring_custom_formats(validator_cache_key),
            location,
            name_to_uri,
            is_visible_to_server,
        )
    if location == ParameterLocation.BODY and media_type is not None and is_json(media_type):
        return _with_syntax_fuzzing(mutated_strategy, location)

    return mutated_strategy


def _positive_strategy(
    schema: JsonSchema,
    validator_cls: type[jsonschema_rs.Validator],
    *,
    custom_formats: dict[str, st.SearchStrategy[str]],
    format_lengths: dict[str, FormatLengths],
    alphabet: Alphabet,
) -> st.SearchStrategy | None:
    """Valid values to break one leaf at a time, or None when the schema has none to offer."""
    try:
        candidate = build(
            schema,
            draft=CANONICALIZE_DRAFT_BY_VALIDATOR[validator_cls],
            formats=custom_formats,
            format_lengths=format_lengths,
            alphabet=alphabet,
        )
        candidate.validate()
    except (InvalidArgument, InvalidSchema):
        return None
    if candidate.is_empty:
        return None
    return candidate


def _with_value_channel(
    mutated_strategy: st.SearchStrategy,
    positive_strategy: st.SearchStrategy,
    schema: JsonSchemaObject,
    real_validator: jsonschema_rs.Validator,
    location: ParameterLocation,
    name_to_uri: dict[str, str] | None,
    is_visible_to_server: Callable[[JsonValue, Mutation], bool],
) -> st.SearchStrategy:
    """Sometimes break a single leaf of a valid value instead of mutating the schema."""

    @st.composite
    def hybrid(draw: Any) -> GeneratedValue:
        random = draw(uniform_randoms())
        if random.random() < VALUE_CHANNEL_PROBABILITY:
            positive = draw(positive_strategy)
            targets = collect_value_targets(positive, schema, name_to_uri=name_to_uri)
            if not targets:
                return draw(mutated_strategy)
            target_path, schema_pointer, _value, keyword, schema_at_path = draw(st.sampled_from(targets))
            # Breaking happens in place, and positive draws can share objects across draws (e.g. `enum` members).
            broken, original_value, new_value = apply_value_channel(
                deepclone(positive), target_path, keyword, schema_at_path
            )
            # A permissive schema may accept the broken value; fall back to schema mutation to avoid a false positive.
            # Binary values validate as "", so structure-level keywords still apply.
            value_for_validation = _strip_binary(broken) if contains_binary(broken) else broken
            if real_validator.is_valid(value_for_validation):
                return draw(mutated_strategy)
            mutation = Mutation(
                path=target_path,
                parameter_location=location,
                schema_pointer=schema_pointer,
                channel=MutationChannel.VALUE,
                operator=OperatorKind.VALUE_VIOLATOR,
                keywords=(keyword,),
                parameter=str(target_path[-1]) if target_path else None,
                original_value=original_value,
                new_value=new_value,
            )
            if not is_visible_to_server(broken, mutation):
                return draw(mutated_strategy)
            return GeneratedValue(broken, MutationMetadata(mutations=(mutation,)))
        return draw(mutated_strategy)

    return hybrid()


def _syntax_fuzzing_metadata(location: ParameterLocation) -> MutationMetadata:
    return MutationMetadata(
        mutations=(
            Mutation(
                path=(),
                parameter_location=location,
                schema_pointer="",
                channel=MutationChannel.SCHEMA,
                operator=OperatorKind.SYNTAX_FUZZING,
                keywords=(),
                parameter=None,
                original_value=None,
                new_value=None,
            ),
        )
    )


def _with_syntax_fuzzing(mutated_strategy: st.SearchStrategy, location: ParameterLocation) -> st.SearchStrategy:
    """Sometimes send random bytes that are not JSON at all."""
    syntax_fuzzing_strategy = _random_non_json_bytes().map(
        lambda data: GeneratedValue(data, _syntax_fuzzing_metadata(location))
    )

    @st.composite
    def with_syntax_fuzzing(draw: Any) -> GeneratedValue:
        random = draw(uniform_randoms())
        if random.random() < SYNTAX_FUZZING_PROBABILITY:
            return draw(syntax_fuzzing_strategy)
        return draw(mutated_strategy)

    return with_syntax_fuzzing()


def is_non_empty_query(query: dict[str, Any]) -> bool:
    result = []
    for key, values in query.items():
        if isinstance(values, str) or not hasattr(values, "__iter__"):
            values = [values]
        for value in values:
            if value is not None:
                result.append(
                    (
                        key.encode("utf-8") if isinstance(key, str) else key,
                        value.encode("utf-8") if isinstance(value, str) else value,
                    )
                )
    return urlencode(result, doseq=True) != ""


@st.composite
def mutated_schemas(
    draw: Draw,
    *,
    keywords: Schema,
    non_keywords: Schema,
    location: ParameterLocation,
    media_type: str | None,
    allow_extra_parameters: bool,
    name_to_uri: dict[str, str] | None = None,
    target_descriptors: tuple[MutationTargetDescriptor, ...],
) -> Any:
    return MutationContext(
        keywords=keywords,
        non_keywords=non_keywords,
        location=location,
        media_type=media_type,
        allow_extra_parameters=allow_extra_parameters,
        name_to_uri=name_to_uri,
        target_descriptors=target_descriptors,
    ).mutate(draw)

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache, partial
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import urlencode

import jsonschema_rs
from hypothesis import reject
from hypothesis import strategies as st
from hypothesis.errors import InvalidArgument
from jsonschema_rs import canonical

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
    schema_with_bundle,
    supplemental_formats,
)
from schemathesis.core.jsonschema.patterns import matches_every_string
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue, as_object_schema, iter_objects
from schemathesis.core.media_types import is_json, is_json_sequence, is_xml_lenient
from schemathesis.core.mutations import MutationMetadata, OperatorKind
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import deepclone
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
from schemathesis.specs.openapi.sent_parameters import readings_of_any_text
from schemathesis.specs.openapi.utils import xml_null_readings
from schemathesis.transport.serialization import Binary, contains_binary, json_sequence_readings

SYNTAX_FUZZING_PROBABILITY = 0.25
VALUE_CHANNEL_PROBABILITY = 0.3
# Arguments: parameter name, values of all parameters, their mutations, validator replacing the parameter's own.
SentValueCheck = Callable[[str, dict[str, Any], Sequence[Mutation], jsonschema_rs.Validator | None], bool]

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


def _checks_rejecting_custom_formats(
    validator_cls: type[jsonschema_rs.Validator], custom_format_names: frozenset[str]
) -> dict[str, Callable[[str], bool]]:
    """Check standard formats for real and fail the rest (enables format-violating fuzzing); skip `binary`/`byte`."""
    formats: dict[str, Callable[[str], bool]] = dict(supplemental_formats(validator_cls) or {})
    natively_validated = VALIDATED_FORMATS_BY_DRAFT.get(validator_cls, frozenset())
    for name in custom_format_names - _UNCHECKED_FORMATS - natively_validated - formats.keys():
        formats[name] = _standard_format_check(name) if name in STANDARD_FORMATS else _always_invalid
    return formats


@lru_cache
def get_validator_rejecting_custom_formats(cache_key: CacheKey) -> jsonschema_rs.Validator:
    """A validator that no value of a custom format passes."""
    return cache_key.validator_cls(
        cache_key.schema,
        formats=_checks_rejecting_custom_formats(cache_key.validator_cls, cache_key.custom_format_names),
        validate_formats=True,
        pattern_options=FANCY_REGEX_OPTIONS,
    )


def accepts_any_text(parameter: OpenApiParameter, custom_format_names: frozenset[str]) -> bool:
    """Whether servers read every text sent for a parameter as a valid value; `False` if that is unknown."""
    validator_cls = parameter.adapter.jsonschema_validator_cls
    canonicalize = partial(
        jsonschema_rs.canonicalize,
        draft=CANONICALIZE_DRAFT_BY_VALIDATOR[validator_cls],
        # The checks that generated values have to fail.
        formats=_checks_rejecting_custom_formats(validator_cls, custom_format_names),
        validate_formats=True,
        ignore_unknown_formats=True,
        pattern_options=FANCY_REGEX_OPTIONS,
    )

    def accepts(schema: JsonSchema) -> bool:
        accepted = canonicalize(schema)
        return any(accepted.covers(reading) is canonical.Containment.YES for reading in readings)

    try:
        schema = resolve_ref_keeping_bundle(deepclone(as_object_schema(parameter.validation_schema)))
        for node in iter_objects(schema):
            pattern = node.get("pattern")
            if isinstance(pattern, str) and matches_every_string(pattern):
                del node["pattern"]
        readings = [canonicalize(reading) for reading in readings_of_any_text(parameter)]
        # Servers accept a text that fits several `oneOf` branches, so one branch open to any text is enough.
        branches = schema.get("oneOf")
        if isinstance(branches, list) and any(accepts(schema_with_bundle(branch, schema)) for branch in branches):
            del schema["oneOf"]
        return accepts(schema)
    except ValueError:
        return False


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
    stays_invalid: SentValueCheck | None = None,
    alphabet: Alphabet | None = None,
    format_lengths: dict[str, FormatLengths] | None = None,
) -> st.SearchStrategy:
    """Strategy for `GeneratedValue` instances that do not match `schema`, with mutation metadata.

    `validation_schema`, with `prefixItems` intact, only builds the runtime validator; defaults to `schema`.
    `stays_invalid` tells whether a mutated parameter is still invalid once servers read what is sent for it.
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
        schemas_by_parameter = property_schemas(container)

    def is_negative_as_sent(
        values: dict[str, Any], mutations: Sequence[Mutation], *, negates_format: bool = False
    ) -> bool:
        """Whether every mutated parameter is still invalid once sent."""
        if stays_invalid is None:
            return True
        for name in {str(mutation.path[0]) for mutation in mutations if mutation.path}:
            # Any value fits a custom format unless a validator rejects it on principle.
            parameter_validator = (
                get_validator_rejecting_custom_formats(
                    CacheKey(
                        operation_label, location, schemas_by_parameter[name], validator_cls, frozenset(custom_formats)
                    )
                )
                if negates_format and name in schemas_by_parameter
                else None
            )
            if not stays_invalid(name, values, mutations, parameter_validator):
                return False
        return True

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
            strategy = strategy.filter(
                lambda value: (
                    filter_values(value, chosen)
                    # Parameter containers are always objects.
                    and is_negative_as_sent(
                        cast("dict[str, Any]", value), metadata.mutations, negates_format=negates_format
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
            return is_negative_as_sent(cast("dict[str, Any]", value), (mutation,))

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

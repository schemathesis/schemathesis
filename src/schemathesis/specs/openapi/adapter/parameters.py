from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from itertools import chain
from random import Random
from typing import TYPE_CHECKING, Any, assert_never, cast
from urllib.parse import unquote

import jsonschema_rs

from schemathesis.config import GenerationConfig
from schemathesis.core import NOT_SET, NotSet, media_types
from schemathesis.core.adapter import OperationParameter
from schemathesis.core.errors import InvalidSchema, RefResolutionError, unresolvable_reference
from schemathesis.core.file_samples import iter_media_type_file_samples
from schemathesis.core.jsonschema import (
    VALIDATED_FORMATS_BY_DRAFT,
    BundleError,
    Bundler,
    bundled_name,
    collect_object_properties,
    iter_composed,
    make_validator,
    passes_validator,
    property_schemas,
    resolve_ref_in_bundle_of,
    resolve_ref_in_own_bundle,
    resolve_ref_keeping_bundle,
    schema_with_bundle,
    try_make_validator,
)
from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY, BundleCache, without_bundle
from schemathesis.core.jsonschema.resolver import Resolver
from schemathesis.core.jsonschema.types import (
    JsonSchema,
    JsonSchemaObject,
    JsonValue,
    as_object_schema,
    get_types,
    iter_objects,
)
from schemathesis.core.media_types import is_form, is_json_sequence, is_positional_multipart, is_sse
from schemathesis.core.parameters import HEADER_LOCATIONS, ParameterLocation, SkippedParameter
from schemathesis.core.transforms import deepclone, format_body_path, jsonify_python_specific_types
from schemathesis.core.validation import check_header_name
from schemathesis.generation.feedback import NO_FEEDBACK, FeedbackSources
from schemathesis.generation.hypothesis import uniform_randoms
from schemathesis.generation.jsonschema.builder import EMPTY_STRATEGY
from schemathesis.generation.modes import GenerationMode
from schemathesis.generation.value import (
    MISSING,
    GeneratedValue,
    as_generated_value,
    constant_value_at_draw,
    get_at_path,
    prune_overwritten_constants,
)
from schemathesis.python._constants.pool import ConstantDraw, ConstantsPool, ConstantType, ConstantValue, Origin
from schemathesis.resources import ExtraDataSource, SemanticDraw
from schemathesis.schemas import APIOperation, ParameterSet
from schemathesis.specs.openapi.adapter.protocol import ParameterAdapter, is_draft_2020_12
from schemathesis.specs.openapi.adapter.references import (
    example_object_value,
    iter_example_values,
    maybe_resolve_with_resolver,
    resolve_example_references,
    resolve_media_type_object,
)
from schemathesis.specs.openapi.adapter.responses import json_sequence_schema
from schemathesis.specs.openapi.adapter.validators import ensure_object
from schemathesis.specs.openapi.converter import permit_forbidden_properties, to_json_schema
from schemathesis.specs.openapi.formats import HEADER_FORMAT, STRING_FORMATS
from schemathesis.specs.openapi.headers import KNOWN_HEADER_FORMATS
from schemathesis.specs.openapi.sent_bodies import readings_of_any_body, sent_body_reads_as_valid
from schemathesis.specs.openapi.sent_parameters import is_invalid_as_sent, readings_of_any_text
from schemathesis.specs.openapi.serialization import (
    build_urlencoded_serializer,
    name_as_written,
    urlencoded_field_definitions,
)
from schemathesis.specs.openapi.utils import parameter_types
from schemathesis.transport.multipart import FormField, default_field_content_type
from schemathesis.transport.serialization import (
    Binary,
    encode_generated_cookies,
    encode_urlencoded,
    quote_all,
    quote_generated,
)

if TYPE_CHECKING:
    from hypothesis import strategies as st

    from schemathesis.config._dictionaries import DictionaryBinding
    from schemathesis.core.error_feedback import ErrorFeedbackStore
    from schemathesis.core.mutations import Mutation
    from schemathesis.generation.dictionaries import PairedEntries
    from schemathesis.specs.openapi.extra_data_source import (
        CapturedVariant,
        OpenApiExtraDataSource,
        VariantUsageTracker,
    )
    from schemathesis.specs.openapi.negative import SentValueCheck
    from schemathesis.specs.openapi.negative.mutations import MutationTargetDescriptor
    from schemathesis.specs.openapi.schemas import OpenApiOperation
    from schemathesis.specs.openapi.semantic_pool import LeafDescriptor, SemanticValueIndex


MISSING_SCHEMA_OR_CONTENT_MESSAGE = (
    "Can not generate data for {location} parameter `{name}`! "
    "It should have either `schema` or `content` keywords defined"
)

EMPTY_CONTENT_MESSAGE = (
    "Can not generate data for {location} parameter `{name}`! Its `content` must contain exactly one entry"
)

INVALID_SCHEMA_MESSAGE = (
    "Can not generate data for {location} parameter `{name}`! Its schema should be an object or boolean, got {schema}"
)

# Some specs write `query` as `querystring`; other values map to UNKNOWN at the call site.
# `body` is one of them: Swagger 2.0 bodies are built separately, and Open API 3 has no such location.
_IN_TO_LOCATION: dict[str | None, ParameterLocation] = {
    "query": ParameterLocation.QUERY,
    "querystring": ParameterLocation.QUERY,
    "header": ParameterLocation.HEADER,
    "path": ParameterLocation.PATH,
    "cookie": ParameterLocation.COOKIE,
    None: ParameterLocation.UNKNOWN,
}

# Shared key when no parameters are excluded, so cache lookups don't allocate.
_EMPTY_EXCLUDE_KEY: frozenset[str] = frozenset()

# Chance to draw a captured resource value instead of generating one.
CAPTURED_VALUES_PROBABILITY = 0.8

# Chance of negative data when captured values exist; low, so most cases reach deeper application logic.
NEGATIVE_STRATEGY_PROBABILITY = 0.2
# Generation settings a built strategy depends on: codec, `\x00`, header characters, extra parameters, dictionaries.
GenerationCacheKey = tuple[str | None, bool, str | None, bool, frozenset[tuple[str, "DictionaryBinding"]]]
# Feedback generation, semantic index and constants source identities, and the generation settings a strategy uses.
StrategyCacheKey = tuple[int | None, int | None, int | None, int, GenerationCacheKey]

# Chance to bias path integers positive: most REST APIs use positive resource IDs.
PATH_INTEGER_POSITIVE_BIAS = 0.8

# Chance to use a schema example; the rest stays generated for exploration.
EXAMPLE_USAGE_PROBABILITY = 0.20

# Low so injected constants seed exploration without crowding out hypothesis-generated values.
CONSTANTS_OVERLAY_PROBABILITY = 0.15

# Keywords that settle a parameter's type on their own; a default beside them would narrow it.
_TYPE_DECIDING_KEYWORDS = ("anyOf", "oneOf", "allOf", "not", "$ref", "enum", "const")


def build_semantic_overlay(
    inner_strategy: st.SearchStrategy,
    leaf_descriptors: list[LeafDescriptor],
    semantic_index: SemanticValueIndex,
    validator_cls: type[jsonschema_rs.Validator],
    container_schema: JsonSchema | None = None,
    name_only: bool = False,
) -> st.SearchStrategy:
    """Replace generated leaf values with semantic-pool draws; a draw that breaks ``container_schema`` is reverted."""
    from hypothesis import strategies as st

    from schemathesis.specs.openapi.semantic_pool import (
        SEMANTIC_OVERLAY_BODY_PROBABILITY,
        SEMANTIC_OVERLAY_PROBABILITY,
    )

    paired: list[tuple[LeafDescriptor, jsonschema_rs.Validator | None]] = []
    for descriptor in leaf_descriptors:
        try:
            validator = make_validator(descriptor.schema, validator_cls)
        except jsonschema_rs.ValidationError:
            # Malformed leaf schema (e.g. invalid regex); fall through with no leaf gate.
            validator = None
        paired.append((descriptor, validator))

    container_validator = None if container_schema is None else try_make_validator(container_schema, validator_cls)

    @st.composite
    def overlaid(draw: st.DrawFn) -> JsonValue | GeneratedValue:
        base = draw(inner_strategy)
        inner = as_generated_value(base)
        body = inner.value
        if not isinstance(body, dict):
            return base
        random = draw(uniform_randoms())
        if random.random() >= SEMANTIC_OVERLAY_BODY_PROBABILITY:
            return base
        # The inner strategy may return a shared example dict; copy only when a substitution fires
        copied = False
        new_draws: list[SemanticDraw] | None = None
        for descriptor, validator in paired:
            if random.random() >= SEMANTIC_OVERLAY_PROBABILITY:
                continue
            candidates = semantic_index.lookup(
                type_token=descriptor.type,
                format_token=descriptor.format,
                pattern_hash=descriptor.pattern_hash,
                normalized_name=descriptor.normalized_name,
                name_only=name_only,
            )
            if not candidates:
                continue
            candidate = draw(st.sampled_from(candidates))
            value = candidate.value
            if validator is not None and not passes_validator(value, validator):
                continue
            if not copied:
                body = deepclone(body)
                copied = True
            original = get_at_path(body, descriptor.path)
            if original is MISSING:
                continue
            _set_at_path(body, descriptor.path, value)
            if container_validator is not None and not passes_validator(body, container_validator):
                _set_at_path(body, descriptor.path, original)
                continue
            if new_draws is None:
                new_draws = []
            new_draws.append(
                SemanticDraw(
                    path=descriptor.path,
                    type_token=descriptor.type,
                    format_token=descriptor.format,
                    pattern_hash=descriptor.pattern_hash,
                    normalized_name=descriptor.normalized_name,
                    value=value,
                    source_operation=candidate.source_operation,
                )
            )
        if new_draws is None and not isinstance(base, GeneratedValue):
            return body
        return replace(
            inner,
            value=body,
            semantic_draws=(*inner.semantic_draws, *(new_draws or ())),
            constants_draws=prune_overwritten_constants(inner.constants_draws, body),
        )

    return overlaid()


def _without_security_parameters(
    schema_properties: dict, operation: OpenApiOperation, location: ParameterLocation
) -> dict:
    """Drop properties that hold credentials: a collected credential would make generated auth valid."""
    from schemathesis.specs.openapi._auth_retry import get_security_parameters

    names = {parameter.name for parameter in get_security_parameters(operation) if parameter.location == location}
    if not names:
        return schema_properties
    return {name: schema for name, schema in schema_properties.items() if name not in names}


def _is_generatable_constant(value: ConstantValue, generation_config: GenerationConfig, *, header_like: bool) -> bool:
    """Whether a collected literal is a value generation was allowed to produce in the first place."""
    if not isinstance(value, str):
        return True
    if not generation_config.allow_x00 and "\x00" in value:
        return False
    excluded = generation_config.exclude_header_characters
    if header_like and excluded and any(char in value for char in excluded):
        return False
    codec = generation_config.codec
    if codec is not None:
        try:
            value.encode(codec)
        except UnicodeEncodeError:
            return False
    return True


def build_constants_overlay_strategy(
    inner: st.SearchStrategy,
    *,
    source: ConstantsPool,
    schema_properties: dict,
    validator_cls: type,
    location: str,
    generation_config: GenerationConfig,
    container_schema: dict | None = None,
    probability: float = CONSTANTS_OVERLAY_PROBABILITY,
) -> st.SearchStrategy:
    """Substitute object properties with schema-valid constants from the SUT at `probability`.

    A substitution that breaks `container_schema` is discarded.
    """
    from hypothesis import strategies as st

    from schemathesis.openapi.generation.filters import is_valid_header

    # A header or cookie constant the header filter rejects would discard the whole case; screen it out here
    header_like = location in HEADER_LOCATIONS

    # Property path -> schema-valid pool values with their origins
    candidates: dict[tuple[str, ...], list[tuple[ConstantValue, Origin | None]]] = {}
    if location == "body":
        root_schema = container_schema or {"type": "object", "properties": schema_properties}
        leaves = _body_constant_leaves(root_schema, schema_properties, validator_cls)
    else:
        leaves = (((name,), schema) for name, schema in schema_properties.items() if isinstance(schema, dict))
    for path, schema in leaves:
        # Property schemas keep bundled `$ref`s into the container; splice the bundle in so they resolve
        leaf_schema = schema_with_bundle(schema, container_schema) if isinstance(container_schema, dict) else schema
        # A dict stays a dict with the bundle added
        keys = _constant_types_for(cast(JsonSchemaObject, leaf_schema), validator_cls)
        if location != "body":
            # Only a request body can hold a `Binary` constant
            keys = tuple(key for key in keys if key != "bytes")
        pool_values: list[tuple[ConstantValue, Origin | None]] = []
        for key in keys:
            if source.has_values_for(key):
                for entry in source.entries_for(key):
                    value = Binary(entry.value) if isinstance(entry.value, bytes) else entry.value
                    if not _is_generatable_constant(value, generation_config, header_like=header_like):
                        continue
                    pool_values.append((value, entry.origins[0] if entry.origins else None))
        if not pool_values:
            continue
        try:
            validator = make_validator(leaf_schema, validator_cls)
        except Exception:
            continue
        valid = tuple(
            (value, origin)
            for value, origin in pool_values
            # Validation passes any `Binary` value, so check the length of its raw bytes instead
            if (
                _binary_length_fits(value.data, schema)
                if isinstance(value, Binary)
                else passes_validator(value, validator)
            )
        )
        if header_like:
            valid = tuple(
                (value, origin)
                for value, origin in valid
                if not isinstance(value, str) or is_valid_header({path[-1]: value})
            )
        if valid:
            candidates.setdefault(path, []).extend(valid)

    if not candidates:
        return inner

    container_validator = None
    if isinstance(container_schema, dict):
        try:
            container_validator = make_validator(container_schema, validator_cls)
        except Exception:
            container_validator = None

    @st.composite  # type: ignore[untyped-decorator,unused-ignore]
    def overlay(draw: st.DrawFn) -> Any:
        produced = draw(inner)
        random = draw(st.randoms())
        value = produced.value if isinstance(produced, GeneratedValue) else produced
        if not isinstance(value, dict):
            return produced

        # Copy only when a substitution fires, which is rare at this probability
        new_value: dict[str, Any] | None = None
        new_draws: list[ConstantDraw] = []
        for path, valid_values in candidates.items():
            if get_at_path(value, path) is MISSING:
                continue
            if random.random() >= probability:
                continue
            chosen, origin = random.choice(valid_values)
            if new_value is None:
                new_value = deepclone(value)
            _set_at_path(new_value, path, chosen)
            new_draws.append(
                ConstantDraw(
                    location=location,
                    parameter_name=path[-1],
                    value=chosen.data if isinstance(chosen, Binary) else chosen,
                    origin=origin,
                    body_path=format_body_path(path) if location == "body" else None,
                )
            )

        if new_value is None:
            return produced

        # Leaf validation misses cross-field constraints
        if not passes_validator(new_value, container_validator):
            return produced

        generated = as_generated_value(produced)
        return replace(generated, value=new_value, constants_draws=(*generated.constants_draws, *new_draws))

    return overlay()


def _body_constant_leaves(
    root_schema: JsonSchemaObject, schema_properties: dict, validator_cls: type
) -> Iterator[tuple[tuple[str, ...], JsonSchemaObject]]:
    # Properties the caller leaves out get their values elsewhere and must not receive constants.
    excluded = collect_object_properties(root_schema)[0].keys() - schema_properties.keys()
    return (
        (path, schema)
        for path, schema in _iter_constant_leaves(root_schema, root_schema=root_schema, validator_cls=validator_cls)
        if path[0] not in excluded
    )


def _iter_constant_leaves(
    schema: JsonSchemaObject,
    *,
    root_schema: JsonSchemaObject,
    validator_cls: type,
    path: tuple[str, ...] = (),
    depth: int = 0,
) -> Iterator[tuple[tuple[str, ...], JsonSchemaObject]]:
    from schemathesis.specs.openapi.semantic_pool import DEFAULT_MAX_DEPTH

    if depth > DEFAULT_MAX_DEPTH:
        return
    schema = resolve_ref_in_bundle_of(schema, root_schema)
    if path and _constant_types_for(schema, validator_cls):
        yield path, schema
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, subschema in properties.items():
            if isinstance(name, str) and isinstance(subschema, dict):
                yield from _iter_constant_leaves(
                    subschema,
                    root_schema=root_schema,
                    validator_cls=validator_cls,
                    path=(*path, name),
                    depth=depth + 1,
                )
    for keyword in ("allOf", "oneOf", "anyOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict):
                    yield from _iter_constant_leaves(
                        branch,
                        root_schema=root_schema,
                        validator_cls=validator_cls,
                        path=path,
                        depth=depth + 1,
                    )


def _binary_length_fits(data: bytes, schema: JsonSchemaObject) -> bool:
    length = len(data)
    minimum = schema.get("minLength")
    if isinstance(minimum, int) and length < minimum:
        return False
    maximum = schema.get("maxLength")
    return not (isinstance(maximum, int) and length > maximum)


def _constant_types_for(schema: JsonSchemaObject, validator_cls: type) -> tuple[ConstantType, ...]:
    # Object and array schemas take no scalar constants; without `type` they would report every type
    if schema.keys() & {"properties", "items", "additionalProperties"}:
        return ()
    fmt = schema.get("format")
    if fmt == "binary" and schema.keys() & {"enum", "const", "pattern"}:
        return ()
    validated_formats = VALIDATED_FORMATS_BY_DRAFT.get(validator_cls, frozenset())
    for node in iter_composed(schema, schema.get(BUNDLE_STORAGE_KEY)):
        # An unenforced `format` lets through constants the SUT rejects (`phone`); `binary` gets a length check
        if "format" in node and node["format"] != "binary" and node["format"] not in validated_formats:
            return ()
    result: list[ConstantType] = []

    def add(key: ConstantType) -> None:
        if key not in result:
            result.append(key)

    for json_type in parameter_types(schema):
        if json_type == "string":
            add("bytes" if fmt == "binary" else "string")
        elif json_type == "integer":
            add("integer")
        elif json_type == "number":
            add("float")
            add("integer")
    return tuple(result)


@dataclass(slots=True, frozen=True)
class _CapturedStrategy:
    """Strategy built over captured variants, valid while they and every other source stay the same."""

    key: StrategyCacheKey
    variants: list[CapturedVariant] | None
    strategy: st.SearchStrategy

    def matches(
        self, key: StrategyCacheKey, captured: tuple[list[CapturedVariant], VariantUsageTracker] | None
    ) -> bool:
        return self.variants is (captured[0] if captured is not None else None) and self.key == key


def _captured_variants_active(extra_data_source: ExtraDataSource | None, operation: APIOperation) -> bool:
    """Whether caching would freeze captured resource values; semantic-only sources read live data."""
    if extra_data_source is None:
        return False
    from schemathesis.specs.openapi.extra_data_source import OpenApiExtraDataSource

    if not isinstance(extra_data_source, OpenApiExtraDataSource):
        return True
    return operation.label in extra_data_source.consumer_labels


def _semantic_cache_key(extra_data_source: ExtraDataSource | None) -> int | None:
    """Identity of the semantic index the overlay binds at build time, or `None` without an overlay."""
    semantic_index = _semantic_index(extra_data_source)
    return id(semantic_index) if semantic_index is not None else None


def _semantic_index(extra_data_source: ExtraDataSource | None) -> SemanticValueIndex | None:
    if extra_data_source is None:
        return None
    # OpenAPI operations only receive OpenAPI data sources, and `isinstance` against a protocol subclass is slow.
    return cast("OpenApiExtraDataSource", extra_data_source).semantic_index


@dataclass(slots=True)
class StrategyRequest:
    """What a strategy for one request location is built from."""

    operation: OpenApiOperation
    generation_config: GenerationConfig
    generation_mode: GenerationMode
    feedback: FeedbackSources
    mix_examples: bool
    paired: PairedEntries | None


def _strategy_cache_key(
    operation: APIOperation, generation_config: GenerationConfig, feedback: FeedbackSources, mix_examples: bool
) -> StrategyCacheKey | None:
    """Identity of every live source and generation setting a built strategy closes over, or None to skip caching."""
    if not mix_examples:
        return None
    error_feedback = feedback.error_feedback
    constants_value_source = feedback.constants_value_source
    return (
        error_feedback.generation if error_feedback is not None else None,
        _semantic_cache_key(feedback.extra_data_source),
        id(constants_value_source) if constants_value_source is not None else None,
        operation.schema.suggestions.generation(operation.label),
        (
            generation_config.codec,
            generation_config.allow_x00,
            generation_config.exclude_header_characters,
            generation_config.allow_extra_parameters,
            frozenset(generation_config.dictionaries.items()),
        ),
    )


def _adjusted_schema(
    schema: JsonSchema,
    operation: APIOperation,
    location: ParameterLocation,
    error_feedback: ErrorFeedbackStore | None,
) -> JsonSchema:
    """Apply constraints the API has demonstrated through its error responses."""
    if error_feedback is None:
        return schema
    from schemathesis.specs.openapi.error_feedback import apply_adjustments

    return apply_adjustments(operation=operation, location=location, schema=schema, store=error_feedback)


def _captured_variants(
    extra_data_source: ExtraDataSource | None,
    operation: APIOperation,
    location: ParameterLocation,
    schema: JsonSchema,
) -> tuple[list[CapturedVariant], VariantUsageTracker] | None:
    """Values captured from earlier responses that fit this location, with the tracker that records their use."""
    if extra_data_source is None:
        return None
    extra_data_source = cast("OpenApiExtraDataSource", extra_data_source)
    if isinstance(schema, dict):
        schema = resolve_ref_keeping_bundle(schema)
    variants = extra_data_source.get_captured_variants(operation=operation, location=location, schema=schema)
    if variants is None:
        return None
    return variants, extra_data_source.operation_usage_tracker(operation)


def _with_semantic_values(
    strategy: st.SearchStrategy,
    schema: JsonSchemaObject,
    semantic_index: SemanticValueIndex | None,
    validator_cls: type[jsonschema_rs.Validator],
    *,
    name_only: bool = False,
) -> st.SearchStrategy:
    if semantic_index is None:
        return strategy
    from schemathesis.specs.openapi.semantic_pool import iter_consumer_leaves

    leaf_descriptors = iter_consumer_leaves(schema)
    if not leaf_descriptors:
        return strategy
    return build_semantic_overlay(
        strategy, leaf_descriptors, semantic_index, validator_cls, container_schema=schema, name_only=name_only
    )


def _mix_negative_into_positive(
    positive_strategy: st.SearchStrategy, negative_strategy: st.SearchStrategy
) -> st.SearchStrategy:
    from hypothesis import strategies as st

    # Values from a captured variant arrive wrapped already; wrap the rest
    positive_strategy = positive_strategy.map(as_generated_value)

    @st.composite
    def choose_strategy(draw: st.DrawFn) -> GeneratedValue:
        random = draw(uniform_randoms())
        if random.random() < NEGATIVE_STRATEGY_PROBABILITY:
            return draw(negative_strategy)
        return draw(positive_strategy)

    return choose_strategy()


def _collect_parameter_examples(
    items: Sequence[OpenApiParameter],
    exclude_key: frozenset[str],
    adjusted_properties: object,
    validator_cls: type[jsonschema_rs.Validator],
) -> tuple[dict[str, list[Any]], dict[str, dict[str, JsonValue]]]:
    """Schema-valid examples per parameter, plus the named ones among them."""
    parameter_examples: dict[str, list[Any]] = {}
    named_examples: dict[str, dict[str, JsonValue]] = {}
    for param in items:
        if param.name in exclude_key or not param.examples:
            continue
        # A parameter the API rejected as unknown is gone from the adjusted schema; so are its examples.
        if isinstance(adjusted_properties, dict) and param.name not in adjusted_properties:
            continue
        # Inferred constraints evict examples the API has shown to be invalid
        validation_schema = param.validation_schema
        if isinstance(adjusted_properties, dict) and isinstance(validation_schema, dict):
            inferred = adjusted_properties.get(param.name)
            if isinstance(inferred, dict):
                validation_schema = {**validation_schema, **inferred}
        valid = filter_schema_valid_examples(param.examples, validation_schema, validator_cls)
        if valid:
            parameter_examples[param.name] = valid
            named = {
                example_name: value
                for example_name, value in param.named_examples.items()
                if any(value is candidate for candidate in valid)
            }
            if named:
                named_examples[param.name] = named
    return parameter_examples, named_examples


def _with_parameter_examples(
    strategy: st.SearchStrategy,
    items: Sequence[OpenApiParameter],
    exclude_key: frozenset[str],
    adjusted_properties: object,
    validator_cls: type[jsonschema_rs.Validator],
) -> st.SearchStrategy:
    """Mix in schema examples (20% example, 80% generated per parameter)."""
    parameter_examples, named_examples = _collect_parameter_examples(
        items, exclude_key, adjusted_properties, validator_cls
    )
    if not parameter_examples:
        return strategy
    parameter_examples, correlated_examples = split_correlated_examples(parameter_examples, named_examples)
    return build_parameter_example_aware_strategy(strategy, parameter_examples, correlated_examples)


def _with_positive_path_integers(
    strategy: st.SearchStrategy, schema: JsonSchemaObject, validator_cls: type[jsonschema_rs.Validator]
) -> st.SearchStrategy:
    integer_validators = _integer_property_validators(schema, validator_cls)
    if not integer_validators:
        return strategy
    return build_positive_biased_path_strategy(strategy, integer_validators)


def _with_dictionary_values(
    strategy: st.SearchStrategy,
    operation: APIOperation,
    location: ParameterLocation,
    schema: JsonSchemaObject,
    generation_config: GenerationConfig,
    generation_mode: GenerationMode,
    paired: PairedEntries | None,
) -> st.SearchStrategy:
    from schemathesis.generation.dictionaries import (
        build_dictionary_overlay_strategy,
        build_pointer_dictionary_overlay_strategy,
        resolve_item_bindings,
        resolve_parameter_bindings,
    )

    properties = property_schemas(schema)
    validator_cls = operation.schema.adapter.jsonschema_validator_cls
    build_schema_strategy = _schema_strategy_builder(operation, location, generation_config)
    bindings = resolve_parameter_bindings(
        operation=operation, location=location, properties=properties, generation_config=generation_config
    )
    if bindings:
        strategy = build_dictionary_overlay_strategy(
            strategy,
            bindings=bindings,
            operation_label=operation.label,
            parameter_location=location,
            schema_properties=properties,
            validator_cls=validator_cls,
            generation_mode=generation_mode,
            build_schema_strategy=build_schema_strategy,
            paired=paired,
        )
    item_bindings = resolve_item_bindings(operation=operation, location=location, schema=schema)
    if item_bindings:
        strategy = build_pointer_dictionary_overlay_strategy(
            strategy,
            bindings=item_bindings,
            operation_label=operation.label,
            container_schema=schema,
            validator_cls=validator_cls,
            generation_mode=generation_mode,
            build_schema_strategy=build_schema_strategy,
        )
    return strategy


def _schema_strategy_builder(
    operation: APIOperation, location: ParameterLocation, generation_config: GenerationConfig
) -> Callable[[JsonSchemaObject], st.SearchStrategy]:
    """Strategies for suggested schemas, built like the ones for the schemas the API declares at that location."""
    from schemathesis.specs.openapi._hypothesis import make_positive_strategy

    validator_cls = operation.schema.adapter.jsonschema_validator_cls
    return lambda schema: make_positive_strategy(
        schema, operation.label, location, None, generation_config, validator_cls
    )


def _quote_path_safe(value: dict[str, Any], quote_values: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Quote path parameter values, preserving invalid inputs for later filtering."""
    try:
        return quote_values(dict(value))
    except UnicodeEncodeError:
        return value


def _parameter_writer(
    location: ParameterLocation, serialize: Callable[[Any], Any] | None, items: Sequence[OpenApiParameter]
) -> Callable[..., dict[str, Any]]:
    """How the values of headers, cookies and negative parameters are written into a request."""
    encode_cookies = cookie_encoder(items) if location == ParameterLocation.COOKIE else None
    quote_values = partial(quote_generated, listed=listed_path_values(items))

    def write(values: dict[str, Any], entries: Collection[str] = ()) -> dict[str, Any]:
        # Serializers replace values in place.
        values = dict(values)
        if encode_cookies is not None:
            values = encode_cookies(values, entries=entries)
        if serialize is not None:
            values = serialize(values)
        if location.is_in_header:
            return values
        # JSON forms of `True`/`False`/`None` pass validation more often.
        values = jsonify_python_specific_types(values)
        return _quote_path_safe(values, quote_values) if location == ParameterLocation.PATH else values

    return write


def _serialize_for_location(
    strategy: st.SearchStrategy,
    location: ParameterLocation,
    is_negative: bool,
    serialize: Callable[[Any], Any] | None,
    schema: JsonSchemaObject,
    items: Sequence[OpenApiParameter],
) -> st.SearchStrategy:
    """Shape generated values into what the transport sends for `location`, dropping values it can't send.

    Overlays may wrap values in `GeneratedValue`; every step unwraps before acting and re-wraps after.
    """
    from schemathesis.openapi.generation.filters import is_valid_header, is_valid_path, is_valid_query
    from schemathesis.specs.openapi._hypothesis import (
        _can_skip_header_filter,
        jsonify_query_parameters,
    )
    from schemathesis.specs.openapi.negative import (
        wrap_filter_hook_for_generated_value,
        wrap_map_hook_for_generated_value,
    )

    if is_negative or location.is_in_header:
        write = _parameter_writer(location, serialize, items)

        def write_produced(produced: GeneratedValue | dict[str, Any]) -> GeneratedValue | dict[str, Any]:
            if not isinstance(produced, GeneratedValue):
                return write(produced)
            entries = [draw.value for draw in produced.dictionary_draws if isinstance(draw.value, str)]
            return produced.map_value(partial(write, entries=entries))

        strategy = strategy.map(write_produced)
    elif serialize is not None:
        strategy = strategy.map(wrap_map_hook_for_generated_value(serialize, prune_constants=False))

    # Path and query values become strings; JSON forms of `True`/`False`/`None` pass validation more often.
    match location:
        case ParameterLocation.PATH:
            if is_negative:
                # Negative data keeps strict misrouting checks; `%2F` allowances apply to positive data only
                return strategy.filter(wrap_filter_hook_for_generated_value(is_valid_path))
            quote_values = partial(quote_generated, listed=listed_path_values(items))
            strategy = strategy.map(
                wrap_map_hook_for_generated_value(
                    lambda value: _quote_path_safe(value, quote_values), prune_constants=False
                )
            ).map(wrap_map_hook_for_generated_value(jsonify_python_specific_types, prune_constants=False))
            return strategy.filter(
                wrap_filter_hook_for_generated_value(
                    partial(is_valid_path, allow_encoded_slash_for=_get_explicit_intent_path_names(parameters=items))
                )
            )
        case ParameterLocation.QUERY:
            strategy = strategy.filter(wrap_filter_hook_for_generated_value(is_valid_query))
            if is_negative:
                return strategy
            optional = frozenset(schema.get("properties") or ()) - frozenset(schema.get("required") or ())
            return strategy.map(
                wrap_map_hook_for_generated_value(
                    partial(jsonify_query_parameters, optional=optional), prune_constants=False
                )
            )
        case ParameterLocation.HEADER | ParameterLocation.COOKIE:
            # Headers with special format do not need filtration
            if location.is_in_header and _can_skip_header_filter(schema):
                return strategy
            return strategy.filter(wrap_filter_hook_for_generated_value(is_valid_header))
        case ParameterLocation.BODY | ParameterLocation.UNKNOWN:  # pragma: no cover
            # Parameter sets are only built for path, query, header and cookie.
            return strategy
        case _:  # pragma: no cover
            assert_never(location)


def _set_at_path(target: dict[str, Any], path: tuple[str, ...], value: object) -> bool:
    """Return `False` when `path` is missing from `target`."""
    if not path:
        return False
    cursor: object = target
    for segment in path[:-1]:
        if not isinstance(cursor, dict) or segment not in cursor:
            return False
        cursor = cursor[segment]
    if not isinstance(cursor, dict) or path[-1] not in cursor:
        return False
    cursor[path[-1]] = value
    return True


def _constant_values_at_draws(constants_draws: tuple[ConstantDraw, ...], value: object) -> tuple[object, ...]:
    return tuple(constant_value_at_draw(value, draw) for draw in constants_draws)


def _prune_modified_constants(
    constants_draws: tuple[ConstantDraw, ...], previous_values: tuple[object, ...], value: object
) -> tuple[ConstantDraw, ...]:
    return tuple(
        draw
        for draw, previous in zip(constants_draws, previous_values, strict=True)
        if constant_value_at_draw(value, draw) == previous
    )


def _captured_values_fill_whole_case(
    operation: APIOperation, location: ParameterLocation, captured_variants: list[CapturedVariant]
) -> bool:
    """Whether a captured variant leaves nothing in the case to generate."""
    from schemathesis.specs.openapi._auth_retry import get_security_parameters

    if operation.body:
        return False
    # Credentials are rejected before the resource is looked up, so varying them does not vary the case.
    security = {(parameter.name, parameter.location) for parameter in get_security_parameters(operation)}
    return all(
        parameter.location == location and all(parameter.name in variant.overlay for variant in captured_variants)
        for parameter in operation.iter_parameters()
        if (parameter.name, parameter.location) not in security
    )


def build_hybrid_strategy(
    original_strategy: st.SearchStrategy,
    captured_variants: list[CapturedVariant],
    usage_tracker: VariantUsageTracker,
    container_schema: JsonSchema | None = None,
    validator_cls: type[jsonschema_rs.Validator] | None = None,
    decay_reuse: bool = True,
) -> st.SearchStrategy:
    """Overlay partial captured variants on generated values, preferring variants drawn least recently.

    A chosen variant yields a `GeneratedValue` with its provenance; a merge breaking ``container_schema`` is reverted.

    ``decay_reuse`` lowers the reuse rate for recently used variants. Disable it when other inputs of
    the case are generated, so reusing a value still produces distinct cases.
    """
    from hypothesis import strategies as st

    container_validator = (
        try_make_validator(container_schema, validator_cls)
        if container_schema is not None and validator_cls is not None
        else None
    )

    variant_keys = [variant.key for variant in captured_variants]

    @st.composite
    def hybrid(draw: st.DrawFn) -> Any:
        # One seed per case, so the size of the pool never changes what Hypothesis records
        random = draw(uniform_randoms())

        idx: int | None = None
        if decay_reuse:
            idx = usage_tracker.weighted_select(variant_keys, random)
            weight = usage_tracker.get_weight(variant_keys[idx]) if idx is not None else 0.0
            # A value used recently counts less, so a small pool does not replace most generated values.
            use_captured = random.random() < CAPTURED_VALUES_PROBABILITY * weight
        else:
            # Selecting a variant weighs the whole pool, so draws that do not reuse one skip it.
            use_captured = random.random() < CAPTURED_VALUES_PROBABILITY

        drawn = draw(original_strategy)
        if not use_captured:
            return drawn

        generated = as_generated_value(drawn)
        base = generated.value

        # Captured variants are partial overrides of an object body or of top-level array items.
        if not isinstance(base, (dict, list)):
            return base

        if not decay_reuse:
            idx = usage_tracker.weighted_select(variant_keys, random)
        if idx is None:
            # No captured value is left, e.g. every one was deleted
            return drawn
        chosen = captured_variants[idx]
        overlay = chosen.overlay
        pool_draws = chosen.draws
        if isinstance(overlay, list) != isinstance(base, list) or base == []:
            return drawn
        # A dictionary binding is explicit intent, so a captured value never replaces its entry.
        bound = {draw_.parameter_name for draw_ in generated.dictionary_draws if draw_.body_path is None}
        if isinstance(overlay, dict) and bound & overlay.keys():
            overlay = {key: value for key, value in overlay.items() if key not in bound}
            pool_draws = tuple(pool_draw for pool_draw in pool_draws if pool_draw.parameter_name not in bound)
            if not overlay:
                return drawn

        # The drawn value may be a schema example shared with every later draw.
        merged = deepclone(base)
        _apply_overlay(merged, overlay)
        if container_validator is not None and not passes_validator(merged, container_validator):
            return drawn
        usage_tracker.record_draw(variant_keys[idx])
        return replace(
            generated,
            value=merged,
            pool_draws=(*generated.pool_draws, *pool_draws),
            constants_draws=prune_overwritten_constants(generated.constants_draws, merged),
        )

    return hybrid()


def _apply_overlay(target: dict[str, Any] | list[Any], overlay: dict[str, Any] | list[Any]) -> None:
    if isinstance(target, dict) and isinstance(overlay, dict):
        _deep_merge_overlay(target, overlay)
    elif isinstance(target, list) and isinstance(overlay, list) and _is_item_overlay(overlay):
        _merge_item_overlay(target, overlay[0])


def _deep_merge_overlay(target: dict[str, Any], overlay: dict[str, Any]) -> None:
    """Merge `overlay` into `target` in place; nested dicts merge so generated siblings survive."""
    for key, value in overlay.items():
        current = target.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            _deep_merge_overlay(current, value)
        elif _is_item_overlay(value) and isinstance(current, list) and current:
            _merge_item_overlay(current, value[0])
        else:
            # Later cases reuse the overlay, so it must not change with this one.
            target[key] = deepclone(value) if isinstance(value, (dict, list)) else value


def _merge_item_overlay(items: list[Any], overlay: dict[str, Any]) -> None:
    # Fields captured for an array item apply to every generated item, as bulk endpoints check each one.
    for item in items:
        if isinstance(item, dict):
            _deep_merge_overlay(item, overlay)


def _is_item_overlay(value: object) -> bool:
    """Whether `value` holds fields for array items, e.g. `[{"groupId": ...}]` from `data/0/groupId`."""
    return isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict)


def _integer_property_validators(schema: JsonSchemaObject, validator_cls: type) -> dict[str, jsonschema_rs.Validator]:
    """Per-property validators, used to keep the positive-ID bias within the declared schema."""
    validators: dict[str, jsonschema_rs.Validator] = {}
    for name, prop_schema in property_schemas(schema).items():
        if isinstance(prop_schema, dict) and prop_schema.get("type") == "integer":
            try:
                validators[name] = make_validator(prop_schema, validator_cls)
            except Exception:
                continue
    return validators


def _listed_values(parameter: OpenApiParameter) -> list[object]:
    """Values the parameter lists verbatim: its examples and every literal value keyword in its schema."""
    values = list(parameter.examples)
    # Walk the whole schema: listed values also sit under `anyOf`, `allOf` and bundled references
    for node in iter_objects(parameter.optimized_schema):
        for keyword in ("enum", "examples"):
            if isinstance(node.get(keyword), list):
                values.extend(node[keyword])
        values.extend(node[keyword] for keyword in ("const", "default", "example") if keyword in node)
    return values


def _listed_strings(parameter: OpenApiParameter) -> frozenset[str]:
    return frozenset(value for value in _listed_values(parameter) if isinstance(value, str))


def _listed_texts(parameter: OpenApiParameter) -> frozenset[str]:
    """Strings among the listed values, their array items and property values."""
    texts: list[object] = []
    for value in _listed_values(parameter):
        if isinstance(value, list):
            texts.extend(value)
        elif isinstance(value, dict):
            texts.extend(value.values())
        else:
            texts.append(value)
    return frozenset(text for text in texts if isinstance(text, str))


def listed_path_values(parameters: Iterable[OpenApiParameter]) -> dict[str, frozenset[str]]:
    """Strings each path parameter lists verbatim, which may be written percent-encoded."""
    return {parameter.name: _listed_strings(parameter) for parameter in parameters}


def cookie_encoder(parameters: Iterable[OpenApiParameter]) -> Callable[..., dict[str, Any]]:
    """Encoder of generated values for the given cookie parameters."""
    parameters = list(parameters)
    return partial(
        encode_generated_cookies,
        listed={parameter.name: _listed_texts(parameter) for parameter in parameters},
        unescaped=[parameter.name for parameter in parameters if parameter.definition.get("style") == "cookie"],
    )


def _get_explicit_intent_path_names(*, parameters: Sequence[OpenApiParameter]) -> frozenset[str]:
    """Path parameter names whose examples, listed values or `format` allow an encoded slash."""
    explicit: set[str] = set()
    for parameter in parameters:
        if any("/" in unquote(value) for value in _listed_strings(parameter)):
            explicit.add(parameter.name)
        schema = parameter.optimized_schema
        if isinstance(schema, dict) and schema.get("format") in STRING_FORMATS:
            explicit.add(parameter.name)
    return frozenset(explicit)


def _bias_path_integers_to_positive(
    params: dict[str, Any], random: Random, validators: dict[str, jsonschema_rs.Validator]
) -> dict[str, Any]:
    result = {}
    for key, value in params.items():
        # `bool` is a subclass of `int`; without excluding it `False` would be rewritten to `1`.
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and value <= 0
            and key in validators
            and random.random() < PATH_INTEGER_POSITIVE_BIAS
        ):
            candidate = max(1, abs(value))
            # Keep the valid original when the candidate breaks the schema (range, `enum`, `multipleOf`)
            if validators[key].is_valid(candidate):
                result[key] = candidate
            else:
                result[key] = value
        else:
            result[key] = value
    return result


def build_positive_biased_path_strategy(
    strategy: st.SearchStrategy, validators: dict[str, jsonschema_rs.Validator]
) -> st.SearchStrategy:
    from hypothesis import strategies as st

    @st.composite
    def biased(draw: st.DrawFn) -> dict[str, Any]:
        return _bias_path_integers_to_positive(draw(strategy), draw(st.randoms()), validators)

    return biased()


def filter_schema_valid_examples(examples: list[JsonValue], schema: JsonSchema, validator_cls: type) -> list[JsonValue]:
    """Drop examples that don't conform to the given schema; real-world specs often disagree."""
    if not examples:
        return examples
    from schemathesis.specs.openapi._hypothesis import snapped_float32_clone

    # Snap `format: float` bounds so examples that collapse to an out-of-range value once narrowed are evicted.
    schema = snapped_float32_clone(schema)
    try:
        validator = make_validator(schema, validator_cls)
    except Exception:
        return examples
    return [ex for ex in examples if passes_validator(ex, validator)]


def build_example_aware_strategy(
    original_strategy: st.SearchStrategy,
    examples: list[JsonValue],
) -> st.SearchStrategy:
    """Mix schema examples into `original_strategy` at about 20% of draws."""
    from hypothesis import strategies as st

    @st.composite
    def with_examples(draw: st.DrawFn) -> Any:
        # True randomness keeps the example rate uniform under shrinking
        random = draw(uniform_randoms())

        if random.random() >= EXAMPLE_USAGE_PROBABILITY:
            return draw(original_strategy)

        return random.choice(examples)

    return with_examples()


def split_correlated_examples(
    parameter_examples: dict[str, list[JsonValue]],
    named_examples: dict[str, dict[str, JsonValue]],
) -> tuple[dict[str, list[JsonValue]], list[dict[str, JsonValue]]]:
    """Split out examples that several parameters declare under the same name."""
    by_example_name: dict[str, dict[str, JsonValue]] = {}
    for parameter_name, named in named_examples.items():
        for example_name, value in named.items():
            by_example_name.setdefault(example_name, {})[parameter_name] = value
    correlated = [group for group in by_example_name.values() if len(group) > 1]
    if not correlated:
        return parameter_examples, []
    grouped_values: dict[str, list[JsonValue]] = {}
    for group in correlated:
        for parameter_name, value in group.items():
            grouped_values.setdefault(parameter_name, []).append(value)
    independent = {
        parameter_name: [
            value for value in values if not any(value is grouped for grouped in grouped_values.get(parameter_name, ()))
        ]
        for parameter_name, values in parameter_examples.items()
    }
    return independent, correlated


def build_parameter_example_aware_strategy(
    original_strategy: st.SearchStrategy,
    parameter_examples: dict[str, list[JsonValue]],
    correlated_examples: list[dict[str, JsonValue]] | None = None,
) -> st.SearchStrategy:
    """Replace each parameter's generated value with one of its examples about 20% of the time.

    Examples sharing a name across parameters apply together.
    """
    from hypothesis import strategies as st

    correlated = correlated_examples or []

    @st.composite
    def with_parameter_examples(draw: st.DrawFn) -> dict[str, Any]:
        result = draw(original_strategy)

        # True randomness keeps the example rate uniform under shrinking
        random = draw(uniform_randoms())

        chosen: dict[str, JsonValue] = {}
        if correlated and random.random() < EXAMPLE_USAGE_PROBABILITY:
            chosen = random.choice(correlated)
            result.update(chosen)

        for param_name, examples in parameter_examples.items():
            if not examples or param_name in chosen:
                continue
            if random.random() < EXAMPLE_USAGE_PROBABILITY:
                result[param_name] = random.choice(examples)

        return result

    return with_parameter_examples()


@dataclass
class OpenApiComponent(ABC):
    definition: JsonSchemaObject
    is_required: bool
    name_to_uri: dict[str, str]
    adapter: ParameterAdapter

    @property
    @abstractmethod
    def media_type(self) -> str | None:
        """Media type this component has, if any."""

    __slots__ = (
        "definition",
        "is_required",
        "name_to_uri",
        "adapter",
        "_optimized_schema",
        "_unoptimized_schema",
        "_raw_schema",
        "_permissive_schema",
        "_validation_schema",
        "_validator",
        "_examples",
        "_mutation_targets",
        "resolver",
    )

    def __post_init__(self) -> None:
        self._optimized_schema: JsonSchema | NotSet = NOT_SET
        self._unoptimized_schema: JsonSchema | NotSet = NOT_SET
        self._raw_schema: JsonSchema | NotSet = NOT_SET
        self._permissive_schema: JsonSchema | NotSet = NOT_SET
        self._validation_schema: JsonSchema | NotSet = NOT_SET
        self._validator: jsonschema_rs.Validator | NotSet = NOT_SET
        self._examples: list | NotSet = NOT_SET
        self._mutation_targets: tuple | NotSet = NOT_SET
        # Resolves references left in the definition against the document holding it; the schema's root if not set.
        self.resolver: Resolver | None = None

    @property
    def optimized_schema(self) -> JsonSchema:
        """JSON schema optimized for data generation."""
        if self._optimized_schema is NOT_SET:
            self._optimized_schema = self._build_schema(optimize=True)
        assert not isinstance(self._optimized_schema, NotSet)
        return self._optimized_schema

    @property
    def unoptimized_schema(self) -> JsonSchema:
        """JSON schema preserving original constraint structure."""
        if self._unoptimized_schema is NOT_SET:
            self._unoptimized_schema = self._build_schema(optimize=False)
        assert not isinstance(self._unoptimized_schema, NotSet)
        return self._unoptimized_schema

    @property
    def permissive_schema(self) -> JsonSchema:
        """`optimized_schema` with unsatisfiable properties accepting any value; `optimized_schema` itself if none."""
        if self._permissive_schema is NOT_SET:
            schema = self.optimized_schema
            permissive = deepclone(schema) if isinstance(schema, dict) else schema
            self._permissive_schema = permissive if permit_forbidden_properties(permissive) else schema
        assert not isinstance(self._permissive_schema, NotSet)
        return self._permissive_schema

    @property
    def raw_schema(self) -> JsonSchema:
        """Raw schema extracted from definition before JSON Schema conversion."""
        if self._raw_schema is NOT_SET:
            self._raw_schema = self._get_raw_schema()
        assert not isinstance(self._raw_schema, NotSet)
        return self._raw_schema

    @property
    def validation_schema(self) -> JsonSchema:
        """Schema for conformance validation, without generation-specific type injection."""
        if self._validation_schema is NOT_SET:
            self._validation_schema = self._build_validation_schema()
        assert not isinstance(self._validation_schema, NotSet)
        return self._validation_schema

    def _build_validation_schema(self) -> JsonSchema:
        return to_json_schema(
            self.raw_schema,
            nullable_keyword=self.adapter.nullable_keyword,
            update_quantifiers=False,
            is_2020_12=is_draft_2020_12(self.adapter),
            for_validation=True,
            name_to_uri=self.name_to_uri,
            merge_ref_siblings=self.adapter.ref_siblings_apply,
        )

    def get_validator(self) -> jsonschema_rs.Validator:
        if self._validator is NOT_SET:
            self._validator = make_validator(self.validation_schema, self.adapter.jsonschema_validator_cls)
        assert not isinstance(self._validator, NotSet)
        return self._validator

    def validate(self, value: Any) -> None:
        """Raise `jsonschema_rs.ValidationError` if `value`, in its parsed form, breaks the schema."""
        self.get_validator().validate(value)

    def is_valid(self, value: Any) -> bool:
        """Whether `value`, in its parsed form, conforms to the schema."""
        return self.get_validator().is_valid(value)

    def _accepts_every_value(self, schema: JsonSchema, readings: list[JsonSchemaObject]) -> bool:
        from schemathesis.specs.openapi._hypothesis import _build_custom_formats
        from schemathesis.specs.openapi.negative import accepts_every_value

        custom_formats = _build_custom_formats(GenerationConfig(), GenerationMode.NEGATIVE)
        return accepts_every_value(
            as_object_schema(schema), readings, self.adapter.jsonschema_validator_cls, frozenset(custom_formats)
        )

    @abstractmethod
    def _get_raw_schema(self) -> JsonSchema:
        raise NotImplementedError

    @abstractmethod
    def _get_default_type(self) -> str | None:
        raise NotImplementedError

    def _build_schema(self, *, optimize: bool) -> JsonSchema:
        schema = to_json_schema(
            self.raw_schema,
            nullable_keyword=self.adapter.nullable_keyword,
            update_quantifiers=optimize,
            is_2020_12=is_draft_2020_12(self.adapter),
            name_to_uri=self.name_to_uri,
            merge_ref_siblings=self.adapter.ref_siblings_apply,
        )

        # A missing `type` slows down data generation
        default_type = self._get_default_type()
        if isinstance(schema, dict):
            # Next to these keywords, a default `type` would narrow what they allow (a number in `enum`)
            if default_type is not None and not any(key in schema for key in _TYPE_DECIDING_KEYWORDS):
                schema.setdefault("type", default_type)
        elif schema is True and default_type is not None:
            schema = {"type": default_type}

        return schema

    @property
    def examples(self) -> list:
        """Examples from the definition's `examples` and `example`, then from its schema."""
        if self._examples is NOT_SET:
            self._examples = self._extract_examples()
        assert not isinstance(self._examples, NotSet)
        return self._examples

    @property
    def named_examples(self) -> dict[str, JsonValue]:
        """Examples from the `examples` container, keyed by their names."""
        container = self.definition.get(self.adapter.examples_container_keyword)
        if not isinstance(container, dict):
            return {}
        return {
            name: value
            for name, example in container.items()
            if isinstance(example, dict) and not isinstance(value := example_object_value(example), NotSet)
        }

    @property
    def mutation_targets(self) -> tuple[MutationTargetDescriptor, ...]:
        """Walk recipes for every mutation target in `optimized_schema`, cached for the component's lifetime.

        Valid only for the unmodified `optimized_schema`; a transformed schema needs its own walk.
        """
        from schemathesis.specs.openapi.negative.mutations import compute_mutation_targets

        if self._mutation_targets is NOT_SET:
            self._mutation_targets = compute_mutation_targets(self.optimized_schema)
        assert not isinstance(self._mutation_targets, NotSet)
        return self._mutation_targets

    def _extract_examples(self) -> list[object]:
        examples: list[object] = []

        examples.extend(iter_example_values(self.definition.get(self.adapter.examples_container_keyword)))
        examples.extend(self._iter_single_and_schema_examples())
        return examples

    def _get_strategy_examples(self, operation: OpenApiOperation) -> list[JsonValue]:
        """Like `examples`, with Example Objects in the container unpacked and their `$ref`s resolved."""
        from schemathesis.specs.openapi.examples import extract_inner_examples

        examples: list[JsonValue] = []

        container = self.definition.get(self.adapter.examples_container_keyword)
        if container is not None:
            resolver = self.resolver or operation.schema.root_resolver
            examples.extend(extract_inner_examples(container, resolver, operation.schema.time_budget))
        examples.extend(self._iter_single_and_schema_examples())
        return examples

    def _iter_single_and_schema_examples(self) -> Iterator[JsonValue]:
        """The definition's single `example`, then the nested schema's `example` and `examples` array."""
        example = self.definition.get(self.adapter.example_keyword, NOT_SET)
        if example is not NOT_SET:
            yield example
        raw_schema = self.raw_schema
        if not isinstance(raw_schema, dict):
            return
        target = resolve_ref_in_own_bundle(raw_schema, ref_siblings_apply=False)
        # Examples may sit beside a root `$ref` as well as on its target.
        for node in (raw_schema,) if target is raw_schema else (raw_schema, target):
            schema_example = node.get(self.adapter.example_keyword, NOT_SET)
            if schema_example is not NOT_SET:
                yield schema_example
            schema_examples = node.get("examples")
            if isinstance(schema_examples, list):
                yield from schema_examples


def _allows_raising_minimum(schema: JsonSchemaObject, minimum_keyword: str, maximum_keyword: str) -> bool:
    """Whether the declared bounds allow an empty value and one element; malformed bounds stay for validation."""
    minimum = schema.get(minimum_keyword, 0)
    maximum = schema.get(maximum_keyword, 1)
    if not isinstance(minimum, (int, float)) or not isinstance(maximum, (int, float)):
        return False
    return minimum < 1 and maximum >= 1


@dataclass
class OpenApiParameter(OpenApiComponent):
    def __post_init__(self) -> None:
        super().__post_init__()
        self._is_negatable: bool | NotSet = NOT_SET

    @property
    def is_negatable(self) -> bool:
        """Whether text sent for the parameter can be invalid; `True` if that is unknown."""
        if self._is_negatable is NOT_SET:
            self._is_negatable = not self._accepts_every_value(self.validation_schema, readings_of_any_text(self))
        assert not isinstance(self._is_negatable, NotSet)
        return self._is_negatable

    @classmethod
    def from_definition(
        cls,
        *,
        definition: JsonSchemaObject,
        name_to_uri: dict[str, str],
        adapter: ParameterAdapter,
        resolver: Resolver | None = None,
    ) -> OpenApiParameter:
        is_required = definition.get("required", False)
        parameter = cls(definition=definition, is_required=is_required, name_to_uri=name_to_uri, adapter=adapter)
        parameter.resolver = resolver
        return parameter

    @property
    def media_type(self) -> None:
        return None

    @property
    def content_media_type(self) -> str | None:
        """The media type a `content` parameter is serialized in; `None` for one described by `schema`."""
        return next(iter(self.definition.get("content", {})), None)

    @property
    def name(self) -> str:
        return name_as_written(self.definition["name"])

    @property
    def location(self) -> ParameterLocation:
        location = self.definition.get("in")
        if not isinstance(location, str):
            return ParameterLocation.UNKNOWN
        # A dict lookup is faster than `ParameterLocation(value)`
        return _IN_TO_LOCATION.get(location, ParameterLocation.UNKNOWN)

    @property
    def wire_bounds(self) -> dict[str, int]:
        """Lower bounds serialization implies but the document does not declare.

        Generation follows them so empty values still reach the wire; contract checks must ignore them.
        """
        allow_empty_value = self.definition.get("allowEmptyValue")
        if not self.is_required and allow_empty_value is not False:
            return {}
        # Derived from the contract, so every schema built off this parameter reads the same bounds.
        schema = self.validation_schema
        if not isinstance(schema, dict):
            return {}
        bounds: dict[str, int] = {}
        # Form and simple styles drop empty arrays, so a required array parameter would vanish from the request
        if (
            self.is_required
            and schema.get("type") == "array"
            and _allows_raising_minimum(schema, "minItems", "maxItems")
        ):
            bounds["minItems"] = 1
        # Only an explicit `allowEmptyValue: false` counts: most schemas that omit it accept empty strings
        if (
            allow_empty_value is False
            and self.location is ParameterLocation.QUERY
            and schema.get("type") == "string"
            and _allows_raising_minimum(schema, "minLength", "maxLength")
        ):
            bounds["minLength"] = 1
        return bounds

    def without_wire_bounds(self, schema: JsonSchemaObject) -> JsonSchemaObject:
        """Put back what the document declares wherever a serialization-implied bound replaced it."""
        declared = self.validation_schema
        result = dict(schema)
        for keyword, bound in self.wire_bounds.items():
            if result.get(keyword) != bound:
                continue
            value = declared.get(keyword) if isinstance(declared, dict) else None
            if value is None:
                result.pop(keyword, None)
            else:
                result[keyword] = value
        return result

    def without_default_type(self, schema: JsonSchemaObject) -> JsonSchemaObject:
        """`schema` without the `type` that generation adds to headers and cookies declared without one."""
        default_type = self._get_default_type()
        declared = self.validation_schema
        if (
            default_type is None
            or schema.get("type") != default_type
            or not isinstance(declared, dict)
            or any(keyword in declared for keyword in ("type", *_TYPE_DECIDING_KEYWORDS))
        ):
            return schema
        return {keyword: value for keyword, value in schema.items() if keyword != "type"}

    def accepts(self, value: str, validator_cls: type[jsonschema_rs.Validator]) -> bool:
        """Whether the parameter's own contract accepts `value`; unknown validity counts as accepted."""
        declared = self.validation_schema
        if not isinstance(declared, dict):
            return True
        try:
            validator = make_validator(declared, validator_cls)
        except Exception:
            # `jsonschema_rs` rejected the schema, so validity is unknown.
            return True
        return validator.is_valid(value)

    def _build_schema(self, *, optimize: bool) -> JsonSchema:
        schema = super()._build_schema(optimize=optimize)
        # A path segment has no text form for null: the text "null" is a string. A `content` parameter sends JSON.
        if "schema" in self.definition and self.location is ParameterLocation.PATH:
            schema = _without_null(schema)
        bounds = self.wire_bounds
        if bounds and isinstance(schema, dict):
            schema = {**schema, **bounds}
        return schema

    def _get_raw_schema(self) -> JsonSchema:
        return self.adapter.extract_parameter_schema(self.definition)

    def _get_default_type(self) -> str | None:
        # A `content` parameter's schema describes the value before serialization, not the wire string
        if "schema" not in self.definition:
            return None
        return "string" if self.location.is_in_header else None


class RequestBodySchemaCache:
    """Converted request body schemas, shared by every body of a loaded API that declares the same schema."""

    __slots__ = ("_schemas",)

    def __init__(self) -> None:
        self._schemas: dict[tuple[object, ...], JsonSchema] = {}

    def get_or_build(self, key: tuple[object, ...], build: Callable[[], JsonSchema]) -> JsonSchema:
        schema = self._schemas.get(key)
        if schema is None:
            schema = self._schemas.setdefault(key, build())
        return schema


def _resolve_form_part(
    schema: dict[str, Any], root_schema: dict[str, Any], *, ref_siblings_apply: bool
) -> dict[str, Any]:
    """A form property schema and its `items` with `$ref` resolved, keeping the bundle for `$ref`s inside them."""
    schema = resolve_ref_keeping_bundle(
        as_object_schema(schema_with_bundle(schema, root_schema)), ref_siblings_apply=ref_siblings_apply
    )
    items = schema.get("items")
    # Empty `items` stay empty, so an unconstrained array does not look like one with an item schema.
    if isinstance(items, dict) and items:
        items = resolve_ref_keeping_bundle(
            as_object_schema(schema_with_bundle(items, root_schema)), ref_siblings_apply=ref_siblings_apply
        )
        schema = {**schema, "items": items}
    return schema


def _without_null_fields(schema: JsonSchema) -> JsonSchema:
    """Form body schema whose fields allow no `null`: a form field sends text, and the text "null" is a string."""
    if not isinstance(schema, dict):
        return schema
    bundled = schema.get(BUNDLE_STORAGE_KEY)
    if not isinstance(bundled, dict):
        return _without_null_properties(schema, None, set())
    bundled = dict(bundled)
    return {**_without_null_properties(schema, bundled, set()), BUNDLE_STORAGE_KEY: bundled}


def _without_null_properties(
    schema: JsonSchemaObject, bundled: dict[str, JsonSchema] | None, visited: set[str]
) -> JsonSchemaObject:
    """`schema` and its `allOf` branches without `null` in their properties; referenced branches change in `bundled`."""
    name = bundled_name(schema.get("$ref"))
    if name is not None and bundled is not None:
        target = bundled.get(name)
        if isinstance(target, dict) and name not in visited:
            visited.add(name)
            bundled[name] = _without_null_properties(target, bundled, visited)
        return schema
    properties = schema.get("properties")
    if isinstance(properties, dict):
        schema = {**schema, "properties": {field: _without_null(subschema) for field, subschema in properties.items()}}
    branches = schema.get("allOf")
    if isinstance(branches, list):
        schema = {
            **schema,
            "allOf": [
                _without_null_properties(branch, bundled, visited) if isinstance(branch, dict) else branch
                for branch in branches
            ],
        }
    return schema


def _without_null(schema: JsonSchema) -> JsonSchema:
    """`schema` without its `null` alternative; as is when `null` is all it allows."""
    if not isinstance(schema, dict):
        return schema
    types = schema.get("type")
    if isinstance(types, list) and "null" in types and len(types) > 1:
        schema = {**schema, "type": [ty for ty in types if ty != "null"]}
    enum = schema.get("enum")
    if isinstance(enum, list) and None in enum and len(enum) > 1:
        schema = {**schema, "enum": [value for value in enum if value is not None]}
    for keyword in ("anyOf", "oneOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list) and {"type": "null"} in branches:
            remaining = [branch for branch in branches if branch != {"type": "null"}]
            if remaining:
                schema = {**schema, keyword: remaining}
    return schema


@dataclass
class OpenApiBody(OpenApiComponent):
    media_type: str
    resource_name: str | None

    __slots__ = (
        "media_type",
        "resource_name",
        "schema_cache",
        "_strategy_cache",
        "_base_strategy_cache",
        "_captured_strategy_cache",
        "_is_negatable",
        "_form_fields",
        "_urlencoded_fields",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        self._urlencoded_fields: dict[str, OpenApiParameter] | NotSet = NOT_SET
        # Not part of the body's value: bodies that declare the same schema share converted copies through it.
        self.schema_cache: RequestBodySchemaCache | None = None
        self._strategy_cache: dict[GenerationMode, tuple[StrategyCacheKey, st.SearchStrategy]] = {}
        # Strategies beneath the captured-variant overlay, for operations that consume captured values.
        self._base_strategy_cache: dict[GenerationMode, tuple[StrategyCacheKey, st.SearchStrategy]] = {}
        # The latest strategy with captured variants on top, reused until the variants change.
        self._captured_strategy_cache: dict[GenerationMode, _CapturedStrategy] = {}
        self._is_negatable: bool | NotSet = NOT_SET
        self._form_fields: dict[str, FormField] | NotSet = NOT_SET

    @property
    def is_negatable(self) -> bool:
        if self._is_negatable is NOT_SET:
            from schemathesis.specs.openapi.negative.utils import can_negate

            schema = self.optimized_schema
            if isinstance(schema, dict):
                readings = readings_of_any_body(schema, self.media_type)
                self._is_negatable = not self._accepts_every_value(schema, readings) if readings else can_negate(schema)
            else:
                self._is_negatable = False
        assert not isinstance(self._is_negatable, NotSet)
        return self._is_negatable

    @property
    def location(self) -> ParameterLocation:
        return ParameterLocation.BODY

    @property
    def name(self) -> str:
        # Only here to satisfy the interface
        return "body"

    def _get_raw_schema(self) -> JsonSchema:
        return self.definition.get("schema", {})

    def _build_schema(self, *, optimize: bool) -> JsonSchema:
        def build() -> JsonSchema:
            schema = super(OpenApiBody, self)._build_schema(optimize=optimize)
            return _without_null_fields(schema) if media_types.is_form(self.media_type) else schema

        return self._shared(("generation", optimize), build)

    def _build_validation_schema(self) -> JsonSchema:
        return self._shared(("validation",), super()._build_validation_schema)

    def share_converted_schemas(self, cache: RequestBodySchemaCache) -> None:
        """Share converted schemas with identical bodies, unless they already exist and may have been changed."""
        if all(
            value is NOT_SET
            for value in (
                self._raw_schema,
                self._optimized_schema,
                self._unoptimized_schema,
                self._validation_schema,
                self._permissive_schema,
            )
        ):
            self.schema_cache = cache

    def _shared(self, kind: tuple[object, ...], build: Callable[[], JsonSchema]) -> JsonSchema:
        # Keyed by content when first converted, so a body a hook changed gets its own schema.
        if self.schema_cache is None:
            return build()
        try:
            text = jsonschema_rs.canonical.json.to_string(self.raw_schema)
        except ValueError:
            return build()
        # Bundled bodies embed every component they reach; a digest keeps the key small.
        digest = hashlib.sha256(text.encode()).digest()
        key = (*kind, digest, tuple(sorted(self.name_to_uri.items())), self._get_default_type())
        return self.schema_cache.get_or_build(key, build)

    def _get_default_type(self) -> str | None:
        return "object" if media_types.is_form(self.media_type) else None

    @property
    def resolved_schema(self) -> dict[str, Any] | None:
        """The declared schema with a root `$ref` into the bundle followed, or `None` for a boolean or missing one."""
        schema = self.definition.get("schema")
        if not isinstance(schema, dict):
            return None
        return resolve_ref_keeping_bundle(schema, ref_siblings_apply=self.adapter.ref_siblings_apply)

    @property
    def form_properties(self) -> dict[str, Any]:
        """Body properties and their `items` with `$ref` resolved, so file parts behind a reference keep a filename."""
        schema = self.resolved_schema
        if schema is None:
            return {}
        resolved = {}
        ref_siblings_apply = self.adapter.ref_siblings_apply
        properties, _ = collect_object_properties(schema, ref_siblings_apply=ref_siblings_apply)
        for name, property_schema in properties.items():
            if isinstance(property_schema, dict):
                property_schema = _resolve_form_part(property_schema, schema, ref_siblings_apply=ref_siblings_apply)
                # Optional uploads declare the file inside `anyOf` with `null`, so their branches are resolved too.
                for keyword in ("anyOf", "oneOf", "allOf"):
                    branches = property_schema.get(keyword)
                    if isinstance(branches, list):
                        property_schema = {
                            **property_schema,
                            keyword: [
                                _resolve_form_part(branch, schema, ref_siblings_apply=ref_siblings_apply)
                                if isinstance(branch, dict)
                                else branch
                                for branch in branches
                            ],
                        }
            resolved[name] = property_schema
        return resolved

    @property
    def form_fields(self) -> dict[str, FormField]:
        """Fields of a multipart form that the schema or `encoding` declares, as they are written."""
        if self._form_fields is NOT_SET:
            schemas = self.form_properties
            fields = {}
            for name in {**self.definition.get("encoding", {}), **schemas}:
                schema = schemas.get(name)
                content_type = next(iter(self.get_property_content_types(name)), None)
                # Swagger 2.0 arrays are joined into plain text.
                if content_type is None and isinstance(schema, dict) and name not in self.form_arrays:
                    content_type = default_field_content_type(schema)
                fields[name] = FormField(schema if isinstance(schema, dict) else {}, content_type)
            self._form_fields = fields
        assert not isinstance(self._form_fields, NotSet)
        return self._form_fields

    @property
    def form_array_item_counts(self) -> dict[str, int]:
        """Array form properties mapped to the fewest items sent for them: `minItems`, but at least one."""
        counts: dict[str, int] = {}
        for name, property_schema in self.form_properties.items():
            if not isinstance(property_schema, dict):
                continue
            candidates = [property_schema]
            # Optional arrays declare the array alone in an `anyOf` or `oneOf` branch next to `null`.
            for keyword in ("anyOf", "oneOf"):
                branches = property_schema.get(keyword)
                if isinstance(branches, list):
                    alternatives = [
                        branch for branch in branches if isinstance(branch, dict) and branch.get("type") != "null"
                    ]
                    if len(alternatives) == 1:
                        candidates.append(alternatives[0])
            for candidate in candidates:
                # An untyped property allows arrays too, but nothing marks its values as items.
                if "type" in candidate and "array" in get_types(candidate):
                    min_items = candidate.get("minItems")
                    counts[name] = min_items if isinstance(min_items, int) and min_items > 1 else 1
                    break
        return counts

    @property
    def form_arrays(self) -> dict[str, JsonSchemaObject]:
        """Swagger 2.0 `formData` arrays that follow `collectionFormat`: all but arrays of files, sent one per file."""
        arrays = {}
        for parameter in self.definition.get(COMBINED_FORM_DATA_MARKER, ()):
            items = parameter.get("items")
            holds_files = isinstance(items, dict) and (items.get("type") == "file" or items.get("format") == "binary")
            if parameter.get("type") == "array" and not holds_files:
                arrays[name_as_written(parameter["name"])] = parameter
        return arrays

    @property
    def urlencoded_fields(self) -> dict[str, OpenApiParameter]:
        """Declared fields of an urlencoded form as optional query parameters."""
        if self._urlencoded_fields is NOT_SET:
            schema = resolve_ref_keeping_bundle(as_object_schema(self.optimized_schema))
            properties = collect_object_properties(schema)[0]
            fields = {}
            definitions = urlencoded_field_definitions(
                self.definition, ref_siblings_apply=self.adapter.ref_siblings_apply
            )
            for definition in definitions:
                name = definition["name"]
                if name in properties:
                    field = OpenApiParameter.from_definition(
                        definition=definition, name_to_uri=self.name_to_uri, adapter=self.adapter
                    )
                    # The form's own schema forbids read-only fields and `null`, unlike the declaration.
                    field._validation_schema = schema_with_bundle(properties[name], schema)
                    fields[name] = field
            self._urlencoded_fields = fields
        assert not isinstance(self._urlencoded_fields, NotSet)
        return self._urlencoded_fields

    def serialize_form(self, body: dict[str, Any], media_type: str) -> dict[str, Any]:
        """Form fields as they are written to a request."""
        serialize = self.adapter.get_parameter_serializer(list(self.form_arrays.values()))
        if serialize is not None:
            body = serialize(dict(body))
        if not media_types.is_form_urlencoded(media_type):
            return body
        # Each property is serialized like a query parameter, following the media type's `encoding`
        serialize = build_urlencoded_serializer(self.definition, ref_siblings_apply=self.adapter.ref_siblings_apply)
        return jsonify_python_specific_types(serialize(dict(body)))

    @property
    def required_form_properties(self) -> list[str]:
        """Names of the body properties the schema or its `allOf` branches require."""
        schema = self.resolved_schema
        if schema is None:
            return []
        return collect_object_properties(schema, ref_siblings_apply=self.adapter.ref_siblings_apply)[1]

    def get_property_content_types(self, property_name: str) -> list[str]:
        """Media types a form property declares via `encoding.contentType`."""
        encoding = self.definition.get("encoding", {})
        return media_types.parse_list(encoding.get(property_name, {}).get("contentType"))

    def iter_file_samples(self, media_type: str) -> Iterator[tuple[str, bytes]]:
        """Concrete media types for a raw-file body sent as `media_type`, with a file of each format."""
        schema = self.optimized_schema
        if isinstance(schema, dict) and schema.get("format") == "binary":
            yield from iter_media_type_file_samples(media_type)

    def get_property_filename(self, property_name: str) -> str | None:
        """Filename from the form property's `encoding.headers.Content-Disposition`."""
        encoding = self.definition.get("encoding", {})
        headers = encoding.get(property_name, {}).get("headers", {})
        cd = headers.get("Content-Disposition", {})
        value = cd.get("example") or (cd.get("schema") or {}).get("example")
        if not value:
            return None
        match = re.search(r'filename="([^"]*)"', value) or re.search(r"filename=(\S+)", value)
        return match.group(1) if match else None

    def get_strategy(
        self,
        operation: OpenApiOperation,
        generation_config: GenerationConfig,
        generation_mode: GenerationMode,
        feedback: FeedbackSources = NO_FEEDBACK,
        mix_examples: bool = True,
        paired: PairedEntries | None = None,
    ) -> st.SearchStrategy:
        strategy_key = _strategy_cache_key(operation, generation_config, feedback, mix_examples)
        # Paired entries change from case to case, and captured variants with new responses, so the strategy beneath
        # them is cached on its own.
        builds_per_case = paired is not None or _captured_variants_active(feedback.extra_data_source, operation)
        overlay_key = None if builds_per_case else strategy_key
        # Only the latest strategy per mode is kept; a new feedback generation replaces it.
        cached = self._strategy_cache.get(generation_mode) if overlay_key is not None else None
        if cached is not None and cached[0] == overlay_key:
            return cached[1]

        captured = _captured_variants(
            feedback.extra_data_source, operation, ParameterLocation.BODY, self.optimized_schema
        )
        reuse_key = strategy_key if builds_per_case and paired is None else None
        if reuse_key is not None:
            reused = self._captured_strategy_cache.get(generation_mode)
            if reused is not None and reused.matches(reuse_key, captured):
                return reused.strategy
        schema = _adjusted_schema(self.optimized_schema, operation, ParameterLocation.BODY, feedback.error_feedback)
        request = StrategyRequest(operation, generation_config, generation_mode, feedback, mix_examples, paired)
        if captured is not None and generation_mode.is_negative:
            strategy = self._build_negative_aware_strategy(request, *captured)
        else:
            base_key = strategy_key if builds_per_case else None
            strategy = self._build_strategy(request, schema, captured, base_key)
        if strategy is EMPTY_STRATEGY:
            # Returned as is, so callers still recognize the schema as unsatisfiable
            return strategy
        strategy = self._with_configured_values(strategy, request, schema)

        if overlay_key is not None:
            self._strategy_cache[generation_mode] = (overlay_key, strategy)
        elif reuse_key is not None:
            self._captured_strategy_cache[generation_mode] = _CapturedStrategy(
                reuse_key, captured[0] if captured is not None else None, strategy
            )
        return strategy

    def _build_strategy(
        self,
        request: StrategyRequest,
        schema: JsonSchema,
        captured: tuple[list[CapturedVariant], VariantUsageTracker] | None,
        base_key: StrategyCacheKey | None,
    ) -> st.SearchStrategy:
        """Apply captured values on top of the strategy for every other source, reusing it when `base_key` matches."""
        generation_mode = request.generation_mode
        cached = self._base_strategy_cache.get(generation_mode) if base_key is not None else None
        if cached is not None and cached[0] == base_key:
            strategy = cached[1]
        else:
            strategy = self._build_base_strategy(request, schema)
            if base_key is not None:
                self._base_strategy_cache[generation_mode] = (base_key, strategy)
        if captured is None or strategy is EMPTY_STRATEGY or generation_mode.is_negative:
            return strategy
        return build_hybrid_strategy(
            strategy,
            *captured,
            container_schema=schema if isinstance(schema, dict) else None,
            validator_cls=request.operation.schema.adapter.jsonschema_validator_cls,
            # Captured values fill only some body fields; the rest is generated.
            decay_reuse=False,
        )

    def _build_base_strategy(self, request: StrategyRequest, schema: JsonSchema) -> st.SearchStrategy:
        """Generate body values, then substitute values from every non-captured source into positive ones.

        Examples mix in first; constants run before semantic and captured values, so response-derived values win.
        """
        from schemathesis.specs.openapi._hypothesis import GENERATION_MODE_TO_STRATEGY_FACTORY

        operation = request.operation
        is_negative = request.generation_mode.is_negative
        validator_cls = operation.schema.adapter.jsonschema_validator_cls
        strategy = GENERATION_MODE_TO_STRATEGY_FACTORY[request.generation_mode](
            schema,
            operation.label,
            ParameterLocation.BODY,
            self.media_type,
            request.generation_config,
            validator_cls,
            self.name_to_uri,
            # Negative filter needs `prefixItems` intact so `Draft202012Validator` can be constructed.
            validation_schema=self.validation_schema if is_negative else None,
            target_descriptors=self._negatable_targets(schema) if is_negative else None,
            reads_as_valid=self._form_reads_as_valid
            if is_negative and media_types.is_form_urlencoded(self.media_type)
            else None,
        )
        if strategy is EMPTY_STRATEGY or is_negative:
            return strategy

        container_schema = schema if isinstance(schema, dict) else None
        if request.mix_examples:
            strategy = self._with_examples(strategy, operation, request.feedback.error_feedback)
        constants_value_source = request.feedback.constants_value_source
        if constants_value_source is not None:
            strategy = build_constants_overlay_strategy(
                strategy,
                source=constants_value_source,
                schema_properties=collect_object_properties(container_schema)[0]
                if container_schema is not None
                else {},
                validator_cls=validator_cls,
                location="body",
                generation_config=request.generation_config,
                container_schema=container_schema,
            )
        if container_schema is not None:
            strategy = _with_semantic_values(
                strategy, container_schema, _semantic_index(request.feedback.extra_data_source), validator_cls
            )
        return strategy

    def _form_reads_as_valid(self, value: object) -> bool:
        """Whether servers read what is sent for an urlencoded form as a valid one."""
        fields = self.serialize_form(value, self.media_type) if isinstance(value, dict) else value
        return sent_body_reads_as_valid(
            self, value, self.media_type, content=encode_urlencoded(fields), content_type=self.media_type
        )

    def _negatable_targets(self, schema: JsonSchema) -> tuple[MutationTargetDescriptor, ...]:
        """Mutation targets in `schema`, without the fields of an urlencoded form that accept any text."""
        from schemathesis.specs.openapi.negative.mutations import (
            compute_mutation_targets,
            targets_beyond_property_lists,
            targets_outside_properties,
        )

        targets = self.mutation_targets if schema is self.optimized_schema else compute_mutation_targets(schema)
        if not media_types.is_form_urlencoded(self.media_type):
            return targets
        targets = targets_outside_properties(
            targets, {name for name, field in self.urlencoded_fields.items() if not field.is_negatable}
        )
        # Any text is a valid form if no field is required and undeclared ones are allowed.
        if isinstance(schema, dict) and self._form_reads_as_valid({"x-schemathesis-undeclared": ""}):
            return targets_beyond_property_lists(targets, schema)
        return targets

    def _with_examples(
        self, strategy: st.SearchStrategy, operation: OpenApiOperation, error_feedback: ErrorFeedbackStore | None
    ) -> st.SearchStrategy:
        """Mix in schema examples (20% example, 80% generated)."""
        # Drop spec examples the API has shown invalid, e.g. `"dd-MM-yyyy"` after format inference.
        validation_schema = _adjusted_schema(self.validation_schema, operation, ParameterLocation.BODY, error_feedback)
        examples = filter_schema_valid_examples(
            self._get_strategy_examples(operation), validation_schema, self.adapter.jsonschema_validator_cls
        )
        if not examples:
            return strategy
        return build_example_aware_strategy(strategy, examples)

    def _with_configured_values(
        self, strategy: st.SearchStrategy, request: StrategyRequest, schema: JsonSchema
    ) -> st.SearchStrategy:
        """Apply user-configured dictionaries, then body overrides, on top of every other source."""
        from schemathesis.generation.body_overrides import (
            build_body_override_overlay_strategy,
            resolve_body_overrides,
        )
        from schemathesis.generation.dictionaries import (
            build_pointer_dictionary_overlay_strategy,
            resolve_body_bindings,
        )

        operation = request.operation
        body_bindings = resolve_body_bindings(operation=operation, body_schema=schema)
        if body_bindings:
            strategy = build_pointer_dictionary_overlay_strategy(
                strategy,
                bindings=body_bindings,
                operation_label=operation.label,
                container_schema=schema,
                validator_cls=operation.schema.adapter.jsonschema_validator_cls,
                generation_mode=request.generation_mode,
                build_schema_strategy=_schema_strategy_builder(
                    operation, ParameterLocation.BODY, request.generation_config
                ),
                paired=request.paired,
            )
        body_overrides = resolve_body_overrides(operation=operation, body_schema=schema)
        if body_overrides:
            strategy = build_body_override_overlay_strategy(
                strategy,
                overrides=body_overrides,
                validator=self.get_validator() if request.generation_mode.is_negative else None,
            )
        return strategy

    def _build_negative_aware_strategy(
        self, request: StrategyRequest, captured_variants: list[CapturedVariant], usage_tracker: VariantUsageTracker
    ) -> st.SearchStrategy:
        """Build strategy for negative mode when captured values are available."""
        operation, feedback = request.operation, request.feedback
        negative_strategy = self.get_strategy(
            operation,
            request.generation_config,
            GenerationMode.NEGATIVE,
            feedback=feedback.for_negative(),
            mix_examples=request.mix_examples,
        )
        # Captured values are applied below, so the positive strategy is built without them.
        positive_strategy = self.get_strategy(
            operation,
            request.generation_config,
            GenerationMode.POSITIVE,
            feedback=replace(feedback, extra_data_source=None),
            mix_examples=request.mix_examples,
        )
        schema = _adjusted_schema(self.optimized_schema, operation, ParameterLocation.BODY, feedback.error_feedback)
        positive_strategy = build_hybrid_strategy(
            positive_strategy,
            captured_variants,
            usage_tracker,
            container_schema=schema if isinstance(schema, dict) else None,
            validator_cls=operation.schema.adapter.jsonschema_validator_cls,
            decay_reuse=False,
        )
        return _mix_negative_into_positive(positive_strategy, negative_strategy)


OPENAPI_20_EXCLUDE_KEYS = frozenset(["required", "name", "in", "title", "description", "x-example"])
# The rule also covers `Authorization`, but APIs do check it, so its definition stays in use.
OPENAPI_30_IGNORED_HEADER_PARAMETERS = frozenset(["accept", "content-type"])


def extract_parameter_schema_v2(parameter: Mapping[str, Any]) -> JsonSchemaObject:
    # In Open API 2.0, schema for non-body parameters lives directly in the parameter definition
    schema = {key: value for key, value in parameter.items() if key not in OPENAPI_20_EXCLUDE_KEYS}
    # Swagger 2.0 `type: array` with a scalar `enum` constrains items; move it onto `items`, intersecting enums
    if (
        schema.get("type") == "array"
        and isinstance(schema.get("enum"), list)
        and isinstance(schema.get("items"), dict)
        and all(not isinstance(v, list) for v in schema["enum"])
    ):
        items = dict(schema["items"])
        existing = items.get("enum")
        if isinstance(existing, list):
            allowed = {_to_hashable(v) for v in existing}
            items["enum"] = [v for v in schema["enum"] if _to_hashable(v) in allowed]
        else:
            items["enum"] = list(schema["enum"])
        schema["items"] = items
        del schema["enum"]
    return cast(JsonSchemaObject, _with_empty_value(schema, parameter))


def _to_hashable(value: object) -> object:
    if isinstance(value, list):
        return tuple(_to_hashable(v) for v in value)
    if isinstance(value, dict):
        return tuple(sorted((k, _to_hashable(v)) for k, v in value.items()))
    return value


def extract_parameter_schema_v3(parameter: Mapping[str, Any]) -> JsonSchema:
    if "schema" in parameter:
        return _with_empty_value(_ensure_schema(parameter["schema"], parameter), parameter)
    # https://github.com/OAI/OpenAPI-Specification/blob/master/versions/3.0.3.md#fixed-fields-10
    # > The map MUST only contain one entry.
    try:
        content = parameter["content"]
    except KeyError as exc:
        raise InvalidSchema(
            MISSING_SCHEMA_OR_CONTENT_MESSAGE.format(
                location=parameter.get("in", ""), name=parameter.get("name", "<UNKNOWN>")
            ),
        ) from exc
    location = parameter.get("in", "")
    name = parameter.get("name", "<UNKNOWN>")
    if not content:
        raise InvalidSchema(EMPTY_CONTENT_MESSAGE.format(location=location, name=name))
    media_type, media_type_object = next(iter(content.items()))
    ensure_object(media_type_object, f"Media type `{media_type}` for {location} parameter `{name}`")
    return _with_empty_value(_ensure_schema(media_type_object.get("schema", {}), parameter), parameter)


def _ensure_schema(schema: object, parameter: Mapping[str, Any]) -> JsonSchema:
    if not isinstance(schema, (dict, bool)):
        raise InvalidSchema(
            INVALID_SCHEMA_MESSAGE.format(
                location=parameter.get("in", ""),
                name=parameter.get("name", "<UNKNOWN>"),
                schema=schema,
            ),
        )
    return schema


def _with_empty_value(schema: JsonSchema, parameter: Mapping[str, Any]) -> JsonSchema:
    if parameter.get("allowEmptyValue") is not True or parameter.get("in") not in ("query", "formData"):
        return schema
    if isinstance(schema, dict) and BUNDLE_STORAGE_KEY in schema:
        return {"anyOf": [without_bundle(schema), {"enum": [""]}], BUNDLE_STORAGE_KEY: schema[BUNDLE_STORAGE_KEY]}
    return {"anyOf": [schema, {"enum": [""]}]}


def _bundle_parameter(
    parameter: Mapping,
    resolver: Resolver,
    bundler: Bundler,
    bundle_cache: BundleCache,
    skipped: list[SkippedParameter],
) -> tuple[dict[str, Any], dict[str, str], Resolver] | None:
    """Bundle a parameter definition to make it self-contained.

    `None` for an optional parameter whose reference does not resolve; the request leaves it out.
    """
    param_id = id(parameter)
    cached = bundle_cache.get(param_id)
    if cached is not None:
        _, cached_definition, cached_name_to_uri, cached_resolver = cached
        return deepclone(cached_definition), dict(cached_name_to_uri), cached_resolver

    parameter_resolver, definition = maybe_resolve_with_resolver(parameter, resolver)
    definition = resolve_example_references(definition, parameter_resolver)
    schema = definition.get("schema")
    name_to_uri = {}
    try:
        if schema is not None:
            definition = dict(definition)
            if definition.get("content") is None:
                definition.pop("content", None)
            else:
                ensure_object(
                    definition["content"],
                    f"`content` for {definition.get('in', '')} parameter `{definition.get('name', '<UNKNOWN>')}`",
                )
            # A body is self-contained, so names local to it let bodies declaring the same schema bundle identically.
            # Other parameters are merged into one schema per location and need names unique across them.
            if definition.get("in") == ParameterLocation.BODY:
                bundler = Bundler(ref_siblings_apply=bundler.ref_siblings_apply)
            bundled = bundler.bundle(
                schema,
                parameter_resolver,
            )
            definition["schema"] = bundled.schema
            name_to_uri.update(bundled.name_to_uri)
        elif "content" in definition:
            location = definition.get("in", "")
            name = definition.get("name", "<UNKNOWN>")
            ensure_object(definition["content"], f"`content` for {location} parameter `{name}`")
            definition = dict(definition)
            updated_content: dict[str, Any] = {}
            for media_type, media_type_object in definition["content"].items():
                if not isinstance(media_type_object, Mapping):
                    updated_content[media_type] = media_type_object
                    continue
                media_type_resolver, media_type_object = maybe_resolve_with_resolver(
                    media_type_object, parameter_resolver, allow_boolean=True
                )
                media_type_object = dict(media_type_object)
                nested_schema = media_type_object.get("schema")
                if isinstance(nested_schema, dict):
                    bundled = bundler.bundle(
                        nested_schema,
                        media_type_resolver,
                    )
                    media_type_object["schema"] = bundled.schema
                    name_to_uri.update(bundled.name_to_uri)
                updated_content[media_type] = media_type_object
            definition["content"] = updated_content
    except BundleError as exc:
        location = parameter.get("in", "")
        name = parameter.get("name", "<UNKNOWN>")
        raise InvalidSchema.from_bundle_error(exc, location, name) from exc
    except RefResolutionError as exc:
        if not _is_skippable(definition, exc):
            raise
        skipped.append(_skipped_parameter(definition, exc))
        return None

    definition_ = cast(dict, definition)
    result = definition_, name_to_uri, parameter_resolver
    # A live `parameter` keeps its `id`, so no later parameter can reuse it and hit this entry
    bundle_cache[param_id] = (parameter, deepclone(definition_), dict(name_to_uri), parameter_resolver)
    return result


def _skipped_body(error: RefResolutionError, *, required: bool) -> SkippedParameter:
    """Record a body left out over a reference that does not resolve, or re-raise when it cannot be left out."""
    reference = unresolvable_reference(error)
    if required and not _is_recoverable_body_reference(reference):
        raise error
    return SkippedParameter(location=ParameterLocation.BODY.value, name=None, reference=reference, required=required)


def _is_recoverable_body_reference(reference: str) -> bool:
    """Whether a required body can be dropped over this reference.

    Only a same-document one: a reference into another document may have failed to load, an error to surface.
    """
    return reference.startswith("#")


def _is_skippable(definition: Mapping, error: RefResolutionError) -> bool:
    """Whether the operation stays testable without this parameter.

    A missing required body makes a known-invalid request; other required parameters have no absent state.
    """
    if not definition.get("required", False):
        return True
    return definition.get("in") == ParameterLocation.BODY.value and _is_recoverable_body_reference(
        unresolvable_reference(error)
    )


def _skipped_parameter(definition: Mapping, error: RefResolutionError) -> SkippedParameter:
    return SkippedParameter(
        location=definition.get("in", ""),
        name=definition.get("name", "<UNKNOWN>"),
        reference=unresolvable_reference(error),
        required=definition.get("required", False),
    )


OPENAPI_20_DEFAULT_BODY_MEDIA_TYPE = "application/json"
OPENAPI_20_DEFAULT_FORM_MEDIA_TYPE = "multipart/form-data"


def _validated_parameters(parameters: object, label: str) -> Sequence[Mapping[str, Any]]:
    """Return a `parameters` list, validating its shape."""
    # Shared path item parameters arrive as a tuple.
    if not isinstance(parameters, (list, tuple)):
        raise InvalidSchema(f"{label} must be a list of parameter objects")
    for index, parameter in enumerate(parameters):
        if not isinstance(parameter, dict):
            raise InvalidSchema(f"{label}[{index}] must be a parameter object")
    return parameters


def _consumed_media_types(definition: Mapping[str, Any], default_media_types: list[str]) -> list[str]:
    """Media types from `consumes` that a request can be sent with."""
    media_types = definition.get("consumes", default_media_types) or []
    if isinstance(media_types, str):
        media_types = [media_types]
    if not isinstance(media_types, (list, tuple)) or not all(isinstance(item, str) for item in media_types):
        raise InvalidSchema("`consumes` must be a list of media types")
    # Clients never send `*/*` as Content-Type
    return [media_type for media_type in media_types if media_type != "*/*"]


def _iter_bundled_parameters(
    parameters: Iterable[Mapping[str, Any]],
    resolver: Resolver,
    bundler: Bundler,
    bundle_cache: BundleCache,
    skipped: list[SkippedParameter],
) -> Iterator[tuple[dict[str, Any], dict[str, str], str, Resolver]]:
    """Parameters that name their location, with their references bundled."""
    for parameter in parameters:
        bundled_parameter = _bundle_parameter(parameter, resolver, bundler, bundle_cache, skipped)
        if bundled_parameter is None:
            continue
        definition, name_to_uri, parameter_resolver = bundled_parameter
        location = definition.get("in")
        if not isinstance(location, str):
            continue
        if location in HEADER_LOCATIONS:
            check_header_name(name_as_written(definition["name"]))
        yield definition, name_to_uri, location, parameter_resolver


def iter_parameters_v2(
    definition: Mapping[str, Any],
    shared_parameters: Sequence[Mapping[str, Any]],
    default_media_types: list[str],
    resolver: Resolver,
    adapter: ParameterAdapter,
    bundler: Bundler,
    bundle_cache: BundleCache,
    skipped: list[SkippedParameter],
) -> Iterator[OperationParameter]:
    ensure_object(definition, "Operation definition")
    operation_parameters = _validated_parameters(definition.get("parameters", []), "'parameters'")
    shared_parameters = _validated_parameters(shared_parameters, "Path item 'parameters'")

    form_parameters = []
    form_name_to_uri = {}
    for parameter, name_to_uri, location, parameter_resolver in _iter_bundled_parameters(
        chain(operation_parameters, shared_parameters), resolver, bundler, bundle_cache, skipped
    ):
        if location == "formData":
            form_parameters.append(parameter)
            form_name_to_uri.update(name_to_uri)
        elif location == ParameterLocation.BODY:
            # The original definition's `$ref` refers to the resource
            resource_name = None
            for param in chain(operation_parameters, shared_parameters):
                _, param = maybe_resolve_with_resolver(param, resolver)
                schema = param.get("schema")
                if (
                    param.get("in") == ParameterLocation.BODY
                    and isinstance(schema, dict)
                    and isinstance(schema.get("$ref"), str)
                ):
                    resource_name = resource_name_from_ref(schema["$ref"])
            # `application/json` is the most common body media type
            for media_type in _consumed_media_types(definition, default_media_types) or (
                OPENAPI_20_DEFAULT_BODY_MEDIA_TYPE,
            ):
                body = OpenApiBody(
                    definition=parameter,
                    is_required=parameter.get("required", False),
                    media_type=media_type,
                    name_to_uri=name_to_uri,
                    resource_name=resource_name,
                    adapter=adapter,
                )
                body.resolver = parameter_resolver
                yield body
        else:
            yield OpenApiParameter.from_definition(
                definition=parameter, name_to_uri=name_to_uri, adapter=adapter, resolver=parameter_resolver
            )

    if form_parameters:
        form_data = form_data_to_json_schema(form_parameters)
        # `multipart/form-data` is the broadest form media type: it can contain files
        form_data_media_types = _consumed_media_types(definition, default_media_types) or (
            OPENAPI_20_DEFAULT_FORM_MEDIA_TYPE,
        )
        # Without a form media type in `consumes`, use multipart for file parameters, else urlencoded
        form_media_types = [m for m in form_data_media_types if is_form(m)]
        if not form_media_types:
            has_file = any(parameter.get("type") == "file" for parameter in form_parameters)
            form_media_types = ["multipart/form-data" if has_file else "application/x-www-form-urlencoded"]
        for media_type in form_media_types:
            # Individual `formData` parameters are joined into a single "composite" one.
            yield OpenApiBody(
                definition=form_data,
                is_required=True,
                resource_name=None,
                media_type=media_type,
                name_to_uri=form_name_to_uri,
                adapter=adapter,
            )


def iter_parameters_v3(
    definition: Mapping[str, Any],
    shared_parameters: Sequence[Mapping[str, Any]],
    default_media_types: list[str],
    resolver: Resolver,
    adapter: ParameterAdapter,
    bundler: Bundler,
    bundle_cache: BundleCache,
    skipped: list[SkippedParameter],
) -> Iterator[OperationParameter]:
    # TODO: Typing
    ensure_object(definition, "Operation definition")
    operation = definition

    seen_querystring = False
    seen_query = False

    operation_parameters = _validated_parameters(definition.get("parameters", []), "'parameters'")
    shared_parameters = _validated_parameters(shared_parameters, "Path item 'parameters'")

    for parameter, name_to_uri, location, parameter_resolver in _iter_bundled_parameters(
        chain(operation_parameters, shared_parameters), resolver, bundler, bundle_cache, skipped
    ):
        if location == "querystring":
            if seen_querystring:
                raise InvalidSchema("OpenAPI 3.2 allows at most one `querystring` parameter per operation")
            if seen_query:
                raise InvalidSchema("OpenAPI 3.2 does not allow `query` and `querystring` parameters together")
            seen_querystring = True
        elif location == "query":
            if seen_querystring:
                raise InvalidSchema("OpenAPI 3.2 does not allow `query` and `querystring` parameters together")
            seen_query = True

        yield OpenApiParameter.from_definition(
            definition=parameter, name_to_uri=name_to_uri, adapter=adapter, resolver=parameter_resolver
        )

    request_body_or_ref = operation.get("requestBody")
    if request_body_or_ref is not None:
        ensure_object(request_body_or_ref, "`requestBody`")
        body_resolver, request_body = maybe_resolve_with_resolver(request_body_or_ref, resolver)

        required = request_body.get("required", False)
        ensure_object(request_body["content"], "`requestBody.content`")
        for media_type, content in request_body["content"].items():
            ensure_object(content, f"Media type `{media_type}`")
            try:
                content_resolver, content = resolve_media_type_object(content, body_resolver)
            except RefResolutionError as exc:
                skipped.append(_skipped_body(exc, required=required))
                continue
            item_schema = content.get("itemSchema")
            if item_schema is not None and (
                is_json_sequence(media_type) or is_sse(media_type) or is_positional_multipart(media_type)
            ):
                # The body is the array of the records, events or parts `itemSchema` describes
                content = {**content, "schema": json_sequence_schema(item_schema, content.get("schema"))}
            resource_name = None
            schema = content.get("schema")
            name_to_uri = {}
            if isinstance(schema, dict):
                content = dict(content)
                if isinstance(schema.get("$ref"), str):
                    resource_name = resource_name_from_ref(schema["$ref"])
                else:
                    items = schema.get("items")
                    if isinstance(items, dict) and isinstance(items.get("$ref"), str):
                        resource_name = resource_name_from_ref(items["$ref"])
                try:
                    to_bundle = cast(dict[str, Any], schema)
                    # Names local to this body, so bodies declaring the same schema bundle identically and share
                    # their converted schemas.
                    bundled = Bundler(ref_siblings_apply=bundler.ref_siblings_apply).bundle(
                        to_bundle,
                        content_resolver,
                    )
                    content["schema"] = bundled.schema
                    name_to_uri = bundled.name_to_uri
                except BundleError as exc:
                    raise InvalidSchema.from_bundle_error(exc, "body") from exc
                except RefResolutionError as exc:
                    skipped.append(_skipped_body(exc, required=required))
                    continue
            body = OpenApiBody(
                definition=content,
                is_required=required,
                media_type=media_type,
                resource_name=resource_name,
                name_to_uri=name_to_uri,
                adapter=adapter,
            )
            body.resolver = content_resolver
            yield body


# Keywords ending a pointer to a schema without a name of its own: `.../orders/items`.
_SUBSCHEMA_KEYWORDS = frozenset({"items", "additionalProperties", "schema"})
# Each member of these lists describes its own value: `oneOf/0` and `oneOf/1` are different schemas.
_SUBSCHEMA_LISTS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
# Maps keyed by author-chosen names: `properties/items` is a property called `items`.
_NAMED_MEMBERS = frozenset({"properties", "definitions", "schemas", "$defs"})


def resource_name_from_ref(reference: str) -> str:
    """Resource name for a $ref: the normalized schema name, or the pointer itself for an unnamed subschema."""
    from schemathesis.specs.openapi.stateful.dependencies.naming import normalize_schema_name

    parent, _, last = reference.rpartition("/")
    container = parent.rpartition("/")[2]
    if (last in _SUBSCHEMA_KEYWORDS and container not in _NAMED_MEMBERS) or (
        last.isdigit() and container in _SUBSCHEMA_LISTS
    ):
        # Keywords and list positions name nothing; the pointer to them tells unrelated schemas apart.
        return unquote(reference)
    return normalize_schema_name(last)


def build_path_parameter_v2(kwargs: Mapping[str, Any], adapter: ParameterAdapter) -> OpenApiParameter:
    return OpenApiParameter.from_definition(
        definition={"in": ParameterLocation.PATH.value, "required": True, "type": "string", "minLength": 1, **kwargs},
        name_to_uri={},
        adapter=adapter,
    )


def build_path_parameter_v3(kwargs: Mapping[str, Any], adapter: ParameterAdapter) -> OpenApiParameter:
    return OpenApiParameter.from_definition(
        definition={
            "in": ParameterLocation.PATH.value,
            "required": True,
            "schema": {"type": "string", "minLength": 1},
            **kwargs,
        },
        name_to_uri={},
        adapter=adapter,
    )


@dataclass
class OpenApiParameterSet(ParameterSet):
    items: list[OpenApiParameter]
    location: ParameterLocation

    __slots__ = (
        "items",
        "_positions",
        "location",
        "adapter",
        "_schema",
        "_validation_schema",
        "_schema_cache",
        "_strategy_cache",
        "_base_strategy_cache",
        "_captured_strategy_cache",
    )

    def __init__(
        self,
        location: ParameterLocation,
        items: list[OpenApiParameter] | None = None,
        *,
        adapter: ParameterAdapter,
    ) -> None:
        self.location = location
        self.adapter = adapter
        self.items = items or []
        # Position in `items` by name; the first one wins when names repeat.
        self._positions: dict[str, int] = {}
        for position, item in enumerate(self.items):
            self._positions.setdefault(item.name, position)
        self._schema: dict | NotSet = NOT_SET
        self._validation_schema: dict | NotSet = NOT_SET
        self._schema_cache: dict[frozenset[str], dict[str, Any]] = {}
        self._strategy_cache: dict[tuple[frozenset[str], GenerationMode, StrategyCacheKey], st.SearchStrategy] = {}
        # Strategies beneath the captured-variant overlay, for operations that consume captured values.
        self._base_strategy_cache: dict[tuple[frozenset[str], GenerationMode, StrategyCacheKey], st.SearchStrategy] = {}
        # The latest strategy with captured variants on top, reused until the variants change.
        self._captured_strategy_cache: dict[tuple[frozenset[str], GenerationMode], _CapturedStrategy] = {}

    def add(self, parameter: OpenApiParameter) -> None:
        # An operation's own parameter is seen first and overrides a path item declaring the same name.
        if self.location == ParameterLocation.HEADER:
            lowered = parameter.name.lower()
            for index, existing in enumerate(self.items):
                if existing.name.lower() != lowered:
                    continue
                # Names that differ only in case are one HTTP header, so a required duplicate promotes the one that won.
                if existing.name != parameter.name and parameter.is_required and not existing.is_required:
                    self.items[index] = OpenApiParameter.from_definition(
                        definition={**existing.definition, "required": True},
                        name_to_uri=existing.name_to_uri,
                        adapter=existing.adapter,
                        resolver=existing.resolver,
                    )
                return
        elif parameter.name in self:
            return
        self._positions.setdefault(parameter.name, len(self.items))
        self.items.append(parameter)

    def get(self, name: str) -> OpenApiParameter | None:
        return self.items[self._positions[name]] if name in self else None

    def __contains__(self, name: object) -> bool:
        # Hooks may set `case.query` to pairs, which are not always hashable.
        return isinstance(name, str) and name in self._positions

    def without_ignored_headers(self) -> OpenApiParameterSet:
        """Parameters whose definitions apply to requests."""
        if self.location != ParameterLocation.HEADER:
            return self
        ignored = self.adapter.ignored_header_parameters
        items = [item for item in self.items if item.name.lower() not in ignored]
        if len(items) == len(self.items):
            return self
        return OpenApiParameterSet(self.location, items, adapter=self.adapter)

    @property
    def schema(self) -> dict[str, Any]:
        if self._schema is NOT_SET:
            self._schema = parameters_to_json_schema(self.items, self.location)
        assert not isinstance(self._schema, NotSet)
        return self._schema

    @property
    def validation_schema(self) -> dict[str, Any]:
        # Keeps `prefixItems` for Draft 2020-12 validators
        if self._validation_schema is NOT_SET:
            self._validation_schema = parameters_to_validation_schema(self.items, self.location)
        assert not isinstance(self._validation_schema, NotSet)
        return self._validation_schema

    @property
    def name_to_uri(self) -> dict[str, str]:
        """`name_to_uri` of every parameter; one shared bundler keeps names unique, so merging is safe."""
        result: dict[str, str] = {}
        for item in self.items:
            result.update(item.name_to_uri)
        return result

    def get_schema_with_exclusions(self, exclude: Collection[str]) -> dict[str, Any]:
        exclude_key = _EMPTY_EXCLUDE_KEY if not exclude else frozenset(exclude)

        if exclude_key in self._schema_cache:
            return self._schema_cache[exclude_key]

        schema = self._apply_exclusions(self.schema, exclude_key)
        self._schema_cache[exclude_key] = schema
        return schema

    def _apply_exclusions(self, base: dict[str, Any], exclude_key: frozenset[str]) -> dict[str, Any]:
        if not exclude_key:
            return base
        # Copy, so the cached schema stays intact
        schema = dict(base)
        # Header names are case-insensitive
        fold = str.lower if self.location == ParameterLocation.HEADER else str
        excluded = {fold(name) for name in exclude_key}
        schema["properties"] = {key: value for key, value in schema["properties"].items() if fold(key) not in excluded}
        if "required" in schema:
            kept = [key for key in schema["required"] if fold(key) not in excluded]
            if kept:
                schema["required"] = kept
            else:
                # `required` must contain at least one item per JSON Schema; drop the key.
                del schema["required"]
        return schema

    def get_strategy(
        self,
        operation: OpenApiOperation,
        generation_config: GenerationConfig,
        generation_mode: GenerationMode,
        exclude: Collection[str] = (),
        feedback: FeedbackSources = NO_FEEDBACK,
        mix_examples: bool = True,
        paired: PairedEntries | None = None,
    ) -> st.SearchStrategy:
        exclude_key = _EMPTY_EXCLUDE_KEY if not exclude else frozenset(exclude)
        strategy_key = _strategy_cache_key(operation, generation_config, feedback, mix_examples)
        cache_key = (exclude_key, generation_mode, strategy_key) if strategy_key is not None else None
        # Paired entries change from case to case, and captured variants with new responses, so the strategy beneath
        # them is cached on its own.
        builds_per_case = paired is not None or _captured_variants_active(feedback.extra_data_source, operation)
        if cache_key is not None and not builds_per_case and cache_key in self._strategy_cache:
            return self._strategy_cache[cache_key]

        schema = _adjusted_schema(
            self.get_schema_with_exclusions(exclude), operation, self.location, feedback.error_feedback
        )
        captured = _captured_variants(feedback.extra_data_source, operation, self.location, schema)
        reuse_key = strategy_key if builds_per_case and paired is None else None
        if reuse_key is not None:
            reused = self._captured_strategy_cache.get((exclude_key, generation_mode))
            if reused is not None and reused.matches(reuse_key, captured):
                return reused.strategy
        source = captured
        if captured is not None and self.location == ParameterLocation.PATH:
            captured = self._variants_fitting_path(*captured)
        request = StrategyRequest(operation, generation_config, generation_mode, feedback, mix_examples, paired)
        if captured is not None and generation_mode.is_negative:
            # Mostly reuse captured values to reach deeper application logic, with occasional negative cases.
            strategy = self._build_negative_aware_strategy(request, exclude)
        else:
            base_key = cache_key if builds_per_case else None
            # A schema written as `true` / `false` needs the object form for downstream usage.
            strategy = self._build_strategy(request, as_object_schema(schema), exclude_key, captured, base_key)

        if cache_key is not None and not builds_per_case:
            self._strategy_cache[cache_key] = strategy
        elif reuse_key is not None:
            self._captured_strategy_cache[(exclude_key, generation_mode)] = _CapturedStrategy(
                reuse_key, source[0] if source is not None else None, strategy
            )
        return strategy

    def _variants_fitting_path(
        self, variants: list[CapturedVariant], usage_tracker: VariantUsageTracker
    ) -> tuple[list[CapturedVariant], VariantUsageTracker]:
        """Drop captured values that a path segment can't hold, e.g. ids holding a `/`."""
        from schemathesis.openapi.generation.filters import is_valid_path

        allowed = _get_explicit_intent_path_names(parameters=self.items)
        for variant in variants:
            if variant.fits_path is None:
                variant.fits_path = is_valid_path(
                    _quote_path_safe(cast("dict[str, Any]", variant.overlay), quote_all),
                    allow_encoded_slash_for=allowed,
                )
        return [variant for variant in variants if variant.fits_path], usage_tracker

    def _build_strategy(
        self,
        request: StrategyRequest,
        schema: JsonSchemaObject,
        exclude_key: frozenset[str],
        captured: tuple[list[CapturedVariant], VariantUsageTracker] | None,
        base_key: tuple[frozenset[str], GenerationMode, StrategyCacheKey] | None,
    ) -> st.SearchStrategy:
        from hypothesis import strategies as st

        operation, generation_mode = request.operation, request.generation_mode
        if generation_mode.is_negative and not schema.get("properties"):
            # All properties were excluded, so nothing is left to negate
            return st.none()
        strategy = self._base_strategy_cache.get(base_key) if base_key is not None else None
        if strategy is None:
            strategy = self._build_base_strategy(request, schema, exclude_key)
            if base_key is not None:
                self._base_strategy_cache[base_key] = strategy
        if strategy is EMPTY_STRATEGY:
            # Returned as is, so callers still recognize the schema as unsatisfiable
            return strategy
        strategy = _with_dictionary_values(
            strategy, operation, self.location, schema, request.generation_config, generation_mode, request.paired
        )
        if captured is not None:
            variants, usage_tracker = captured
            strategy = build_hybrid_strategy(
                strategy,
                variants,
                usage_tracker,
                decay_reuse=_captured_values_fill_whole_case(operation, self.location, variants),
            )
        return _serialize_for_location(
            strategy,
            self.location,
            generation_mode.is_negative,
            operation.get_parameter_serializer(self.location),
            schema,
            self.items,
        )

    def _build_base_strategy(
        self, request: StrategyRequest, schema: JsonSchemaObject, exclude_key: frozenset[str]
    ) -> st.SearchStrategy:
        """Generate parameter values with every overlay except dictionaries and captured values."""
        from schemathesis.specs.openapi._hypothesis import GENERATION_MODE_TO_STRATEGY_FACTORY

        operation, generation_mode = request.operation, request.generation_mode
        validator_cls = operation.schema.adapter.jsonschema_validator_cls
        # Negative filter needs `prefixItems` intact so `Draft202012Validator` can be constructed.
        validation_schema = (
            self._apply_exclusions(parameters_to_validation_schema(self.items, self.location), exclude_key)
            if generation_mode.is_negative
            else None
        )
        strategy = GENERATION_MODE_TO_STRATEGY_FACTORY[generation_mode](
            schema,
            operation.label,
            self.location,
            None,
            request.generation_config,
            validator_cls,
            self.name_to_uri,
            validation_schema=validation_schema,
            target_descriptors=self._negatable_targets(schema) if generation_mode.is_negative else None,
            stays_invalid=self._sent_value_check(operation) if generation_mode.is_negative else None,
        )
        if strategy is EMPTY_STRATEGY or not generation_mode.is_positive:
            return strategy
        # Examples go first to share later transformations; path integers precede constants so a literal stays final;
        # constants precede semantic values so response-derived ones win.
        properties = schema.get("properties", {})
        if request.mix_examples:
            strategy = _with_parameter_examples(strategy, self.items, exclude_key, properties, validator_cls)
        if self.location == ParameterLocation.PATH:
            strategy = _with_positive_path_integers(strategy, schema, validator_cls)
        constants_value_source = request.feedback.constants_value_source
        if constants_value_source is not None:
            strategy = build_constants_overlay_strategy(
                strategy,
                source=constants_value_source,
                schema_properties=_without_security_parameters(properties, operation, self.location),
                validator_cls=validator_cls,
                location=self.location.value,
                generation_config=request.generation_config,
                container_schema=schema,
            )
        # A path segment takes a pooled value only when the producer named it identically; matching
        # a bare `format` there would put any pooled identifier into any path.
        return _with_semantic_values(
            strategy,
            schema,
            _semantic_index(request.feedback.extra_data_source),
            validator_cls,
            name_only=self.location == ParameterLocation.PATH,
        )

    def _negatable_targets(self, schema: JsonSchemaObject) -> tuple[MutationTargetDescriptor, ...]:
        """Mutation targets in `schema`, without the parameters that accept any text."""
        from schemathesis.specs.openapi.negative.mutations import compute_mutation_targets, targets_outside_properties

        return targets_outside_properties(
            compute_mutation_targets(schema), {item.name for item in self.items if not item.is_negatable}
        )

    def _sent_value_check(self, operation: OpenApiOperation) -> SentValueCheck:
        write = _parameter_writer(self.location, operation.get_parameter_serializer(self.location), self.items)

        def check(
            name: str, values: dict[str, Any], mutations: Sequence[Mutation], validator: jsonschema_rs.Validator | None
        ) -> bool:
            parameter = self.get(name)
            return parameter is None or is_invalid_as_sent(parameter, write(values), mutations, validator)

        return check

    def _build_negative_aware_strategy(self, request: StrategyRequest, exclude: Collection[str]) -> st.SearchStrategy:
        """Negative-mode strategy with captured values: 97% positive with captured values, 3% negative."""
        # Without captured values, so building the negative strategy does not recurse back here
        negative_strategy = self.get_strategy(
            request.operation,
            request.generation_config,
            GenerationMode.NEGATIVE,
            exclude,
            feedback=request.feedback.for_negative(),
            mix_examples=request.mix_examples,
        )
        positive_strategy = self.get_strategy(
            request.operation,
            request.generation_config,
            GenerationMode.POSITIVE,
            exclude,
            feedback=request.feedback,
            mix_examples=request.mix_examples,
        )
        return _mix_negative_into_positive(positive_strategy, negative_strategy)


COMBINED_FORM_DATA_MARKER = "x-schemathesis-form-parameter"


def form_data_to_json_schema(parameters: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    parameter_data = (
        (name_as_written(param["name"]), extract_parameter_schema_v2(param), param.get("required", False))
        for param in parameters
    )

    merged = _merge_parameters_to_object_schema(parameter_data, ParameterLocation.BODY)

    return {"schema": merged, COMBINED_FORM_DATA_MARKER: list(parameters)}


def parameters_to_json_schema(parameters: Iterable[OpenApiParameter], location: ParameterLocation) -> dict[str, Any]:
    parameter_data = ((param.name, param.optimized_schema, param.is_required) for param in parameters)

    return _merge_parameters_to_object_schema(parameter_data, location)


def parameters_to_validation_schema(
    parameters: Iterable[OpenApiParameter], location: ParameterLocation
) -> dict[str, Any]:
    """Merged validation schemas, with `prefixItems` kept for Draft 2020-12 validators."""
    parameter_data = ((param.name, param.validation_schema, param.is_required) for param in parameters)

    return _merge_parameters_to_object_schema(parameter_data, location)


def _merge_parameters_to_object_schema(
    parameters: Iterable[tuple[str, Any, bool]], location: ParameterLocation
) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    bundled: dict[str, Any] = {}

    for name, subschema, is_required in parameters:
        if isinstance(subschema, dict) and BUNDLE_STORAGE_KEY in subschema:
            # One shared bundler keeps bundled names unique
            bundled.update(subschema[BUNDLE_STORAGE_KEY])
            subschema = without_bundle(subschema)

        if isinstance(subschema, dict):
            # Plain string headers get a header format, a structured one for known headers
            if location.is_in_header and list(subschema) == ["type"] and subschema["type"] == "string":
                format_key = KNOWN_HEADER_FORMATS.get(name.lower(), HEADER_FORMAT)
                subschema = {**subschema, "format": format_key}
            elif (
                location == ParameterLocation.PATH
                and subschema.get("type") == "string"
                and "minLength" not in subschema
            ):
                subschema = {**subschema, "minLength": 1}

        properties[name] = subschema

        # Path parameters are always required
        if (location == ParameterLocation.PATH or is_required) and name not in required:
            required.append(name)

    merged = {
        "properties": properties,
        "additionalProperties": False,
        "type": "object",
    }
    if required:
        merged["required"] = required
    if bundled:
        merged[BUNDLE_STORAGE_KEY] = bundled

    return merged

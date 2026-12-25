from __future__ import annotations

import re
from collections.abc import Collection, Container, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, NoReturn, cast

import jsonschema_rs
from hypothesis import event, note, reject
from hypothesis import strategies as st
from requests.structures import CaseInsensitiveDict

from schemathesis import auths
from schemathesis.config import GenerationConfig
from schemathesis.core import NOT_SET, media_types
from schemathesis.core.cache import MISSING
from schemathesis.core.control import SkipTest
from schemathesis.core.error_feedback import ErrorFeedbackStore, ObservationKind
from schemathesis.core.errors import (
    SERIALIZERS_SUGGESTION_MESSAGE,
    InvalidSchema,
    MalformedMediaType,
    SerializationNotPossible,
)
from schemathesis.core.jsonschema import CANONICALIZE_DRAFT_BY_VALIDATOR, resolve_bundled_ref, resolve_bundled_root
from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY
from schemathesis.core.jsonschema.numeric import (
    bounds_are_unsatisfiable,
    is_numeric_bound,
    next_float32,
    resolve_inclusive_bounds,
)
from schemathesis.core.jsonschema.types import JsonSchema, JsonValue, as_object_schema, declares_type
from schemathesis.core.media_types import (
    find_media_type_strategy,
    iter_matching_media_type_strategies,
)
from schemathesis.core.mutations import MutationMetadata
from schemathesis.core.parameters import CONCRETE_LOCATIONS, ParameterLocation
from schemathesis.core.timing import Instant
from schemathesis.core.transforms import deepclone, jsonify_python_specific_types
from schemathesis.core.transport import prepare_urlencoded
from schemathesis.generation import GenerationMode
from schemathesis.generation._hooks import case_hook_dispatchers
from schemathesis.generation.dictionaries import (
    PairedDictionaries,
    PairedEntries,
    draw_paired_entries,
    pair_operation_dictionaries,
)
from schemathesis.generation.feedback import NO_FEEDBACK, FeedbackSources
from schemathesis.generation.hypothesis import custom_formats_cache, uniform_randoms
from schemathesis.generation.jsonschema.builder import EMPTY_STRATEGY, build
from schemathesis.generation.meta import (
    CaseMetadata,
    ComponentInfo,
    GenerationInfo,
    PhaseData,
    PhaseInfo,
    TestPhase,
    build_phase_data,
)
from schemathesis.generation.value import GeneratedValue
from schemathesis.hooks import HookContext, HookDispatcher, apply_to_all_dispatchers
from schemathesis.openapi.generation.filters import is_valid_urlencoded
from schemathesis.resources import PoolDraw, SemanticDraw
from schemathesis.schemas import APIOperation
from schemathesis.specs.openapi.adapter.parameters import (
    OpenApiBody,
    OpenApiParameter,
    OpenApiParameterSet,
    build_constants_overlay_strategy,
    collect_object_properties,
)
from schemathesis.specs.openapi.coverage._schema import ANNOTATION_KEYWORDS
from schemathesis.specs.openapi.diagnostics import build_unsatisfiable_schema_error
from schemathesis.specs.openapi.formats import (
    DEFAULT_HEADER_EXCLUDE_CHARACTERS,
    HEADER_FORMAT,
    INVALID_HEADER_CHARS,
    STRING_FORMATS,
    alphabet_for,
    format_lengths_for,
    get_alphabet_format_strategies,
    get_default_format_strategies,
    header_values,
)
from schemathesis.specs.openapi.headers import PLAIN_HEADER_FORMATS, get_header_format_strategies
from schemathesis.specs.openapi.negative import (
    negative_schema,
    wrap_before_generate_hook_for_generated_value,
    wrap_filter_hook_for_generated_value,
    wrap_flatmap_hook_for_generated_value,
    wrap_map_hook_for_generated_value,
)
from schemathesis.specs.openapi.negative.mutations import has_negatable_target
from schemathesis.specs.openapi.negative.utils import is_binary_format
from schemathesis.transport.serialization import Binary, quote_all

if TYPE_CHECKING:
    from schemathesis.generation.dictionaries import DictionaryDraw
    from schemathesis.python._constants.pool import ConstantDraw, ConstantsPool
    from schemathesis.specs.openapi.schemas import OpenApiOperation

# Probability of generating valid headers in negative mode
VALID_HEADER_PROBABILITY = 0.95
# Strategies without varying input are deterministic, so they are built once at import.
_NONE_STRATEGY: st.SearchStrategy = st.none()
_JUST_NOT_SET: st.SearchStrategy = st.just(NOT_SET)
_LOCATION_NAME_TO_ENUM: dict[str, ParameterLocation] = {
    "query": ParameterLocation.QUERY,
    "path": ParameterLocation.PATH,
    "header": ParameterLocation.HEADER,
    "cookie": ParameterLocation.COOKIE,
    "body": ParameterLocation.BODY,
}


def _draw(draw: st.DrawFn, strategy: st.SearchStrategy, operation: APIOperation) -> Any:
    if strategy is EMPTY_STRATEGY:
        # An empty strategy only rejects, and stateful testing would then report success without testing this.
        raise build_unsatisfiable_schema_error(operation)
    try:
        return draw(strategy)
    except jsonschema_rs.ValidationError as exc:
        raise InvalidSchema.from_jsonschema_error(
            exc,
            path=operation.path,
            method=operation.method,
            config=operation.schema.config.output,
        ) from None


@st.composite
def openapi_cases(
    draw: st.DrawFn,
    *,
    operation: APIOperation,
    hooks: HookDispatcher | None = None,
    auth_storage: auths.AuthStorage | None = None,
    generation_mode: GenerationMode = GenerationMode.POSITIVE,
    path_parameters: dict[str, Any] | None = None,
    headers: dict[str, Any] | None = None,
    cookies: dict[str, Any] | None = None,
    query: dict[str, Any] | None = None,
    body: Any = NOT_SET,
    media_type: str | None = None,
    phase: TestPhase = TestPhase.FUZZING,
    feedback: FeedbackSources = NO_FEEDBACK,
    unnegated_locations: frozenset[ParameterLocation] = frozenset(),
) -> Any:
    """Strategy for `Case` instances that keeps explicit `path_parameters`, `headers`, `cookies`, `query` and `body`.

    A partial explicit container gets its missing parameters generated; optional ones may stay absent.
    Locations in `unnegated_locations` stay valid in a negative case.
    """
    started_at = Instant()

    generation_config = operation.schema.config.generation_for(operation=operation, phase=phase.value)

    ctx = HookContext(operation=operation)

    # Don't mix in schema examples during EXAMPLES phase - they're handled separately there
    mix_examples = phase != TestPhase.EXAMPLES

    negated = _draw_negated_locations(
        draw,
        operation,
        generation_mode,
        explicit={
            ParameterLocation.PATH: path_parameters,
            ParameterLocation.HEADER: headers,
            ParameterLocation.COOKIE: cookies,
            ParameterLocation.QUERY: query,
        },
        body_is_generated=body is NOT_SET,
        unnegated_locations=unnegated_locations,
    )
    if generation_mode.is_negative and negated is None and phase != TestPhase.STATEFUL:
        # No location can hold a negated value, so reject the case, or skip the test in negative-only mode.
        _reject_without_negated_values(generation_config)

    pairs = _dictionary_pairs(operation, generation_config)
    entries = draw_paired_entries(draw(uniform_randoms()), pairs) if pairs else {}
    # Negative cases draw pairs too, for the locations they keep valid.
    paired = PairedEntries(entries) if entries else None
    # Drawn in this order: path, headers, cookies, query.
    # A list, not a generator: PyPy replaces a `TypeError` raised while unpacking a generator with its own message.
    path_parameters_, headers_, cookies_, query_ = [
        generate_parameter(
            location,
            explicit,
            operation,
            draw,
            ctx,
            hooks,
            _mode_for(location, generation_mode, negated),
            generation_config,
            feedback=feedback,
            mix_examples=mix_examples,
            paired=paired,
            # Configured auth overwrites these on the wire, so drawing them only repeats the same request.
            exclude=feedback.auth_headers
            if location == ParameterLocation.HEADER and generation_mode.is_positive
            else frozenset(),
        )
        for location, explicit in (
            (ParameterLocation.PATH, path_parameters),
            (ParameterLocation.HEADER, headers),
            (ParameterLocation.COOKIE, cookies),
            (ParameterLocation.QUERY, query),
        )
    ]

    if body is not NOT_SET:
        _ensure_explicit_body_is_serializable(operation, body, media_type)
        body_ = ValueContainer(value=body, location="body", generator=None, meta=None)
    elif operation.body:
        body_, media_type = _generate_body(
            draw,
            operation,
            ctx,
            hooks,
            _mode_for(ParameterLocation.BODY, generation_mode, negated),
            generation_config,
            feedback=feedback,
            mix_examples=mix_examples,
            paired=paired,
        )
    else:
        body_ = ValueContainer(value=body, location="body", generator=None, meta=None)

    # Hooks may drop every negated value, so negate the locations this case kept valid.
    # A stateful step is exempt: rejecting it discards the whole scenario, so it goes out as a positive one.
    if (
        negated is not None
        and phase != TestPhase.STATEFUL
        and not any_negated_values([query_, cookies_, headers_, path_parameters_, body_])
    ):
        return draw(
            openapi_cases(
                operation=operation,
                hooks=hooks,
                auth_storage=auth_storage,
                generation_mode=generation_mode,
                path_parameters=path_parameters,
                headers=headers,
                cookies=cookies,
                query=query,
                body=body,
                media_type=media_type,
                phase=phase,
                feedback=feedback,
                unnegated_locations=unnegated_locations | negated,
            )
        )

    effective_generation_mode, phase_data = _describe_generation(
        generation_mode, phase, (query_, cookies_, headers_, path_parameters_, body_)
    )
    body_value, multipart_content_types = _split_form_body(body_.value)
    # Provenance is reported in this order: query, path, headers, cookies, body.
    pool_draws, semantic_draws, dictionary_draws, constants_draws = _collect_draws(
        (query_, path_parameters_, headers_, cookies_, body_)
    )
    header_values = headers_.value
    # A positive `Content-Type` header must describe the body it is sent with; a negated one stays a fuzz target.
    if media_type is not None and header_values and headers_.generator != GenerationMode.NEGATIVE:
        header_values = _pin_content_type_header(operation, header_values, headers, media_type)
    instance = operation.Case(
        media_type=media_type,
        path_parameters=path_parameters_.value or {},
        headers=header_values or CaseInsensitiveDict(),
        cookies=cookies_.value or {},
        query=query_.value or {},
        body=body_value,
        multipart_content_types=multipart_content_types,
        _meta=CaseMetadata(
            generation=GenerationInfo(
                time=started_at.elapsed,
                mode=effective_generation_mode,
            ),
            phase=PhaseInfo(name=phase, data=phase_data),
            components=_component_modes(query_, path_parameters_, headers_, cookies_, body_),
            pool_draws=pool_draws,
            semantic_draws=semantic_draws,
            dictionary_draws=dictionary_draws,
            constants_draws=constants_draws,
        ),
    )
    auth_context = auths.AuthContext(
        operation=operation,
        app=operation.app,
    )
    provided = _provided_parameters(headers, query, cookies, pool_draws)
    log = feedback.auth_header_log if generation_mode.is_positive and operation.headers else None
    declared = [parameter.name for parameter in operation.headers] if log is not None else []
    before = {name: instance.headers.get(name) for name in declared}
    has_hooks = partial(_has_container_hooks, operation, hooks)
    auths.set_on_generated_case(instance, auth_context, auth_storage, provided, has_hooks=has_hooks)
    if log is not None:
        # Auth may replace the container with a plain dict, so look names up case-insensitively.
        after = CaseInsensitiveDict(instance.headers)
        written = {name for name in declared if name in after and after[name] is not before[name]}
        log.record(operation.label, written=written, kept=set(declared) - written)
    return instance


def _reject_without_negated_values(generation_config: GenerationConfig) -> NoReturn:
    if generation_config.modes == [GenerationMode.NEGATIVE]:
        raise SkipTest("Impossible to generate negative test cases")
    reject()


def _mode_for(
    location: ParameterLocation, generation_mode: GenerationMode, negated: set[ParameterLocation] | None
) -> GenerationMode:
    if negated is None or location in negated:
        return generation_mode
    return GenerationMode.POSITIVE


def _ensure_explicit_body_is_serializable(operation: APIOperation, body: Any, media_type: str | None) -> None:
    # Custom media type strategies produce only bytes, so a non-bytes explicit body cannot be serialized
    if not isinstance(body, bytes) and media_type and find_media_type_strategy(media_type) is not None:
        all_media_types = operation.schema.get_request_payload_content_types(operation)
        raise SerializationNotPossible.from_media_types(*all_media_types)


def _generate_body(
    draw: st.DrawFn,
    operation: APIOperation,
    ctx: HookContext,
    hooks: HookDispatcher | None,
    generation_mode: GenerationMode,
    generation_config: GenerationConfig,
    *,
    feedback: FeedbackSources,
    mix_examples: bool,
    paired: PairedEntries | None = None,
) -> tuple[ValueContainer, str]:
    """Draw a body and the media type it is sent with."""
    candidates, generation_mode = _body_candidates(operation.body.items, generation_mode)
    parameter = draw(st.sampled_from(candidates))
    media_type = _draw_body_media_type(draw, operation, parameter)
    strategy = _get_body_strategy(
        parameter,
        media_type,
        operation,
        generation_config,
        draw,
        generation_mode,
        feedback=feedback,
        mix_examples=mix_examples,
        paired=paired if generation_mode.is_positive else None,
    )
    strategy = apply_hooks(operation, ctx, hooks, strategy, ParameterLocation.BODY, generation_mode)
    if media_types.is_form_urlencoded(media_type):
        # The hybrid strategy wraps captured pool variants in `GeneratedValue`; rewrapping keeps their `pool_draws`.
        strategy = strategy.map(
            wrap_map_hook_for_generated_value(_prepare_urlencoded_form, prune_constants=False)
        ).filter(wrap_filter_hook_for_generated_value(_is_valid_urlencoded_form))
    generated = _draw(draw, strategy, operation)
    # Negative strategies return `GeneratedValue`, positive ones a plain value
    if not isinstance(generated, GeneratedValue):
        generated = GeneratedValue(generated, None)
    body = generated.value
    credentials = operation.schema.bootstrapped_credentials.get(operation.label)
    # Generated credentials never match an account, so logins and the session operations behind them stay untested.
    if credentials is not None and generation_mode.is_positive and isinstance(body, dict) and draw(st.booleans()):
        body = {**body, **credentials}
    container = ValueContainer(
        value=body,
        location="body",
        generator=generation_mode,
        meta=generated.meta,
        pool_draws=generated.pool_draws,
        semantic_draws=generated.semantic_draws,
        dictionary_draws=generated.dictionary_draws,
        constants_draws=generated.constants_draws,
    )
    return container, media_type


def _body_candidates(
    items: list[OpenApiBody], generation_mode: GenerationMode
) -> tuple[list[OpenApiBody], GenerationMode]:
    if generation_mode.is_negative:
        candidates = [item for item in items if item.is_negatable]
        if candidates:
            return candidates, generation_mode
        return items, GenerationMode.POSITIVE
    return items, generation_mode


def _draw_body_media_type(draw: st.DrawFn, operation: APIOperation, parameter: OpenApiBody) -> str:
    # Parameter may have a wildcard media type. In this case, choose any supported one
    try:
        possible_media_types = sorted(
            operation.schema.transport.get_matching_media_types(parameter.media_type), key=lambda x: x[0]
        )
    except MalformedMediaType as exc:
        raise InvalidSchema.from_malformed_media_type(
            exc, parameter.media_type, path=operation.path, method=operation.method
        ) from exc
    if not possible_media_types:
        all_media_types = operation.schema.get_request_payload_content_types(operation)
        if all(
            operation.schema.transport.get_first_matching_media_type(media_type) is None
            for media_type in all_media_types
        ):
            # No media type of this operation is supported
            raise SerializationNotPossible.from_media_types(*all_media_types) from None
        # Other media types are possible - avoid choosing this media type in the future
        event_text = f"Can't serialize data to `{parameter.media_type}`."
        note(f"{event_text} {SERIALIZERS_SUGGESTION_MESSAGE}")
        event(event_text)
        reject()
    media_type, _ = draw(st.sampled_from(possible_media_types))
    return media_type


def _prepare_urlencoded_form(value: Any) -> Any:
    # Keep the per-property content types a form body has.
    if isinstance(value, FormBodyWithContentTypes):
        return FormBodyWithContentTypes(body=prepare_urlencoded(value.body), content_types=value.content_types)
    return prepare_urlencoded(value)


def _is_valid_urlencoded_form(value: Any) -> bool:
    if isinstance(value, FormBodyWithContentTypes):
        return is_valid_urlencoded(value.body)
    return is_valid_urlencoded(value)


def _describe_generation(
    generation_mode: GenerationMode, phase: TestPhase, containers: tuple[ValueContainer, ...]
) -> tuple[GenerationMode, PhaseData]:
    """The mode the drawn case ended up in, and what made it negative."""
    # An invalid dictionary draw is negative even when the overlay stripped its parameter's mutation metadata.
    first_invalid_dictionary_draw: DictionaryDraw | None = next(
        (draw for container in containers for draw in container.dictionary_draws if not draw.matches_schema),
        None,
    )
    if not generation_mode.is_negative or (
        not any(
            container.generator == GenerationMode.NEGATIVE and container.meta is not None
            for container in containers
            if container.is_generated
        )
        and first_invalid_dictionary_draw is None
    ):
        return GenerationMode.POSITIVE, build_phase_data(phase, "Positive test case")
    # Every negated container contributes; each mutation records the location it was applied to.
    metadata = MutationMetadata(
        mutations=tuple(
            mutation
            for container in containers
            if container.generator == GenerationMode.NEGATIVE and container.meta is not None
            for mutation in container.meta.mutations
        )
    )
    if metadata.mutations:
        return generation_mode, build_phase_data(
            phase,
            metadata.description,
            parameter=metadata.parameter,
            parameter_location=metadata.parameter_location,
            location=metadata.location,
            mutations=metadata.mutations,
        )
    # Mutators reject empty mutation lists and overlays drop emptied metadata, so an invalid draw is what is left.
    draw = first_invalid_dictionary_draw
    assert draw is not None
    return generation_mode, build_phase_data(
        phase,
        f"Dictionary `{draw.dictionary}` entry violates the schema for `{draw.parameter_name}`",
        parameter=draw.parameter_name,
        parameter_location=_LOCATION_NAME_TO_ENUM.get(draw.parameter_location),
    )


def _split_form_body(value: Any) -> tuple[Any, dict[str, str] | None]:
    """Separate a form body from the per-property content types it was generated with."""
    if isinstance(value, FormBodyWithContentTypes):
        return value.body, value.content_types
    return value, None


def _collect_draws(
    containers: tuple[ValueContainer, ...],
) -> tuple[tuple[PoolDraw, ...], tuple[SemanticDraw, ...], tuple[DictionaryDraw, ...], tuple[ConstantDraw, ...]]:
    return (
        tuple(draw for container in containers for draw in container.pool_draws),
        tuple(draw for container in containers for draw in container.semantic_draws),
        tuple(draw for container in containers for draw in container.dictionary_draws),
        tuple(draw for container in containers for draw in container.constants_draws),
    )


def _component_modes(
    query: ValueContainer,
    path_parameters: ValueContainer,
    headers: ValueContainer,
    cookies: ValueContainer,
    body: ValueContainer,
) -> dict[ParameterLocation, ComponentInfo]:
    return {
        kind: ComponentInfo(mode=value.mode)
        for kind, value in [
            (ParameterLocation.QUERY, query),
            (ParameterLocation.PATH, path_parameters),
            (ParameterLocation.HEADER, headers),
            (ParameterLocation.COOKIE, cookies),
            (ParameterLocation.BODY, body),
        ]
        if value.mode is not None
    }


def _has_container_hooks(operation: APIOperation, hooks: HookDispatcher | None, location: ParameterLocation) -> bool:
    # Hooked values are indistinguishable from generated ones, so any of them may be the user's.
    container = location.container_name
    return any(
        dispatcher.defines(name)
        for dispatcher in case_hook_dispatchers(operation, hooks)
        for name in (f"before_generate_{container}", f"map_{container}", f"flatmap_{container}")
    )


def _provided_parameters(
    headers: dict[str, Any] | None,
    query: dict[str, Any] | None,
    cookies: dict[str, Any] | None,
    pool_draws: tuple[PoolDraw, ...],
) -> frozenset[tuple[ParameterLocation, str]]:
    # Values from links, explicit arguments or the resource pool are real; only freshly generated credentials are dropped.
    return frozenset(
        [
            (location, name)
            for location, given in (
                (ParameterLocation.HEADER, headers),
                (ParameterLocation.QUERY, query),
                (ParameterLocation.COOKIE, cookies),
            )
            for name in given or ()
        ]
        + [(ParameterLocation(draw.location), draw.parameter_name) for draw in pool_draws]
    )


OPTIONAL_BODY_RATE = 0.05


@dataclass(slots=True)
class FormBodyWithContentTypes:
    """Form body data with selected content types for properties."""

    body: dict[str, Any]
    content_types: dict[str, str]  # selected content type per property name


def _body_required_per_feedback(operation: APIOperation, error_feedback: ErrorFeedbackStore | None) -> bool:
    """Return True when the server reported the body itself as missing for this operation."""
    if error_feedback is None:
        return False
    # Any body `must not be blank`, even a field one, means the body is required: omitting it gives another error.
    for observation in error_feedback.observations(operation_label=operation.label, location=ParameterLocation.BODY):
        if observation.kind == ObservationKind.MUST_NOT_BE_BLANK:
            return True
    return False


def _maybe_set_optional_body(
    strategy: st.SearchStrategy,
    parameter: OpenApiBody,
    operation: APIOperation,
    draw: st.DrawFn,
    error_feedback: ErrorFeedbackStore | None,
) -> st.SearchStrategy:
    """Add NOT_SET option to strategy for optional body parameters."""
    if _body_required_per_feedback(operation, error_feedback):
        return strategy
    if not parameter.is_required and (
        # An optional body whose schema allows no value can only be omitted.
        strategy is EMPTY_STRATEGY
        or draw(st.floats(min_value=0.0, max_value=1.0, allow_infinity=False, allow_nan=False, allow_subnormal=False))
        < OPTIONAL_BODY_RATE
    ):
        strategy |= _JUST_NOT_SET
    return strategy


def _accept_any_value_for(
    schema: dict[str, Any], names: Container[str], bundled: object, ancestors: tuple[dict[str, Any], ...] = ()
) -> dict[str, Any]:
    """`schema` with `names` accepting any value wherever it or its `allOf` branches declare them."""
    resolved = resolve_bundled_ref(schema, bundled)
    # A branch referencing one of its ancestors closes a cycle and stays as declared.
    if any(resolved is ancestor for ancestor in ancestors):
        return schema
    result = _accept_any_value_in_properties(resolved, names)
    branches = resolved.get("allOf")
    if isinstance(branches, list):
        result["allOf"] = [
            _accept_any_value_for(branch, names, bundled, (*ancestors, resolved))
            if isinstance(branch, dict)
            else branch
            for branch in branches
        ]
    return result


def _accept_any_value_in_properties(schema: dict[str, Any], names: Container[str]) -> dict[str, Any]:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return dict(schema)
    return {**schema, "properties": {name: {} if name in names else value for name, value in properties.items()}}


def _build_form_strategy_with_encoding(
    parameter: OpenApiBody,
    operation: OpenApiOperation,
    generation_config: GenerationConfig,
    generation_mode: GenerationMode,
    constants_value_source: ConstantsPool | None = None,
) -> st.SearchStrategy | None:
    """Strategy for form bodies whose encoding sets a `contentType`, wildcards like `image/*` included.

    `None` without a registered strategy or a comma-separated list of content types.
    """
    schema = resolve_bundled_root(as_object_schema(parameter.optimized_schema))
    # A schema composing its properties through `allOf` may leave `type` to its branches.
    if schema.get("type", "object") != "object":
        return None

    properties, _ = collect_object_properties(schema)
    if not properties:
        return None

    # Property name to a strategy of (content type, data strategy) pairs
    property_with_content_type_strategies: dict[str, st.SearchStrategy] = {}
    # Property name to its comma-separated content types that have no custom strategy
    property_content_type_selections: dict[str, list[str]] = {}

    for property_name in properties:
        content_types = parameter.get_property_content_types(property_name)
        if content_types:
            if generation_mode.is_negative and is_binary_format(properties[property_name]):
                continue
            strategies_for_types = []
            for ct in content_types:
                for media_type, strategy in iter_matching_media_type_strategies(ct):
                    # Keep each strategy with its content type to know which one was drawn
                    strategies_for_types.append((media_type, strategy))

            if strategies_for_types:
                property_with_content_type_strategies[property_name] = st.sampled_from(strategies_for_types)
            elif len(content_types) > 1:
                # No custom strategy: pick one of the content types at random
                property_content_type_selections[property_name] = content_types

    if not property_with_content_type_strategies and not property_content_type_selections:
        return None

    # Encoded properties take their values from the media type strategy; whether they are present, and every other
    # property and object-level keyword, still follows the schema.
    if generation_mode.is_positive:
        # The drawn values of encoded properties are discarded, but their subschemas keep them named: an empty
        # subschema is dropped as redundant, and an optional property is then never generated.
        base_schema = schema
    else:
        # A violation drawn inside an encoded property would be overwritten by the media type data.
        base_schema = _accept_any_value_for(
            schema, property_with_content_type_strategies, schema.get(BUNDLE_STORAGE_KEY)
        )
    validator_cls = operation.schema.adapter.jsonschema_validator_cls
    body_strategy = GENERATOR_MODE_TO_STRATEGY_FACTORY[generation_mode](
        base_schema,
        operation.label,
        ParameterLocation.BODY,
        parameter.media_type,
        generation_config,
        validator_cls,
        parameter.name_to_uri,
    )
    if constants_value_source is not None and generation_mode.is_positive:
        body_strategy = build_constants_overlay_strategy(
            body_strategy,
            source=constants_value_source,
            schema_properties={
                name: subschema
                for name, subschema in properties.items()
                if name not in property_with_content_type_strategies
            },
            validator_cls=validator_cls,
            location="body",
            generation_config=generation_config,
            container_schema=base_schema,
        )

    array_item_counts = parameter.form_array_item_counts

    @st.composite
    def build_body(draw: st.DrawFn) -> object:
        generated = draw(body_strategy)
        value = generated.value if isinstance(generated, GeneratedValue) else generated
        # Negative bodies may not be objects at all, and then there are no parts to encode.
        if not isinstance(value, dict):
            return generated
        body = dict(value)
        selected_content_types: dict[str, str] = {}
        for property_name, content_type_strategy in property_with_content_type_strategies.items():
            if property_name in body:
                content_type, strategy = draw(content_type_strategy)
                if property_name in array_item_counts:
                    # An array's media type describes its items, so each one is a separate draw.
                    current = body[property_name]
                    count = len(current) if isinstance(current, list) else array_item_counts[property_name]
                    body[property_name] = [draw(strategy) for _ in range(count)]
                else:
                    body[property_name] = draw(strategy)
                selected_content_types[property_name] = content_type
        # Properties with several content types but no registered strategy get one of those content types
        for property_name, content_type_list in property_content_type_selections.items():
            selected_content_types[property_name] = draw(st.sampled_from(content_type_list))
        result = FormBodyWithContentTypes(body=body, content_types=selected_content_types)
        if isinstance(generated, GeneratedValue):
            return generated.map_value(lambda _: result)
        return result

    return build_body()


def _get_body_strategy(
    parameter: OpenApiBody,
    media_type: str,
    operation: APIOperation,
    generation_config: GenerationConfig,
    draw: st.DrawFn,
    generation_mode: GenerationMode,
    feedback: FeedbackSources = NO_FEEDBACK,
    mix_examples: bool = True,
    paired: PairedEntries | None = None,
) -> st.SearchStrategy:
    if media_types.is_form(parameter.media_type):
        custom_strategy = _build_form_strategy_with_encoding(
            parameter,
            operation,
            generation_config,
            generation_mode,
            feedback.constants_value_source,
        )
        if custom_strategy is not None:
            return custom_strategy

    custom_strategy = find_media_type_strategy(media_type)
    if custom_strategy is not None:
        # Negative values like integers cannot be sent as raw binary bodies such as `application/x-tar`.
        return custom_strategy

    strategy = _get_body_value_strategy(
        parameter, media_type, operation, generation_config, generation_mode, feedback, mix_examples, paired
    )
    return _maybe_set_optional_body(strategy, parameter, operation, draw, feedback.error_feedback)


def _get_body_value_strategy(
    parameter: OpenApiBody,
    media_type: str,
    operation: APIOperation,
    generation_config: GenerationConfig,
    generation_mode: GenerationMode,
    feedback: FeedbackSources,
    mix_examples: bool,
    paired: PairedEntries | None,
) -> st.SearchStrategy:
    # A media type naming a file format gets a real file of that format in positive mode.
    file_sample = next(parameter.iter_file_samples(media_type), None)
    if file_sample is not None and generation_mode.is_positive:
        return st.just(Binary(file_sample[1]))
    return parameter.get_strategy(
        operation,
        generation_config,
        generation_mode,
        feedback=feedback,
        mix_examples=mix_examples,
        paired=paired,
    )


def get_parameters_value(
    value: dict[str, Any] | None,
    location: ParameterLocation,
    draw: st.DrawFn,
    operation: APIOperation,
    ctx: HookContext,
    hooks: HookDispatcher | None,
    generation_mode: GenerationMode,
    generation_config: GenerationConfig,
    feedback: FeedbackSources = NO_FEEDBACK,
    mix_examples: bool = True,
    exclude: frozenset[str] = frozenset(),
    paired: PairedEntries | None = None,
) -> GeneratedValue:
    """Generate the value for `location`, or only the parts an explicit `value` misses."""
    if value is None:
        strategy = get_parameters_strategy(
            operation,
            generation_mode,
            location,
            generation_config,
            exclude=exclude,
            feedback=feedback,
            mix_examples=mix_examples,
            paired=paired,
        )
        strategy = apply_hooks(operation, ctx, hooks, strategy, location, generation_mode)
        result = _draw(draw, strategy, operation)
        # Negative strategies return `GeneratedValue`, positive ones a plain value
        if isinstance(result, GeneratedValue):
            return result
        return GeneratedValue(value=result, meta=None)
    strategy = get_parameters_strategy(
        operation,
        generation_mode,
        location,
        generation_config,
        exclude=value.keys() | exclude,
        feedback=feedback,
        mix_examples=mix_examples,
        paired=paired,
    )
    strategy = apply_hooks(operation, ctx, hooks, strategy, location, generation_mode)
    new = _draw(draw, strategy, operation)
    if isinstance(new, GeneratedValue):
        meta = new.meta
        pool_draws = new.pool_draws
        semantic_draws = new.semantic_draws
        dictionary_draws = new.dictionary_draws
        constants_draws = new.constants_draws
        new = new.value
    else:
        meta = None
        pool_draws = ()
        semantic_draws = ()
        dictionary_draws = ()
        constants_draws = ()
    if new is not None:
        # Explicit values win over anything hooks put into the generated part
        copied = dict(value)
        copied.update((key, item) for key, item in new.items() if key not in value)
        return GeneratedValue(
            value=copied,
            meta=meta,
            pool_draws=pool_draws,
            semantic_draws=semantic_draws,
            dictionary_draws=dictionary_draws,
            constants_draws=constants_draws,
        )
    return GeneratedValue(
        value=value,
        meta=meta,
        pool_draws=pool_draws,
        semantic_draws=semantic_draws,
        dictionary_draws=dictionary_draws,
        constants_draws=constants_draws,
    )


@dataclass(slots=True)
class ValueContainer:
    """A generated or explicitly provided value."""

    value: Any
    location: str
    generator: GenerationMode | None
    meta: MutationMetadata | None
    pool_draws: tuple[PoolDraw, ...] = ()
    semantic_draws: tuple[SemanticDraw, ...] = ()
    dictionary_draws: tuple[DictionaryDraw, ...] = ()
    constants_draws: tuple[ConstantDraw, ...] = ()

    @property
    def is_generated(self) -> bool:
        return self.generator is not None and (self.location == "body" or self.value is not None)

    @property
    def mode(self) -> GenerationMode | None:
        """Mode of the drawn value: a negative strategy may still yield a valid, unmutated value."""
        if (
            self.generator == GenerationMode.NEGATIVE
            and self.meta is None
            and all(draw.matches_schema for draw in self.dictionary_draws)
        ):
            return GenerationMode.POSITIVE
        return self.generator


def _pin_content_type_header(
    operation: APIOperation, headers: dict[str, Any], explicit: dict[str, Any] | None, media_type: str
) -> dict[str, Any]:
    """Point a generated `Content-Type` header parameter at the body media type when its schema accepts it."""
    explicit_names = {name.lower() for name in explicit or ()}
    validator_cls = operation.schema.adapter.jsonschema_validator_cls
    for parameter in operation.headers:
        name = parameter.name
        if (
            name.lower() == "content-type"
            and name in headers
            and "content-type" not in explicit_names
            and parameter.accepts(media_type, validator_cls)
        ):
            return {**headers, name: media_type}
    return headers


def any_negated_values(values: list[ValueContainer]) -> bool:
    return any(value.generator == GenerationMode.NEGATIVE for value in values if value.is_generated)


# Percent-encoded backslash, control characters and DEL, which strict URL decoders reject before routing.
# After `quote_all`, every match stands for a raw unsafe byte.
_UNSAFE_PATH_PERCENT = re.compile(r"%(?:5[Cc]|[01][0-9A-Fa-f]|7[Ff])")


def _strip_path_decoder_unsafe(value: dict[str, Any]) -> dict[str, Any]:
    for key, raw in value.items():
        if isinstance(raw, str):
            value[key] = _UNSAFE_PATH_PERCENT.sub("_", raw)
    return value


def generate_parameter(
    location: ParameterLocation,
    explicit: dict[str, Any] | None,
    operation: APIOperation,
    draw: st.DrawFn,
    ctx: HookContext,
    hooks: HookDispatcher | None,
    generator: GenerationMode,
    generation_config: GenerationConfig,
    feedback: FeedbackSources = NO_FEEDBACK,
    mix_examples: bool = True,
    exclude: frozenset[str] = frozenset(),
    paired: PairedEntries | None = None,
) -> ValueContainer:
    """Generate a parameter value, in positive mode when the location cannot be negated."""
    if generator.is_negative and (
        (location == ParameterLocation.PATH and not can_negate_path_parameters(operation))
        or (location.is_in_header and not can_negate_headers(operation, location))
    ):
        # Nothing here can be negated
        generator = GenerationMode.POSITIVE
    generated = get_parameters_value(
        explicit,
        location,
        draw,
        operation,
        ctx,
        hooks,
        generator,
        generation_config,
        feedback=feedback,
        mix_examples=mix_examples,
        exclude=exclude,
        # Negative cases want values that break the schema, not pairs that belong together.
        paired=paired if generator.is_positive else None,
    )
    value = generated.value
    if value is not None and location == ParameterLocation.PATH:
        value = quote_all(value)
        if operation.schema._probe_state.path_decoder_strict:
            value = _strip_path_decoder_unsafe(value)

    used_generator: GenerationMode | None = generator
    # Generation skips explicit parts, so an unchanged value means nothing was generated, unless a mutation ran
    if value == explicit and generated.meta is None:
        used_generator = None
    return ValueContainer(
        value=value,
        location=location,
        generator=used_generator,
        meta=generated.meta,
        pool_draws=generated.pool_draws,
        semantic_draws=generated.semantic_draws,
        dictionary_draws=generated.dictionary_draws,
        constants_draws=generated.constants_draws,
    )


def _dictionary_pairs(operation: APIOperation, generation_config: GenerationConfig) -> list[PairedDictionaries]:
    schema = cast("OpenApiOperation", operation).schema
    pairs = schema.dictionary_pairs.get(operation.label)
    if pairs is None:
        pairs = pair_operation_dictionaries(
            operation,
            parameter_properties={
                location: cast(OpenApiParameterSet, operation.get_parameter_set(location)).schema["properties"]
                for location in CONCRETE_LOCATIONS
            },
            body_schemas=(cast(OpenApiBody, item).optimized_schema for item in operation.body.items),
            generation_config=generation_config,
            validator_cls=schema.adapter.jsonschema_validator_cls,
        )
        schema.dictionary_pairs[operation.label] = pairs
    return pairs


def _draw_negated_locations(
    draw: st.DrawFn,
    operation: APIOperation,
    generation_mode: GenerationMode,
    *,
    explicit: dict[ParameterLocation, dict[str, Any] | None],
    body_is_generated: bool,
    unnegated_locations: frozenset[ParameterLocation],
) -> set[ParameterLocation] | None:
    """Pick which negatable locations a negative case breaks; `None` leaves every location negative."""
    if not generation_mode.is_negative:
        return None
    candidates = []
    for location in (
        ParameterLocation.PATH,
        ParameterLocation.HEADER,
        ParameterLocation.COOKIE,
        ParameterLocation.QUERY,
    ):
        properties = cast(OpenApiParameterSet, operation.get_parameter_set(location)).schema["properties"]
        # Explicit values are sent as given, so a location they fully cover has nothing left to negate.
        # Only header names are case-insensitive.
        normalize_name = str.lower if location == ParameterLocation.HEADER else str
        given = {normalize_name(name) for name in explicit[location] or ()}
        if not properties or {normalize_name(name) for name in properties} <= given:
            continue
        if location == ParameterLocation.PATH and not can_negate_path_parameters(operation):
            continue
        if location.is_in_header and not can_negate_headers(operation, location):
            continue
        candidates.append(location)
    if body_is_generated and operation.body and any(item.is_negatable for item in operation.body.items):
        candidates.append(ParameterLocation.BODY)
    candidates = [location for location in candidates if location not in unnegated_locations]
    if not candidates:
        return None
    # Breaking every location at once lets the first check a server runs hide how it handles the others.
    negated = {location for location in candidates if draw(st.booleans())}
    return negated or {draw(st.sampled_from(candidates))}


def can_negate_path_parameters(operation: APIOperation) -> bool:
    parameters = cast(OpenApiParameterSet, operation.path_parameters).schema["properties"]
    if not parameters:
        return True
    # Path values are sent as strings, so type changes vanish and only constraint keywords can be negated.
    return any(
        has_negatable_target(
            parameter,
            location=ParameterLocation.PATH,
            allow_extra_parameters=operation.schema.config.generation.allow_extra_parameters,
        )
        for parameter in parameters.values()
    )


def can_negate_headers(operation: APIOperation, location: ParameterLocation) -> bool:
    container = cast(OpenApiParameterSet, operation.get_parameter_set(location))
    headers = container.schema["properties"]
    if not headers:
        return True
    required = container.schema.get("required", ())
    # Omitting a required header always violates it; an optional one is negatable only through a constraint
    # on its value, and any string passes a plain string schema.
    return any(name in required or not _is_plain_header(header) for name, header in headers.items())


_PLAIN_HEADERS = ({"type": "string"}, *({"type": "string", "format": f} for f in PLAIN_HEADER_FORMATS))
_NULL_SCHEMA = {"type": "null"}


def _is_plain_header(schema: JsonSchema) -> bool:
    """Whether the header accepts any string, ignoring annotations and a `null` alternative."""
    if not isinstance(schema, dict):
        return False
    keywords = {
        key: value
        for key, value in schema.items()
        if key not in ANNOTATION_KEYWORDS and key != "nullable" and not key.startswith("x-")
    }
    if len(keywords) == 1:
        branches = keywords.get("anyOf", keywords.get("oneOf"))
        if isinstance(branches, list):
            return all(branch == _NULL_SCHEMA or _is_plain_header(branch) for branch in branches)
    if isinstance(keywords.get("type"), list) and sorted(keywords["type"]) == ["null", "string"]:
        keywords["type"] = "string"
    return keywords in _PLAIN_HEADERS


def get_parameters_strategy(
    operation: APIOperation,
    generation_mode: GenerationMode,
    location: ParameterLocation,
    generation_config: GenerationConfig,
    exclude: Collection[str] = (),
    feedback: FeedbackSources = NO_FEEDBACK,
    mix_examples: bool = True,
    paired: PairedEntries | None = None,
) -> st.SearchStrategy:
    container = cast(OpenApiParameterSet, operation.get_parameter_set(location))
    # Direct list bool check skips ParameterSet.__len__ method dispatch.
    if container.items:
        return container.get_strategy(
            operation,
            generation_config,
            generation_mode,
            exclude,
            feedback=feedback,
            mix_examples=mix_examples,
            paired=paired,
        )
    # No parameters defined for this location
    return _NONE_STRATEGY


def jsonify_query_parameters(value: dict[str, Any], optional: frozenset[str]) -> dict[str, Any]:
    """Convert query values to JSON equivalents, leaving out optional ones without a value, as a query has no null."""
    return {
        key: jsonify_python_specific_types(item)
        for key, item in value.items()
        if item is not None or key not in optional
    }


def _custom_formats_cache_key(
    generation_config: GenerationConfig, mode: GenerationMode, *, is_xml: bool = False
) -> tuple[str | None, bool, str | None, GenerationMode, bool]:
    # Keyed by the settings the strategies depend on, so an updated or different config never reuses another's entry.
    return (
        generation_config.exclude_header_characters,
        generation_config.allow_x00,
        generation_config.codec,
        mode,
        is_xml,
    )


def _build_custom_formats(
    generation_config: GenerationConfig, mode: GenerationMode, *, is_xml: bool = False
) -> dict[str, st.SearchStrategy]:
    cache_key = _custom_formats_cache_key(generation_config, mode, is_xml=is_xml)
    cached = custom_formats_cache.get(cache_key)
    if cached is not MISSING:
        return cached
    custom_formats = _build_custom_formats_uncached(generation_config, mode, is_xml=is_xml)
    custom_formats_cache[cache_key] = custom_formats
    return custom_formats


def _build_custom_formats_uncached(
    generation_config: GenerationConfig, mode: GenerationMode, *, is_xml: bool
) -> dict[str, st.SearchStrategy]:
    custom_formats = {**get_default_format_strategies(), **STRING_FORMATS}
    header_values_kwargs: dict[str, Any] = {}
    if generation_config.exclude_header_characters is not None:
        header_values_kwargs["exclude_characters"] = generation_config.exclude_header_characters
        if not generation_config.allow_x00:
            header_values_kwargs["exclude_characters"] += "\x00"
    elif not generation_config.allow_x00:
        header_values_kwargs["exclude_characters"] = DEFAULT_HEADER_EXCLUDE_CHARACTERS + "\x00"
    if generation_config.codec not in (None, "utf-8"):
        # A non-default codec from the user wins
        header_values_kwargs["codec"] = generation_config.codec
        custom_formats[HEADER_FORMAT] = header_values(**header_values_kwargs)
    else:
        base_exclude = header_values_kwargs.get("exclude_characters", "")
        valid_exclude = "".join(sorted(set(base_exclude + INVALID_HEADER_CHARS)))

        if mode.is_positive:
            # Positive mode: RFC-valid headers only
            custom_formats[HEADER_FORMAT] = header_values(codec="ascii", exclude_characters=valid_exclude)
        else:
            # Negative mode: Occasionally allow invalid characters
            @st.composite
            def header_strategy(draw: st.DrawFn) -> str:
                random = draw(uniform_randoms())
                if random.random() < VALID_HEADER_PROBABILITY:
                    return draw(header_values(codec="ascii", exclude_characters=valid_exclude))
                return draw(header_values(**header_values_kwargs))

            custom_formats[HEADER_FORMAT] = header_strategy()
    # Bearer tokens follow the header character set in use, so positive ones stay ASCII.
    custom_formats["_bearer_auth"] = custom_formats[HEADER_FORMAT].map("Bearer {}".format)
    custom_formats.update(get_header_format_strategies(mode, custom_formats[HEADER_FORMAT]))
    # Pinned to the character set in use, since this map goes to callers that cannot pass one.
    alphabet = alphabet_for(None, generation_config, is_xml=is_xml).as_strategy()
    for name, make_strategy in get_alphabet_format_strategies().items():
        custom_formats[name] = make_strategy(alphabet)
    return custom_formats


# Don't descend: these hold literal data or negate, where snapping corrupts the value or weakens the negation.
_NO_SNAP_KEYWORDS = frozenset({"const", "default", "enum", "example", "examples", "if", "not"})
# Keywords whose value maps names to subschemas; descend into the values, never the keys.
_SCHEMA_MAP_KEYWORDS = frozenset(
    {"properties", "patternProperties", "dependentSchemas", "dependencies", "$defs", "definitions"}
)


def snap_float32_bounds(schema: object) -> None:
    """Pin exclusive `format: float` bounds throughout `schema` to float32-representable values, in place."""
    if not isinstance(schema, dict):
        return
    _snap_float32_node(schema)
    for key, value in schema.items():
        if key in _NO_SNAP_KEYWORDS:
            continue
        if key in _SCHEMA_MAP_KEYWORDS and isinstance(value, dict):
            for subschema in value.values():
                snap_float32_bounds(subschema)
        elif isinstance(value, list):
            for item in value:
                snap_float32_bounds(item)
        elif isinstance(value, dict):
            snap_float32_bounds(value)


def _snap_float32_node(schema: dict[str, Any]) -> None:
    # `format: float` is single precision; pin exclusive bounds so narrowed values can't collapse past them.
    if schema.get("format") != "float":
        return
    # Skip integer-only schemas; a number (or number union) still has a float branch to snap.
    if schema.get("type") is not None and not declares_type(schema, "number"):
        return
    if "exclusiveMinimum" not in schema and "exclusiveMaximum" not in schema:
        return
    exclusive_minimum = schema.get("exclusiveMinimum")
    exclusive_maximum = schema.get("exclusiveMaximum")
    # A present exclusive bound that isn't bool/numeric is an invalid schema; leave it for the validator to reject.
    if "exclusiveMinimum" in schema and not _is_resolvable_bound(exclusive_minimum):
        return
    if "exclusiveMaximum" in schema and not _is_resolvable_bound(exclusive_maximum):
        return
    minimum, maximum = resolve_inclusive_bounds(
        schema, step=lambda value, going_up: next_float32(value, going_up=going_up)
    )
    if bounds_are_unsatisfiable(minimum, maximum):
        _drop_empty_float_branch(schema)
        return
    declared_minimum = schema.get("minimum")
    declared_maximum = schema.get("maximum")
    if _is_resolvable_bound(exclusive_minimum):
        if is_numeric_bound(minimum):
            # A separate inclusive `minimum` may be tighter than the stepped exclusive bound; keep the stricter one.
            schema["minimum"] = max(minimum, declared_minimum) if is_numeric_bound(declared_minimum) else minimum
        schema.pop("exclusiveMinimum", None)
    if _is_resolvable_bound(exclusive_maximum):
        if is_numeric_bound(maximum):
            schema["maximum"] = min(maximum, declared_maximum) if is_numeric_bound(declared_maximum) else maximum
        schema.pop("exclusiveMaximum", None)


def _is_resolvable_bound(value: object) -> bool:
    return isinstance(value, bool) or is_numeric_bound(value)


def _drop_empty_float_branch(schema: dict[str, Any]) -> None:
    # No finite float32 lies past the bound, so the `number` branch is empty; other type branches stay valid.
    declared = schema.get("type")
    if declared is None:
        # No declared type: pin the surviving non-numeric types so sibling constraints keep applying.
        schema["type"] = ["null", "boolean", "string", "array", "object"]
        schema.pop("format", None)
        return
    survivors = [kind for kind in (declared if isinstance(declared, list) else [declared]) if kind != "number"]
    if survivors:
        schema["type"] = survivors if len(survivors) > 1 else survivors[0]
        schema.pop("format", None)
    else:
        schema.clear()
        schema["not"] = {}


def _schema_has_float_format(node: object) -> bool:
    # Escaping keeps the marker from matching inside a string value, so this finds the same dicts as a walk.
    try:
        # Any object is accepted; one that is not JSON raises.
        return '"format":"float"' in jsonschema_rs.canonical.json.to_string(node)
    except (TypeError, ValueError):
        # Generation reports such a schema as invalid, so there is nothing to snap.
        return False


def snapped_float32_clone(schema: JsonSchema) -> JsonSchema:
    """Return a float32-snapped deep clone of `schema`, or `schema` unchanged when it has no `format: float` to snap."""
    if not _schema_has_float_format(schema):
        return schema
    clone = deepclone(schema)
    snap_float32_bounds(clone)
    return clone


def make_positive_strategy(
    schema: JsonSchema,
    operation_name: str,
    location: ParameterLocation,
    media_type: str | None,
    generation_config: GenerationConfig,
    validator_cls: type[jsonschema_rs.Validator],
    name_to_uri: dict[str, str] | None = None,
    validation_schema: JsonSchema | None = None,
    target_descriptors: tuple | None = None,
    parameters: Sequence[OpenApiParameter] = (),
) -> st.SearchStrategy:
    """Strategy for generating values that fit the schema."""
    schema = snapped_float32_clone(schema)
    return _canonical_strategy(schema, generation_config, validator_cls, location=location, media_type=media_type)


def _canonical_strategy(
    schema: JsonSchema,
    generation_config: GenerationConfig,
    validator_cls: type[jsonschema_rs.Validator],
    *,
    location: ParameterLocation | None = None,
    media_type: str | None = None,
) -> st.SearchStrategy[JsonValue]:
    """Strategy for a fully modeled document; raises `UnsupportedSchema` when the schema is not one."""
    # Header rules are about characters, so they become the alphabet; length and pattern keywords keep working.
    is_xml = media_types.is_xml_lenient(media_type)
    alphabet = alphabet_for(location, generation_config, is_xml=is_xml)
    if media_types.is_multipart(media_type):
        # Part names are quoted strings where servers disagree on whether `\` escapes, so no encoding of it survives.
        alphabet = replace(alphabet, exclude_name_characters="\\")
    if location is not None and location.is_in_header:
        formats = _build_header_formats(generation_config, GenerationMode.POSITIVE)
    else:
        formats = _build_custom_formats(generation_config, GenerationMode.POSITIVE, is_xml=is_xml)
    return build(
        schema,
        draft=CANONICALIZE_DRAFT_BY_VALIDATOR[validator_cls],
        formats=formats,
        format_lengths=format_lengths_for(formats),
        alphabet=alphabet,
        # Every other carrier renders the value as text, where `2.0` is a different string than `2`.
        whole_floats=generation_config.allow_whole_floats and media_types.is_json_lenient(media_type),
    )


def _build_header_formats(generation_config: GenerationConfig, mode: GenerationMode) -> dict[str, st.SearchStrategy]:
    """Header format generators without the plain header-value one, which no length or pattern keyword could limit."""
    cache_key = (*_custom_formats_cache_key(generation_config, mode), "header")
    cached = custom_formats_cache.get(cache_key)
    if cached is not MISSING:
        return cached
    formats = {
        name: strategy
        for name, strategy in _build_custom_formats(generation_config, mode).items()
        if name != HEADER_FORMAT
    }
    custom_formats_cache[cache_key] = formats
    return formats


def _can_skip_header_filter(schema: dict[str, Any]) -> bool:
    # All headers should have a known format key in order to avoid the header filter.
    # A header schema written as a boolean has no format, and matches either every value or none.
    return all(
        isinstance(sub_schema, dict) and sub_schema.get("format") in PLAIN_HEADER_FORMATS
        for sub_schema in schema.get("properties", {}).values()
    )


def make_negative_strategy(
    schema: JsonSchema,
    operation_name: str,
    location: ParameterLocation,
    media_type: str | None,
    generation_config: GenerationConfig,
    validator_cls: type[jsonschema_rs.Validator],
    name_to_uri: dict[str, str] | None = None,
    validation_schema: JsonSchema | None = None,
    target_descriptors: tuple | None = None,
    parameters: Sequence[OpenApiParameter] = (),
) -> st.SearchStrategy:
    custom_formats = _build_custom_formats(
        generation_config, GenerationMode.NEGATIVE, is_xml=media_types.is_xml_lenient(media_type)
    )
    return st.deferred(
        lambda: negative_schema(
            schema,
            operation_name=operation_name,
            location=location,
            media_type=media_type,
            custom_formats=custom_formats,
            generation_config=generation_config,
            validator_cls=validator_cls,
            validation_schema=validation_schema,
            name_to_uri=name_to_uri,
            target_descriptors=target_descriptors,
            parameters=parameters,
        )
    )


GENERATOR_MODE_TO_STRATEGY_FACTORY = {
    GenerationMode.POSITIVE: make_positive_strategy,
    GenerationMode.NEGATIVE: make_negative_strategy,
}


def apply_hooks(
    operation: APIOperation,
    ctx: HookContext,
    hooks: HookDispatcher | None,
    strategy: st.SearchStrategy,
    location: ParameterLocation,
    generation_mode: GenerationMode,
) -> st.SearchStrategy:
    """Apply hooks for `location`; user hooks see plain values even when negative strategies wrap them."""
    return apply_to_all_dispatchers(
        operation,
        ctx,
        hooks,
        strategy,
        location.container_name,
        generation_mode=generation_mode,
        before_generate_wrapper=wrap_before_generate_hook_for_generated_value,
        filter_wrapper=wrap_filter_hook_for_generated_value,
        map_wrapper=wrap_map_hook_for_generated_value,
        flatmap_wrapper=wrap_flatmap_hook_for_generated_value,
    )

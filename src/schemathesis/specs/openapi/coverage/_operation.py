"""Operation-level coverage.

Enumerate cases for an OpenAPI operation by combining parameter, header, body, and
response coverage into concrete `Case` instances.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass, replace
from enum import Enum, auto
from itertools import chain
from typing import TYPE_CHECKING, Any, TypeGuard, cast

import jsonschema_rs
from requests.structures import CaseInsensitiveDict

from schemathesis.core import NOT_SET, NotSet, media_types
from schemathesis.core.errors import InvalidSchema, MalformedMediaType
from schemathesis.core.jsonschema import (
    BUNDLE_STORAGE_KEY,
    make_validator,
    resolve_bundled_ref,
    schema_with_bundle,
)
from schemathesis.core.jsonschema.patterns import update_quantifier
from schemathesis.core.jsonschema.types import JsonSchemaObject, as_object_schema
from schemathesis.core.media_types import (
    iter_matching_media_type_strategies,
)
from schemathesis.core.parameters import (
    CONTAINER_TO_LOCATION,
    LOCATION_TO_CONTAINER,
    NAMED_PARAMETER_LOCATIONS,
    ParameterLocation,
)
from schemathesis.core.timing import Instant
from schemathesis.core.transforms import UNRESOLVABLE, deepclone, is_array_index, resolve_path, split_body_key
from schemathesis.core.validation import contains_lone_surrogate, has_surrounding_whitespace
from schemathesis.generation import GenerationMode
from schemathesis.generation.case import Case
from schemathesis.generation.coverage import GenerationSession
from schemathesis.generation.dictionaries import leading_dictionary_values
from schemathesis.generation.hypothesis import examples
from schemathesis.generation.hypothesis._response_matching import find_matching_in_responses
from schemathesis.generation.jsonschema.builder import unreadable_schema_error
from schemathesis.generation.meta import (
    CaseMetadata,
    ComponentInfo,
    CoverageScenario,
    GenerationInfo,
    PhaseInfo,
)
from schemathesis.resources import PoolPick
from schemathesis.specs.openapi._hypothesis import _build_custom_formats, _dictionary_pairs
from schemathesis.specs.openapi.adapter.content_types import produces_v2
from schemathesis.specs.openapi.adapter.parameters import (
    OpenApiParameterSet,
    cookie_encoder,
    filter_schema_valid_examples,
    listed_path_values,
)
from schemathesis.specs.openapi.coverage._schema import (
    CoverageContext,
    CoverageValue,
    HashSet,
    _to_hashable_key_with_json_parts,
    cover_schema_iter,
    drop_negatives_any_draft_accepts,
)
from schemathesis.specs.openapi.coverage._wire import stringify_items, stringify_value
from schemathesis.specs.openapi.error_feedback import apply_adjustments
from schemathesis.specs.openapi.formats import alphabet_for
from schemathesis.specs.openapi.sent_parameters import sent_parameter_reads_as_valid
from schemathesis.specs.openapi.serialization import inner_array_separator
from schemathesis.specs.openapi.utils import array_separator, declared_methods, parameter_types
from schemathesis.transport.prepare import prepare_path
from schemathesis.transport.serialization import Binary, quote_generated

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    from schemathesis.config import GenerationConfig
    from schemathesis.core.error_feedback import ErrorFeedbackStore
    from schemathesis.core.parameters import ContainerName
    from schemathesis.core.transport import HttpMethod, LowercaseHttpMethod
    from schemathesis.resources import PoolDraw, ResourcePool
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.openapi.adapter.parameters import OpenApiBody, OpenApiParameter
    from schemathesis.specs.openapi.schemas import OpenApiOperation

# Case keyword arguments that describe the request body.
BODY_KEYS = ("body", "media_type", "multipart_content_types")


def _is_content_type_header(location: ParameterLocation, name: str) -> bool:
    return location == ParameterLocation.HEADER and name.lower() == "content-type"


def _without_header(headers: dict[str, Any], header: str) -> dict[str, Any]:
    """`headers` without `header`, given in lowercase."""
    return {name: value for name, value in headers.items() if name.lower() != header}


def _without_body(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in kwargs.items() if key not in BODY_KEYS}


def _set_multipart_content_types(kwargs: dict[str, Any], content_types: dict[str, str] | None) -> None:
    if content_types:
        kwargs["multipart_content_types"] = content_types
    else:
        kwargs.pop("multipart_content_types", None)


class Template:
    __slots__ = (
        "_components",
        "_content_type_header",
        "_encode_cookies",
        "_header_array_levels",
        "_json_encoded",
        "_listed_path_values",
        "_optional_query",
        "_parameter_modes",
        "_serializers",
        "_template",
        "body_is_fallback_negative",
        "cookie_entries",
        "has_generated_required_body",
        "has_required_body",
        "fill_time",
        "has_unsatisfiable_required_parameter",
    )

    def __init__(
        self,
        serializers: dict[str, Callable],
        optional_query: frozenset[str],
        json_encoded: frozenset[tuple[str, str]],
        encode_cookies: Callable[..., dict[str, Any]],
        listed_path_values: dict[str, frozenset[str]],
        header_array_levels: dict[str, int],
    ) -> None:
        self._components: dict[ParameterLocation, ComponentInfo] = {}
        self._parameter_modes: dict[ParameterLocation, dict[str, GenerationMode]] = {}
        self._template: dict[str, Any] = {}
        self._serializers = serializers
        self._optional_query = optional_query
        self._json_encoded = json_encoded
        self._encode_cookies = encode_cookies
        # Dictionary entries bound to cookies, sent as written.
        self.cookie_entries: list[str] = []
        self._listed_path_values = listed_path_values
        # Nesting levels of Swagger 2.0 header arrays, which are joined by their `collectionFormat`.
        self._header_array_levels = header_array_levels
        # Declared `Content-Type` header name and the body media types its schema accepts.
        self._content_type_header: tuple[str, frozenset[str]] | None = None
        # A required body that never produced a value, or a required parameter without a positive
        # value, leaves no valid positive request; a fallback-negative body forbids stacking a
        # second negative on top.
        self.has_required_body = False
        self.has_generated_required_body = False
        self.body_is_fallback_negative = False
        self.has_unsatisfiable_required_parameter = False
        self.fill_time = 0.0

    @property
    def lacks_valid_required_body(self) -> bool:
        return self.body_is_fallback_negative or (self.has_required_body and not self.has_generated_required_body)

    def can_emit(self, mode: GenerationMode) -> bool:
        if mode == GenerationMode.POSITIVE:
            return not (self.lacks_valid_required_body or self.has_unsatisfiable_required_parameter)
        return not self.body_is_fallback_negative

    def __contains__(self, key: str) -> bool:
        return key in self._template

    def __getitem__(self, key: str) -> dict:
        return self._template[key]

    def get(self, key: str, default: Any = None) -> dict:
        return self._template.get(key, default)

    def add_parameter(self, location: ParameterLocation, name: str, value: CoverageValue) -> None:
        container = self._template.setdefault(location.container_name, {})
        container[name] = value.value
        self._parameter_modes.setdefault(location, {})[name] = value.generation_mode
        self._components[location] = ComponentInfo(mode=self._mode_for(location, container))

    def _mode_for(self, location: ParameterLocation, container: dict[str, Any]) -> GenerationMode:
        """The mode of a location, given the values its container currently holds."""
        modes = self._parameter_modes.get(location, {})
        if any(modes.get(name) == GenerationMode.NEGATIVE for name in container):
            return GenerationMode.NEGATIVE
        return GenerationMode.POSITIVE

    def pin_content_type(self, name: str, allowed_media_types: frozenset[str]) -> None:
        self._content_type_header = (name, allowed_media_types)

    def _headers_for(self, media_type: str) -> dict[str, Any] | None:
        """Headers whose pinned `Content-Type` is `media_type`, or `None` when they stay as they are."""
        if self._content_type_header is None:
            return None
        name, allowed_media_types = self._content_type_header
        headers = self._template.get("headers")
        if media_type not in allowed_media_types or not isinstance(headers, dict) or name not in headers:
            return None
        return {**headers, name: media_type}

    def set_body(
        self, body: CoverageValue, media_type: str, multipart_content_types: dict[str, str] | None = None
    ) -> None:
        self._template["body"] = body.value
        self._template["media_type"] = media_type
        _set_multipart_content_types(self._template, multipart_content_types)
        self._components[ParameterLocation.BODY] = ComponentInfo(mode=body.generation_mode)
        headers = self._headers_for(media_type)
        if headers is not None:
            self._template["headers"] = headers

    def _header_text_or_items(self, name: str, value: object) -> object:
        """A header value as text, or as text items for the serializer to join."""
        levels = self._header_array_levels.get(name)
        if levels is not None and isinstance(value, list):
            items = stringify_items(value, "headers", levels)
            # HTTP clients reject headers that start with whitespace, e.g. blank items joined by spaces.
            if not has_surrounding_whitespace(self._serializers["headers"]({name: items})[name]):
                return items
        return stringify_value(value, "headers")

    def _serialize(self, kwargs: dict[str, Any], components: dict[ParameterLocation, ComponentInfo]) -> dict[str, Any]:
        output = {}
        for container_name, value in kwargs.items():
            serializer = self._serializers.get(container_name)
            if container_name == "cookies" and isinstance(value, dict):
                value = self._encode_cookies(value, entries=self.cookie_entries)
            if container_name in ("headers", "cookies") and isinstance(value, dict):
                # A JSON-encoded parameter keeps its nested types until the serializer writes it as JSON text.
                value = {
                    name: item
                    if (container_name, name) in self._json_encoded
                    else self._header_text_or_items(name, item)
                    if container_name == "headers"
                    else stringify_value(item, container_name)
                    for name, item in value.items()
                }
            if serializer is not None:
                # Shallow-copy dict containers before serializing to avoid mutating
                # self._template through shared references in shallow-copy kwargs
                value = serializer(dict(value))
            if container_name == "query" and isinstance(value, dict):
                query_component = components.get(ParameterLocation.QUERY)
                if query_component is None or query_component.mode == GenerationMode.POSITIVE:
                    omittable = self._optional_query
                else:
                    # A negative case still keeps the template's positive `null` for parameters it does not target.
                    template_query = self._template.get("query", {})
                    query_modes = self._parameter_modes.get(ParameterLocation.QUERY, {})
                    omittable = frozenset(
                        name
                        for name in self._optional_query
                        if name in template_query
                        and template_query[name] is None
                        and query_modes.get(name) == GenerationMode.POSITIVE
                    )
                # Query strings have no rendering for a JSON null; leaving an optional parameter out is what
                # "no value" means there. Negative data keeps `null`, since sending it is the point of the case.
                value = {name: item for name, item in value.items() if item is not None or name not in omittable}
                value = stringify_value(value, container_name)
            if container_name == "path_parameters" and isinstance(value, dict):
                # dict() copy prevents quoting from mutating self._template
                value = stringify_value(quote_generated(dict(value), self._listed_path_values), container_name)
            output[container_name] = value
        return output

    def unmodified(self) -> TemplateValue:
        raw = deepclone(self._template)
        components = self._components.copy()
        kwargs = self._serialize(raw, components)
        return TemplateValue(kwargs=kwargs, raw=raw, components=components)

    def with_body(
        self, *, media_type: str, value: CoverageValue, multipart_content_types: dict[str, str] | None = None
    ) -> TemplateValue:
        raw = {**self._template, "media_type": media_type, "body": value.value}
        _set_multipart_content_types(raw, multipart_content_types)
        headers = self._headers_for(media_type)
        if headers is not None:
            raw["headers"] = headers
        components = {**self._components, ParameterLocation.BODY: ComponentInfo(mode=value.generation_mode)}
        kwargs = self._serialize(raw, components)
        return TemplateValue(kwargs=kwargs, raw=raw, components=components)

    def without_body(self) -> TemplateValue:
        # A `Content-Type` describing a body that is not there is a different oddity than sending no body at all.
        raw = _without_body(self._template)
        components = {**self._components, ParameterLocation.BODY: ComponentInfo(mode=GenerationMode.NEGATIVE)}
        headers = raw.get("headers")
        if isinstance(headers, dict):
            headers = _without_header(headers, "content-type")
            raw["headers"] = headers
            components[ParameterLocation.HEADER] = ComponentInfo(mode=self._mode_for(ParameterLocation.HEADER, headers))
        kwargs = self._serialize(raw, components)
        return TemplateValue(kwargs=kwargs, raw=raw, components=components)

    def with_parameter(self, *, location: ParameterLocation, name: str, value: CoverageValue) -> TemplateValue:
        container = self._template.get(location.container_name, {})
        return self.with_location(
            location=location,
            value={**container, name: value.value},
            generation_mode=value.generation_mode,
        )

    def with_location(
        self, *, location: ParameterLocation, value: Any, generation_mode: GenerationMode
    ) -> TemplateValue:
        raw = {**self._template, location.container_name: value}
        components = {**self._components, location: ComponentInfo(mode=generation_mode)}
        kwargs = self._serialize(raw, components)
        return TemplateValue(kwargs=kwargs, raw=raw, components=components)


@dataclass(slots=True)
class TemplateValue:
    kwargs: dict[str, Any]
    raw: dict[str, Any]
    components: dict[ParameterLocation, ComponentInfo]

    def without_body(self) -> TemplateValue:
        """The same request with no body sent; `components` still describe the body the template holds."""
        return replace(self, kwargs=_without_body(self.kwargs), raw=_without_body(self.raw))


class Dedup(Enum):
    # Keyed by the request either mode already sent.
    REQUEST = auto()
    # Keyed only by requests the negative stream sent; positives never block it.
    NEGATIVE_SET = auto()
    # Same rules, but keyed by the built case's wire form, where header names
    # differing only in casing collapse into one header.
    WIRE_REQUEST = auto()
    WIRE_NEGATIVE_SET = auto()


def _dedup_key_and_hashes(
    kwargs: dict[str, Any], body_canonical: str | None = None
) -> tuple[dict[str, Any], tuple, dict[ParameterLocation, int]]:
    request = _dedup_key(kwargs)
    key, hashes = _to_hashable_key_with_json_parts(
        request, {"body": body_canonical} if body_canonical is not None else None
    )
    initial_hashes = {
        location: hashes[name]
        for name, location in CONTAINER_TO_LOCATION.items()
        if name != "headers" and name in hashes and request.get(name) == kwargs.get(name)
    }
    return request, key, initial_hashes


@dataclass(slots=True)
class CaseEmitter:
    """Builds and deduplicates the cases one operation's coverage run emits."""

    operation: APIOperation
    pool_pick: PoolPick
    seen_positive: HashSet
    seen_negative: HashSet

    def is_new_request(
        self, kwargs: dict[str, Any], mode: GenerationMode, body_canonical: str | None = None
    ) -> tuple[bool, dict[ParameterLocation, int]]:
        # Repeating a request already sent tests nothing, whichever mode sent it first.
        request, key, initial_hashes = _dedup_key_and_hashes(kwargs, body_canonical)
        if mode == GenerationMode.POSITIVE:
            is_new = self.seen_positive.insert(request, key=key)
        else:
            is_new = self.seen_negative.insert_unless_in(self.seen_positive, request, key=key)
        return is_new, initial_hashes

    def _meta(
        self,
        *,
        generation: GenerationInfo,
        components: dict[ParameterLocation, ComponentInfo],
        phase: PhaseInfo,
        raw: dict[str, Any],
        initial_hashes: dict[ParameterLocation, int],
    ) -> CaseMetadata:
        # Typed parameter containers are kept so revalidation checks the schema level, not the wire form.
        raw_containers: dict[ParameterLocation, Any] = {
            location: value
            for name, value in raw.items()
            if (location := CONTAINER_TO_LOCATION.get(cast("ContainerName", name))) is not None
            and location in components
            and location != ParameterLocation.BODY
        }
        # Draws/misses narrowed to the slots this request actually contains, so the pool is not misattributed.
        meta = CaseMetadata(
            generation=generation,
            components=components,
            phase=phase,
            pool_draws=_filter_draws_for_case(raw, self.pool_pick),
            pool_misses=_filter_misses_for_case(raw, self.pool_pick.misses),
            raw_containers=raw_containers,
        )
        meta._initial_hashes.update(
            (location, hash_value) for location, hash_value in initial_hashes.items() if location in components
        )
        return meta

    def build(
        self,
        data: TemplateValue,
        *,
        mode: GenerationMode,
        elapsed: float,
        scenario: CoverageScenario,
        description: str,
        location: str | None = None,
        parameter: str | None = None,
        parameter_location: ParameterLocation | None = None,
        method: HttpMethod | None = None,
        initial_hashes: dict[ParameterLocation, int] | None = None,
    ) -> Case:
        extra: dict[str, Any] = {"method": method} if method is not None else {}
        kwargs = data.kwargs
        if "cookies" in kwargs:
            # Cases built from the same template must not see cookies that hooks or overrides set on each other.
            kwargs = {**kwargs, "cookies": dict(kwargs["cookies"])}
        return self.operation.Case(
            **kwargs,
            **extra,
            _meta=self._meta(
                generation=GenerationInfo(time=elapsed, mode=mode),
                components=data.components,
                phase=PhaseInfo.coverage(
                    scenario=scenario,
                    description=description,
                    location=location,
                    parameter=parameter,
                    parameter_location=parameter_location,
                ),
                raw=data.raw,
                initial_hashes={} if initial_hashes is None else initial_hashes,
            ),
        )

    def emit(
        self,
        data: TemplateValue,
        *,
        mode: GenerationMode,
        elapsed: float,
        scenario: CoverageScenario,
        description: str,
        location: str | None = None,
        parameter: str | None = None,
        parameter_location: ParameterLocation | None = None,
        dedup: Dedup = Dedup.REQUEST,
        body_canonical: str | None = None,
    ) -> Case | None:
        initial_hashes: dict[ParameterLocation, int] = {}
        if dedup is Dedup.REQUEST:
            is_new, initial_hashes = self.is_new_request(data.kwargs, mode, body_canonical)
            if not is_new:
                return None
        if dedup is Dedup.NEGATIVE_SET:
            request, key, initial_hashes = _dedup_key_and_hashes(data.kwargs)
            if not self.seen_negative.insert(request, key=key):
                return None
        case = self.build(
            data,
            mode=mode,
            elapsed=elapsed,
            scenario=scenario,
            description=description,
            location=location,
            parameter=parameter,
            parameter_location=parameter_location,
            initial_hashes=initial_hashes,
        )
        if dedup is Dedup.WIRE_REQUEST:
            is_new, _ = self.is_new_request(_wire_kwargs(case), mode)
            if not is_new:
                return None
        if dedup is Dedup.WIRE_NEGATIVE_SET and not self.seen_negative.insert(_dedup_key(_wire_kwargs(case))):
            return None
        if (
            mode == GenerationMode.NEGATIVE
            and parameter is not None
            and parameter_location in NAMED_PARAMETER_LOCATIONS
            and self._parameter_reads_as_valid(data, parameter_location, parameter)
        ):
            return None
        return case

    def _parameter_reads_as_valid(self, data: TemplateValue, location: ParameterLocation, name: str) -> bool:
        """Whether a value generated to break a parameter's schema is valid once a server reads it from the request."""
        container = data.raw.get(location.container_name, {})
        parameter = self.operation.get_parameter_set(location).get(name)
        if parameter is None or name not in container:
            return False
        # A value the schema accepts breaks a limit learned from the API's responses, so its reading does not matter.
        return sent_parameter_reads_as_valid(
            parameter, data.kwargs[location.container_name]
        ) is True and not parameter.is_valid(container[name])


def _case_to_kwargs(case: Case) -> dict:
    kwargs = {}
    for container_name in LOCATION_TO_CONTAINER.values():
        value = getattr(case, container_name)
        if isinstance(value, CaseInsensitiveDict) and value:
            kwargs[container_name] = dict(value)
        elif value and value is not NOT_SET:
            kwargs[container_name] = value
    return kwargs


def _wire_kwargs(case: Case) -> dict[str, Any]:
    # Keyed like the template, so a case that sends the same request as a body or parameter case is caught.
    kwargs = _case_to_kwargs(case)
    if case.body is not NOT_SET:
        kwargs["body"] = case.body
        kwargs["media_type"] = case.media_type
        _set_multipart_content_types(kwargs, case.multipart_content_types)
    return kwargs


def _put_back(
    first: CoverageValue, rest: Generator[CoverageValue, None, None] | None = None
) -> Generator[CoverageValue, None, None]:
    """Hand a value back to the front of the generator it came off."""
    yield first
    if rest is not None:
        yield from rest


def _dedup_key(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Key cases by the request they send, not by the value that produced it."""
    query = kwargs.get("query")
    if not isinstance(query, dict):
        return kwargs
    normalized = {}
    for key, value in query.items():
        if type(value) is list:
            # An empty list sends nothing; a one-item list sends what the bare value would.
            if not value:
                continue
            if len(value) == 1:
                value = value[0]
        normalized[key] = value
    if not normalized:
        # An empty query sends the same request as no query at all.
        return {key: value for key, value in kwargs.items() if key != "query"}
    return {**kwargs, "query": normalized}


_DECLARED_VALUE_KEYS = frozenset({"example", "examples", "default", "enum", "const"})


def _is_pool_eligible(schema: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(schema, dict) and not (_DECLARED_VALUE_KEYS & schema.keys())


def _with_captured_value_first(
    schema: dict[str, Any], value: object, validator_cls: type[jsonschema_rs.Validator]
) -> dict[str, Any]:
    """Lead with a value the API returned earlier; declared values stay as their own cases."""
    if _is_pool_eligible(schema):
        return {**schema, "examples": [value]}
    # Declared values are often placeholders the API does not know, so only the constraints decide.
    constraints = {key: item for key, item in schema.items() if key not in ("example", "examples", "default")}
    if not make_validator(constraints, validator_cls).is_valid(value):
        return schema
    if "enum" in schema:
        return {**schema, "enum": [value, *(member for member in schema["enum"] if member != value)]}
    declared = [*schema.get("examples", []), *([schema["example"]] if "example" in schema else [])]
    updated = {key: item for key, item in schema.items() if key != "example"}
    updated["examples"] = [value, *(item for item in declared if item != value)]
    return updated


def _with_body_pool_values(
    schema: dict[str, Any], provided_values: dict[tuple[ParameterLocation, str], Any], validator_cls: type
) -> dict[str, Any]:
    """Lead body fields the pool can fill with captured values, through objects, array items and `$ref`."""
    bundled = schema.get(BUNDLE_STORAGE_KEY)
    # Shallower fields first, so a captured whole object wins over captured fields inside it.
    fields = sorted(
        ((name, value) for (location, name), value in provided_values.items() if location == ParameterLocation.BODY),
        key=lambda item: item[0].count("/"),
    )
    filled: set[str] = set()
    updated = schema
    for name, value in fields:
        path = split_body_key(name)
        if path[0] in filled:
            continue
        candidate = _with_leaf_example(updated, path, value, bundled, schema, validator_cls)
        if candidate is not None:
            updated = candidate
            if len(path) == 1:
                filled.add(name)
    return updated


def _with_leaf_example(
    node: dict[str, Any],
    path: list[str],
    value: object,
    bundled: object,
    body_schema: dict[str, Any],
    validator_cls: type,
) -> dict[str, Any] | None:
    """Copy of `node` whose schema at `path` lists `value` as its example; None when `path` can't take it."""
    resolved = _inline_ref(node, bundled)
    if resolved is None:
        return None
    step, *rest = path
    properties = resolved.get("properties")
    if not isinstance(properties, dict):
        properties = {}
    # A digit segment is an array index only when the node has no property of that name.
    is_property = step in properties
    if is_property:
        child = properties[step]
    elif is_array_index(step):
        # Every array item shares the `items` schema, so the value reaches each generated item.
        child = resolved.get("items")
    else:
        child = None
    if not isinstance(child, dict):
        return None
    if rest:
        replacement = _with_leaf_example(child, rest, value, bundled, body_schema, validator_cls)
        if replacement is None:
            return None
    else:
        if not _is_pool_eligible(child):
            return None
        if not make_validator(schema_with_bundle(child, body_schema), validator_cls).is_valid(value):
            return None
        replacement = {**child, "examples": [value]}
    if is_property:
        return {**resolved, "properties": {**properties, step: replacement}}
    return {**resolved, "items": replacement}


def _inline_ref(node: dict[str, Any], bundled: object) -> dict[str, Any] | None:
    """`node` with its bundled `$ref` target inlined; None when sibling keywords would clash with the target."""
    target = resolve_bundled_ref(node, bundled)
    if target is node:
        return node
    siblings = {key: item for key, item in node.items() if key != "$ref"}
    if siblings.keys() & target.keys():
        return None
    return {**siblings, **target}


def _generate_coverage_values_from_custom_strategy(
    media_type: str,
) -> Generator[tuple[str, CoverageValue], None, None]:
    """Generate coverage values from a custom media type strategy."""
    for resolved_media_type, strategy in iter_matching_media_type_strategies(media_type):
        value: str | bytes = examples.generate_one(strategy)
        yield (
            resolved_media_type,
            CoverageValue.with_positive(
                value=value,
                scenario=CoverageScenario.EXAMPLE_VALUE,
                description=f"Custom media type: {resolved_media_type}",
            ),
        )


def _custom_body_values(
    run: CoverageRun, body: OpenApiBody
) -> Generator[tuple[str, dict[str, str] | None, CoverageValue], None, None]:
    """Values from strategies the user registered or file samples, with the content type of each multipart part."""
    multipart = _generate_multipart_body_from_custom_strategies(run, body)
    if multipart is None:
        for media_type, value in _generate_raw_body_coverage_values(body):
            yield media_type, None, value
        return
    multipart_body, part_content_types = multipart
    yield (
        body.media_type,
        part_content_types,
        CoverageValue.with_positive(
            value=multipart_body,
            scenario=CoverageScenario.EXAMPLE_VALUE,
            description="Multipart body with custom encoding",
        ),
    )


def _generate_raw_body_coverage_values(body: OpenApiBody) -> Generator[tuple[str, CoverageValue], None, None]:
    """Values from a custom media type strategy, or a file sample when the media type is a file format."""
    values = _generate_coverage_values_from_custom_strategy(body.media_type)
    first = next(values, None)
    if first is not None:
        yield first
        yield from values
        return
    for media_type, sample in body.iter_file_samples(body.media_type):
        yield (
            media_type,
            CoverageValue.with_positive(
                value=Binary(sample),
                scenario=CoverageScenario.EXAMPLE_VALUE,
                description=f"File sample: {media_type}",
            ),
        )


def _generate_multipart_body_from_custom_strategies(
    run: CoverageRun, body: OpenApiBody
) -> tuple[dict[str, Any], dict[str, str]] | None:
    """Generate a body dict for multipart forms using custom encoding strategies, with each part's content type.

    Returns None if the body doesn't have custom encoding strategies or isn't a form type.
    """
    if not media_types.is_form(body.media_type):
        return None

    properties = body.form_properties
    required = body.required_form_properties
    array_item_counts = body.form_array_item_counts

    result: dict[str, Any] = {}
    content_types: dict[str, str] = {}

    for prop_name in properties:
        for content_type in body.get_property_content_types(prop_name):
            match = next(iter_matching_media_type_strategies(content_type), None)
            if match is not None:
                content_types[prop_name], strategy = match
                value = examples.generate_one(strategy)
                # An array's media type describes its items, so the value fills each item the array needs.
                result[prop_name] = [value] * array_item_counts[prop_name] if prop_name in array_item_counts else value
                break

    if not content_types:
        return None
    missing = [name for name in required if name not in result]
    if missing:
        # Other required parts take their values from the first valid body.
        valid = _first_positive_body(run, body)
        if not isinstance(valid, dict):
            return None
        result.update({name: valid[name] for name in missing if name in valid})
    return result, content_types


def _first_positive_body(run: CoverageRun, body: OpenApiBody) -> object:
    """The first body the positive coverage walk yields, or None when the schema accepts none."""
    value = _first_positive_value(
        run,
        as_object_schema(body.unoptimized_schema),
        ParameterLocation.BODY,
        is_required=body.is_required,
        media_type=media_types.parse(body.media_type),
    )
    return None if value is None else value.value


def _filter_draws_for_case(raw: dict[str, Any], pool_pick: PoolPick) -> tuple[PoolDraw, ...]:
    """Keep only draws whose pooled value is actually present in the yielded case.

    Coverage variants can omit an optional resource-bound slot or replace it with a mutated
    value; in either case the pool was not consumed for that slot in this specific case, so
    the draw shouldn't count in the analyzer's per-case stats.

    Operates on the pre-serialization `raw` view so the comparison is a plain ``==`` against
    the original pool value — no URL-quoting or stringification reversal needed.
    """
    if not pool_pick.draws:
        return ()
    result: list[PoolDraw] = []
    for draw in pool_pick.draws:
        location = ParameterLocation(draw.location)
        expected = pool_pick.values[(location, draw.parameter_name)]
        actual = _case_slot_value(raw, location, draw.parameter_name)
        if actual is _SENTINEL_ABSENT:
            continue
        if actual == expected:
            result.append(draw)
    return tuple(result)


def _filter_misses_for_case(
    raw: dict[str, Any],
    misses: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    """Keep misses whose slot is present in the yielded case (synthesised value, not a pool draw).

    A miss is "engine wanted to draw, pool was empty, slot still got a synthesised value".
    Cases that omit the slot entirely (e.g. missing-parameter coverage probes) didn't actually
    attempt the fill, so they shouldn't count as misses for this case.
    """
    if not misses:
        return ()
    result: list[tuple[str, str]] = []
    for miss in misses:
        location = ParameterLocation(miss[0])
        if _case_slot_value(raw, location, miss[1]) is not _SENTINEL_ABSENT:
            result.append(miss)
    return tuple(result)


# Sentinel used by `_case_slot_value` to distinguish "absent" from "present with value None".
_SENTINEL_ABSENT = object()


def _case_slot_value(kwargs: dict[str, Any], location: ParameterLocation, parameter_name: str) -> Any:
    """Look up the value at `(location, parameter_name)` in the yielded case kwargs.

    Returns ``_SENTINEL_ABSENT`` when the slot is not present at all. For nested body fields
    like ``"shipping/location_id"``, walks the path one segment at a time.
    """
    container = kwargs.get(location.container_name)
    if container is None:
        return _SENTINEL_ABSENT
    if location == ParameterLocation.BODY:
        value = resolve_path(container, split_body_key(parameter_name))
        return _SENTINEL_ABSENT if value is UNRESOLVABLE else value
    if not isinstance(container, dict) or parameter_name not in container:
        return _SENTINEL_ABSENT
    return container[parameter_name]


@dataclass(slots=True)
class CoverageRun:
    """Everything the coverage stages share for one operation."""

    operation: APIOperation
    template: Template
    emitter: CaseEmitter
    generators: dict[tuple[ParameterLocation, str], Generator[CoverageValue, None, None]]
    generation_modes: list[GenerationMode]
    generation_config: GenerationConfig
    custom_formats: dict[str, SearchStrategy]
    validator_cls: type[jsonschema_rs.Validator]
    update_pattern: Callable[[str, int | None, int | None], str] | None
    session: GenerationSession | None
    error_feedback: ErrorFeedbackStore | None
    response_examples: list[tuple[str, object]]
    provided_values: dict[tuple[ParameterLocation, str], Any]
    # Config values that spread into one key per property; generated values would leave stray keys beside them.
    overridden: frozenset[tuple[ParameterLocation, str]]


def _coverage_context(
    run: CoverageRun,
    schema: dict[str, Any],
    location: ParameterLocation,
    generation_modes: list[GenerationMode],
    *,
    is_required: bool,
    media_type: tuple[str, str] | None = None,
    describes_whole_location: bool = False,
) -> CoverageContext:
    is_xml = media_type is not None and media_types.is_xml_parts(media_type)
    return CoverageContext(
        session=run.session,
        root_schema=schema,
        location=location,
        media_type=media_type,
        generation_modes=generation_modes,
        is_required=is_required,
        custom_formats=_build_custom_formats(run.generation_config, GenerationMode.POSITIVE, is_xml=True)
        if is_xml
        else run.custom_formats,
        validator_cls=run.validator_cls,
        update_pattern=run.update_pattern,
        alphabet=alphabet_for(location, run.generation_config, is_xml=is_xml),
        allow_extra_parameters=run.generation_config.allow_extra_parameters,
        describes_whole_location=describes_whole_location,
    )


def _json_media_type(parameter: OpenApiParameter) -> tuple[str, str] | None:
    """The media type of a parameter that travels as JSON text rather than in its location's own style."""
    if media_types.is_json_lenient(parameter.content_media_type):
        return ("application", "json")
    return None


def _first_positive_value(
    run: CoverageRun,
    schema: dict[str, Any],
    location: ParameterLocation,
    *,
    is_required: bool,
    media_type: tuple[str, str] | None = None,
) -> CoverageValue | None:
    """The first value the positive coverage walk yields, or None when the schema accepts none."""
    context = _coverage_context(
        run, schema, location, [GenerationMode.POSITIVE], is_required=is_required, media_type=media_type
    )
    return next(_representable_values(context, cover_schema_iter(context, schema)), None)


def _representable_values(
    context: CoverageContext, values: Generator[CoverageValue, None, None]
) -> Generator[CoverageValue, None, None]:
    """Header values without characters the user excluded; other locations as they are."""
    if context.location != ParameterLocation.HEADER:
        return values
    return (value for value in values if context.wire.representable(value.value))


def _parameter_values(
    run: CoverageRun, parameter: OpenApiParameter, schema: JsonSchemaObject
) -> Generator[CoverageValue, None, None]:
    """Values of one parameter, valid ones first."""
    declared = parameter.without_default_type(schema)
    if declared is schema:
        walks = [(schema, run.generation_modes)]
    else:
        # Valid values stay strings, but breaking a type the document does not declare is no violation.
        walks = [
            (walked, [mode])
            for walked, mode in ((schema, GenerationMode.POSITIVE), (declared, GenerationMode.NEGATIVE))
            if mode in run.generation_modes
        ]
    for walked, modes in walks:
        context = _coverage_context(
            run,
            walked,
            parameter.location,
            modes,
            is_required=parameter.is_required,
            media_type=_json_media_type(parameter),
        )
        yield from _representable_values(context, cover_schema_iter(context, walked))


def _reject_malformed_definition(
    operation: APIOperation, schema: JsonSchemaObject, validator_cls: type[jsonschema_rs.Validator]
) -> None:
    """Report a definition its own draft rejects as fuzzing does, instead of walking keywords of the wrong type."""
    try:
        make_validator(schema, validator_cls)
    except jsonschema_rs.ValidationError as exc:
        raise InvalidSchema.from_jsonschema_error(
            exc, path=operation.path, method=operation.method, config=operation.schema.config.output
        ) from None
    except ValueError as exc:
        # Not a draft violation: a value JSON cannot hold. The walk handles YAML `!!binary` bytes, but not lone surrogates.
        if contains_lone_surrogate(schema):
            raise unreadable_schema_error(exc, path=operation.path, method=operation.method) from None


def reject_unsupported_values(
    operation: APIOperation, cases: Generator[Case, None, None]
) -> Generator[Case, None, None]:
    """Report a schema value JSON cannot represent (e.g. `datetime.date` in a dict built in Python) as fuzzing does."""
    try:
        yield from cases
    except ValueError as exc:
        # Other errors, such as ones raised by custom formats, stay as they are.
        if type(exc) is not ValueError or not str(exc).startswith("Unsupported type: "):
            raise
        raise unreadable_schema_error(exc, path=operation.path, method=operation.method) from None


def _fill_template_parameters(run: CoverageRun) -> None:
    operation = run.operation
    template = run.template
    generators = run.generators
    generation_modes = run.generation_modes
    validator_cls = run.validator_cls
    error_feedback = run.error_feedback
    response_examples = run.response_examples
    provided_values = run.provided_values
    instant = Instant()
    inferred_properties_per_location: dict[ParameterLocation, dict[str, Any] | None] = {}

    def _inferred_properties(target_location: ParameterLocation) -> dict[str, Any] | None:
        if target_location in inferred_properties_per_location:
            return inferred_properties_per_location[target_location]
        # Caller guards with `error_feedback is not None`; the narrowing is invisible inside the closure.
        assert error_feedback is not None
        base = getattr(operation, target_location.container_name).schema
        adjusted = apply_adjustments(
            operation=operation,
            location=target_location,
            schema=base,
            store=error_feedback,
        )
        result: dict[str, Any] | None = None
        # `apply_adjustments` returns the input unchanged when there are no observations;
        # only splice when something was actually inferred.
        if adjusted is not base and isinstance(adjusted, dict):
            result = adjusted["properties"]
        inferred_properties_per_location[target_location] = result
        return result

    for parameter in operation.iter_parameters():
        location = parameter.location
        name = parameter.name
        if (location, name) in run.overridden:
            continue
        schema = as_object_schema(parameter.unoptimized_schema)
        schema_is_clone = False
        if error_feedback is not None and isinstance(schema, dict):
            inferred_properties = _inferred_properties(location)
            if inferred_properties is not None:
                inferred = inferred_properties.get(name)
                if isinstance(inferred, dict):
                    schema = {**schema, **inferred}
                    schema_is_clone = True
        examples = filter_schema_valid_examples(parameter.examples, schema, validator_cls)
        if examples:
            if not schema_is_clone:
                schema = dict(schema)
                schema_is_clone = True
            schema["examples"] = examples
        for value in find_matching_in_responses(response_examples, parameter.name):
            if not schema_is_clone:
                schema = dict(schema)
                schema_is_clone = True
            schema.setdefault("examples", []).append(value)
        pool_value = provided_values.get((location, name))
        if pool_value is not None:
            schema = _with_captured_value_first(schema, pool_value, validator_cls)
        values = _parameter_values(run, parameter, schema)
        if parameter.wire_bounds:
            values = _drop_negatives_the_schema_accepts(values, parameter.without_wire_bounds(schema), validator_cls)
        if GenerationMode.POSITIVE not in generation_modes and not _is_content_type_header(location, name):
            # Cases aimed at other parts of the request still need a valid value here.
            positive = _first_positive_value(
                run, schema, location, is_required=parameter.is_required, media_type=_json_media_type(parameter)
            )
            if positive is not None:
                template.add_parameter(location, name, positive)
                generators[(location, name)] = values
                continue
        value = next(values, NOT_SET)
        # Pin the template's Content-Type to the body media type when CT is declared as an explicit
        # header parameter — otherwise body cases inherit a fuzzed CT (often empty) and ship bodies
        # that downstream tools can't dispatch. CT-mutation variants still flow through the iterator.
        if _is_content_type_header(location, name) and operation.body:
            accepted = [
                alternative.media_type
                for alternative in operation.body
                if parameter.accepts(alternative.media_type, validator_cls)
            ]
            if accepted:
                template.pin_content_type(name, frozenset(accepted))
                value = CoverageValue.with_positive(
                    value=accepted[0],
                    scenario=CoverageScenario.VALID_STRING,
                    description="Valid Content-Type pinned to body media type",
                )
        if isinstance(value, NotSet):
            if location != ParameterLocation.PATH and not parameter.is_required:
                continue
            if location == ParameterLocation.PATH:
                # Interpolated into the URL, so it needs a non-empty value even when its schema offers none.
                schema = dict(schema)
                schema.setdefault("type", "string")
                schema.setdefault("minLength", 1)
            # Dropping a required parameter would leave it out of every case built off this template, so
            # those cases would fail on the omission instead of the mutation they target.
            fallback = _first_positive_value(run, schema, parameter.location, is_required=parameter.is_required)
            if fallback is None and location == ParameterLocation.PATH:
                fallback = CoverageValue(
                    "value",
                    generation_mode=GenerationMode.NEGATIVE,
                    scenario=CoverageScenario.UNSUPPORTED_PATH_PATTERN,
                    description="Sample value for unsupported path parameter pattern",
                    parameter=name,
                    location="/",
                )
            # Without a positive value no case built off this template is a valid positive request.
            if fallback is None or fallback.generation_mode == GenerationMode.NEGATIVE:
                template.has_unsatisfiable_required_parameter = True
            if fallback is None:
                continue
            template.add_parameter(location, name, fallback)
            continue
        # Positive values precede negative ones, so a negative first value means the parameter has no positive value.
        without_positive = (
            value.generation_mode == GenerationMode.NEGATIVE and GenerationMode.POSITIVE in generation_modes
        )
        if without_positive and not parameter.is_required and location != ParameterLocation.PATH:
            # Left out, so positive cases built from this template stay valid.
            generators[(location, name)] = _put_back(value, values)
            continue
        # The positive case built from this template would be invalid.
        if parameter.is_required and value.generation_mode == GenerationMode.NEGATIVE:
            template.has_unsatisfiable_required_parameter = True
        template.add_parameter(location, name, value)
        if value.generation_mode == GenerationMode.NEGATIVE:
            # The template's value only ever ships under some other method, so a parameter left with
            # nothing else would go untested under its own.
            following = next(values, None)
            values = _put_back(value) if following is None else _put_back(following, values)
        generators[(location, name)] = values
    template.fill_time = instant.elapsed
    template.has_required_body = bool(operation.body and any(b.is_required for b in operation.body))


def _is_invalid_positive(template: Template, value: CoverageValue) -> bool:
    """Whether a required parameter without a positive value already invalidates this body case."""
    return value.generation_mode == GenerationMode.POSITIVE and template.has_unsatisfiable_required_parameter


def _container_without_wire_bounds(
    schema: JsonSchemaObject, parameter_set: Iterable[OpenApiParameter]
) -> JsonSchemaObject | None:
    """Restore what the document declares wherever a serialization-implied bound replaced it."""
    properties = schema["properties"]
    declared = {
        parameter.name: parameter.without_wire_bounds(properties[parameter.name])
        for parameter in parameter_set
        if parameter.wire_bounds and isinstance(properties.get(parameter.name), dict)
    }
    if not declared:
        return None
    return {**schema, "properties": {**properties, **declared}}


def _drop_negatives_the_schema_accepts(
    values: Generator[CoverageValue, None, None],
    schema: JsonSchemaObject,
    validator_cls: type[jsonschema_rs.Validator],
) -> Generator[CoverageValue, None, None]:
    """Keep only the negatives the API contract actually rejects."""
    try:
        validator = make_validator(schema, validator_cls)
    except Exception:
        # Schema rejected by `jsonschema_rs` — validity is unknown, so keep everything.
        yield from values
        return
    for value in values:
        if value.generation_mode == GenerationMode.NEGATIVE and validator.is_valid(value.value):
            continue
        yield value


def _body_cases(run: CoverageRun) -> Generator[Case, None, None]:
    operation = run.operation
    template = run.template
    emitter = run.emitter
    generation_modes = run.generation_modes
    validator_cls = run.validator_cls
    error_feedback = run.error_feedback
    provided_values = run.provided_values
    for body in operation.body:
        instant = Instant()

        custom_values = _custom_body_values(run, body)
        first_custom = next(custom_values, None)
        if first_custom is not None:
            first_media_type, first_content_types, first_custom_value = first_custom
            if body.is_required:
                template.has_generated_required_body = True
            elapsed = instant.elapsed
            if "body" not in template or template.body_is_fallback_negative:
                template.fill_time += elapsed
                template.body_is_fallback_negative = False
                template.set_body(first_custom_value, first_media_type, first_content_types)
            if GenerationMode.POSITIVE in generation_modes:
                for resolved_media_type, content_types, custom_value in chain((first_custom,), custom_values):
                    if _is_invalid_positive(template, custom_value):
                        continue
                    data = template.with_body(
                        value=custom_value, media_type=resolved_media_type, multipart_content_types=content_types
                    )
                    yield emitter.build(
                        data,
                        mode=custom_value.generation_mode,
                        elapsed=elapsed,
                        scenario=custom_value.scenario,
                        description=custom_value.description,
                        location=custom_value.location,
                        parameter=resolved_media_type,
                        parameter_location=ParameterLocation.BODY,
                    )
            continue

        schema = as_object_schema(body.unoptimized_schema)
        _reject_malformed_definition(operation, schema, validator_cls)
        schema_is_clone = False
        if error_feedback is not None:
            adjusted = apply_adjustments(
                operation=operation,
                location=ParameterLocation.BODY,
                schema=schema,
                store=error_feedback,
            )
            if adjusted is not schema:
                schema = as_object_schema(adjusted)
                schema_is_clone = True
        examples = body.examples
        if examples:
            # A spec's `examples` may not match its own schema (real-world specs often disagree); an
            # unvalidated one seeds the generator with a value it can never converge on, silently
            # collapsing positive body generation for the whole operation.
            examples = filter_schema_valid_examples(examples, schema, validator_cls)
        if examples:
            if not schema_is_clone:
                schema = dict(schema)
            schema["examples"] = examples
        schema = _with_body_pool_values(schema, provided_values, validator_cls)
        try:
            media_type = media_types.parse(body.media_type)
        except MalformedMediaType as exc:
            raise InvalidSchema.from_malformed_media_type(
                exc, body.media_type, path=operation.path, method=operation.method
            ) from exc
        body_ctx = _coverage_context(
            run, schema, ParameterLocation.BODY, generation_modes, is_required=body.is_required, media_type=media_type
        )
        values = drop_negatives_any_draft_accepts(body_ctx, schema, cover_schema_iter(body_ctx, schema))
        value = next(values, NOT_SET)
        if isinstance(value, NotSet):
            continue
        if body.is_required:
            template.has_generated_required_body = True
        elapsed = instant.elapsed
        if "body" not in template or template.body_is_fallback_negative:
            template.fill_time += elapsed
            if value.generation_mode == GenerationMode.POSITIVE:
                template.body_is_fallback_negative = False
                template.set_body(value, body.media_type)
            else:
                # The template must be a valid positive baseline so that
                # parameter-mutation cases (e.g. missing required header) only
                # invalidate the one thing being tested.  If the first body value is
                # a negative mutation (NEGATIVE-only mode), generate a positive value
                # separately and prefer it for the template.
                first_positive = _first_positive_value(
                    run, schema, ParameterLocation.BODY, is_required=body.is_required, media_type=media_type
                )
                if first_positive is not None:
                    template.body_is_fallback_negative = False
                    template.set_body(first_positive, body.media_type)
                elif body.is_required:
                    template.body_is_fallback_negative = True
                    template.set_body(value, body.media_type)
        if not _is_invalid_positive(template, value):
            case = _emit_body_case(run, value, body.media_type, elapsed)
            # A deduplicated first value skips the rest of this body alternative.
            if case is None:
                continue
            yield case
        iterator = iter(values)
        while True:
            instant = Instant()
            try:
                next_value = next(iterator)
                if _is_invalid_positive(template, next_value):
                    continue
                case = _emit_body_case(run, next_value, body.media_type, instant.elapsed)
                if case is not None:
                    yield case
            except StopIteration:
                break


def _emit_body_case(run: CoverageRun, value: CoverageValue, media_type: str, elapsed: float) -> Case | None:
    data = run.template.with_body(value=value, media_type=media_type)
    # The known JSON text describes the generated value, not one the wire serialization replaced.
    body_canonical = value.canonical if data.kwargs.get("body") is value.value else None
    return run.emitter.emit(
        data,
        mode=value.generation_mode,
        elapsed=elapsed,
        scenario=value.scenario,
        description=value.description,
        location=value.location,
        parameter=media_type,
        parameter_location=ParameterLocation.BODY,
        body_canonical=body_canonical,
    )


def _default_positive_case(run: CoverageRun) -> Generator[Case, None, None]:
    template = run.template
    emitter = run.emitter
    if GenerationMode.POSITIVE not in run.generation_modes or not template.can_emit(GenerationMode.POSITIVE):
        return
    data = template.unmodified()
    case = emitter.emit(
        data,
        mode=GenerationMode.POSITIVE,
        elapsed=template.fill_time,
        scenario=CoverageScenario.DEFAULT_POSITIVE_TEST,
        description="Default positive test case",
    )
    # The first positive request without a body, so nothing sent earlier can repeat it.
    assert case is not None
    yield case


def _parameter_mutations(run: CoverageRun) -> Generator[Case, None, None]:
    template = run.template
    emitter = run.emitter
    generators = run.generators
    for (location, name), values in generators.items():
        iterator = iter(values)
        # CT-mutation cases test Content-Type validation, not body validation; keeping the
        # template's body would mix the two kinds of cases (matches the missing-CT special-case below).
        is_content_type_mutation = _is_content_type_header(location, name)
        while True:
            instant = Instant()
            try:
                value = next(iterator)
                data = template.with_parameter(location=location, name=name, value=value)
            except StopIteration:
                break

            if is_content_type_mutation:
                data = data.without_body()

            if value.generation_mode == GenerationMode.NEGATIVE:
                if not template.can_emit(GenerationMode.NEGATIVE):
                    # Skip: would emit a case with NEGATIVE body + NEGATIVE param.
                    continue
            else:
                if template.lacks_valid_required_body and not is_content_type_mutation:
                    continue
                if template.has_unsatisfiable_required_parameter:
                    # A required parameter has no positive value, so no positive case is valid.
                    continue

            case = emitter.emit(
                data,
                mode=value.generation_mode,
                elapsed=instant.elapsed,
                scenario=value.scenario,
                description=value.description,
                location=value.location,
                parameter=name,
                parameter_location=location,
            )
            if case is not None:
                yield case


def _unexpected_method_cases(
    run: CoverageRun, unexpected_methods: set[str], unexpected_methods_seen: set[tuple[str, str]] | None
) -> Generator[Case, None, None]:
    operation = run.operation
    template = run.template
    emitter = run.emitter
    sent_path = prepare_path(operation.path, template.unmodified().kwargs.get("path_parameters"))
    # Path-level: each `(path, method)` pair runs once across declared operations.
    # A failure may end the operation, so `DELETE`, which may remove data, goes last.
    methods = sorted(unexpected_methods - declared_methods(operation, sent_path), reverse=True)
    filter_set = operation.schema.filter_set
    for method in methods:
        # Excluding an operation means "never send this request", even when the schema does not declare it.
        if filter_set.is_explicitly_excluded(replace(operation, method=cast("LowercaseHttpMethod", method), label="")):
            continue
        if unexpected_methods_seen is not None:
            key = (operation.path, method)
            if key in unexpected_methods_seen:
                continue
            unexpected_methods_seen.add(key)
        instant = Instant()
        data = template.unmodified()
        yield emitter.build(
            data,
            mode=GenerationMode.NEGATIVE,
            elapsed=instant.elapsed,
            scenario=CoverageScenario.UNSPECIFIED_HTTP_METHOD,
            description=f"Unspecified HTTP method: {method.upper()}",
            method=cast("HttpMethod", method.upper()),
        )


def _content_type_probes(run: CoverageRun) -> Generator[Case, None, None]:
    operation = run.operation
    transport = operation.schema.transport
    # An operation with no serializable body is reported as untestable; a probe would hide that.
    if operation.body and all(
        transport.get_first_matching_media_type(body.media_type) is None for body in operation.body
    ):
        return
    template = run.template
    emitter = run.emitter
    data = template.unmodified()
    data = replace(
        data, components={**data.components, ParameterLocation.HEADER: ComponentInfo(mode=GenerationMode.NEGATIVE)}
    )
    for name, value, scenario, description in _malformed_headers(operation):
        probe = replace(data, kwargs=_with_header(data.kwargs, name, value), raw=_with_header(data.raw, name, value))
        if value == "multipart/form-data" and data.kwargs.get("media_type") == "multipart/form-data":
            probe = probe.without_body()
        yield emitter.build(
            probe,
            mode=GenerationMode.NEGATIVE,
            elapsed=Instant().elapsed,
            scenario=scenario,
            description=description,
            location="/",
            parameter=name,
            parameter_location=ParameterLocation.HEADER,
        )


def _malformed_headers(operation: APIOperation) -> Generator[tuple[str, str, CoverageScenario, str], None, None]:
    """Name, value, scenario and description of each header probe."""
    name = "Content-Type"
    scenario = CoverageScenario.MALFORMED_CONTENT_TYPE
    yield name, "multipart/form-data", scenario, f"Malformed {name}: multipart/form-data without boundary"
    yield name, ";", scenario, f"Malformed {name}: ;"
    if operation.body:
        is_text = any(body.media_type == "text/plain" for body in operation.body)
        value = "application/xml" if is_text else "text/plain"
        yield name, value, CoverageScenario.UNSUPPORTED_CONTENT_TYPE, f"Unsupported {name}: {value}"
    # Frameworks parse `Accept` before any handler runs, so an unparsable one can fail every operation.
    yield "Accept", ";", CoverageScenario.MALFORMED_ACCEPT, "Malformed Accept: ;"
    is_xml = any(media_types.is_xml(media_type) for media_type in _response_media_types(operation))
    value = "text/csv" if is_xml else "application/xml"
    yield "Accept", value, CoverageScenario.UNSATISFIABLE_ACCEPT, f"Unsatisfiable Accept: {value}"


def _with_header(container: dict[str, Any], name: str, value: str) -> dict[str, Any]:
    headers = {**_without_header(container.get("headers", {}), name.lower()), name: value}
    return {**container, "headers": headers}


def _response_media_types(operation: APIOperation) -> list[str]:
    """Media types the operation's responses declare."""
    declared = [
        media_type
        for _, response in operation.responses.items()
        for media_type in response.definition.get("content", {})
    ]
    return [*declared, *produces_v2(operation)]


def _duplicate_query_cases(run: CoverageRun, generate_duplicate_query_parameters: bool) -> Generator[Case, None, None]:
    operation = run.operation
    template = run.template
    emitter = run.emitter
    # Generate duplicate query parameters
    # NOTE: if the query schema has no constraints, then we may have no negative test cases at all
    # as they all will match the original schema and therefore will be considered as positive ones
    if generate_duplicate_query_parameters and operation.query and "query" in template:
        container = template["query"]
        for parameter in operation.query:
            if parameter.definition.get("in") == "querystring":
                # Duplicate parameter semantics don't apply to querystring parameters;
                # they use content-based serialization, not individual key-value pairs.
                continue
            if "array" in parameter_types(parameter.validation_schema):
                # A repeated key is how an exploded array travels, so a repeated value is a valid array.
                continue
            instant = Instant()
            # Could be absent if value schema can't be negated
            # I.e. contains just `default` value without any other keywords
            value = container.get(parameter.name, NOT_SET)
            if value is not NOT_SET:
                data = template.with_location(
                    location=ParameterLocation.QUERY,
                    value={**container, parameter.name: [value, value]},
                    generation_mode=GenerationMode.NEGATIVE,
                )
                yield emitter.build(
                    data,
                    mode=GenerationMode.NEGATIVE,
                    elapsed=instant.elapsed,
                    scenario=CoverageScenario.DUPLICATE_PARAMETER,
                    description=f"Duplicate `{parameter.name}` query parameter",
                    parameter=parameter.name,
                    parameter_location=ParameterLocation.QUERY,
                )


def _missing_required_cases(run: CoverageRun) -> Generator[Case, None, None]:
    operation = run.operation
    template = run.template
    emitter = run.emitter
    # Generate missing required parameters
    for parameter in operation.iter_parameters():
        if (
            parameter.is_required
            and parameter.location != ParameterLocation.PATH
            and (parameter.location, parameter.name) not in run.overridden
        ):
            instant = Instant()
            name = parameter.name
            location = parameter.location
            container = template.get(location.container_name, {})
            data = template.with_location(
                location=location,
                value={k: v for k, v in container.items() if k != name},
                generation_mode=GenerationMode.NEGATIVE,
            )
            # For missing Content-Type header test, don't send body
            if _is_content_type_header(location, name):
                data = data.without_body()

            case = emitter.emit(
                data,
                mode=GenerationMode.NEGATIVE,
                elapsed=instant.elapsed,
                scenario=CoverageScenario.MISSING_PARAMETER,
                description=f"Missing `{name}` at {location.value}",
                parameter=name,
                parameter_location=location,
                dedup=Dedup.NEGATIVE_SET,
            )
            if case is not None:
                yield case
    if template.has_required_body and not all(_allows_empty_sequence(body) for body in operation.body):
        yield from _missing_body_case(run)


def _allows_empty_sequence(body: OpenApiBody) -> bool:
    """Whether a JSON sequence body allows no records, which travel as no content, the same as no body at all."""
    if not media_types.is_json_sequence(body.media_type):
        return False
    try:
        return body.is_valid([])
    except ValueError:
        # A schema no validator loads, e.g. one holding YAML `!!binary` values, leaves validity unknown.
        return False


def _missing_body_case(run: CoverageRun) -> Generator[Case, None, None]:
    """Omit a body the operation declares it cannot do without."""
    instant = Instant()
    case = run.emitter.emit(
        run.template.without_body(),
        mode=GenerationMode.NEGATIVE,
        elapsed=instant.elapsed,
        scenario=CoverageScenario.MISSING_PARAMETER,
        description="Missing request body",
        parameter_location=ParameterLocation.BODY,
        dedup=Dedup.NEGATIVE_SET,
    )
    if case is not None:
        yield case


def _schema_to_violate(parameter: OpenApiParameter, valid_value: object) -> JsonSchemaObject:
    """Schema for negative values of a parameter; cases that break its neighbours send `valid_value`."""
    schema = as_object_schema(parameter.unoptimized_schema)
    declared = parameter.without_default_type(schema)
    if declared is schema:
        return schema
    # Breaking a type the document does not declare is no violation.
    return {**declared, "examples": [valid_value]}


def _container_combinations(run: CoverageRun) -> Generator[Case, None, None]:
    operation = run.operation
    for location, declared_set in [
        (ParameterLocation.QUERY, operation.query),
        (ParameterLocation.HEADER, operation.headers),
        (ParameterLocation.COOKIE, operation.cookies),
    ]:
        parameter_set = [parameter for parameter in declared_set if (location, parameter.name) not in run.overridden]
        if parameter_set:
            yield from _location_combinations(run, location, parameter_set)


def _location_combinations(
    run: CoverageRun, location: ParameterLocation, parameter_set: list[OpenApiParameter]
) -> Generator[Case, None, None]:
    template = run.template
    base_container = template.get(location.container_name, {})
    emits_positive = GenerationMode.POSITIVE in run.generation_modes and template.can_emit(GenerationMode.POSITIVE)
    emits_negative = GenerationMode.NEGATIVE in run.generation_modes

    required = {p.name for p in parameter_set if p.is_required}
    all_params = {p.name for p in parameter_set}
    optional = sorted(all_params - required)
    # Optional parameters without a positive value are never sent, so positive combinations leave them out.
    sendable_optional = [name for name in optional if name in base_container]

    def make_case(
        values: dict[str, Any],
        scenario: CoverageScenario,
        description: str,
        mode: GenerationMode,
        instant: Instant,
        parameter: str | None = None,
        dedup: Dedup = Dedup.WIRE_REQUEST,
    ) -> Case | None:
        data = template.with_location(location=location, value=values, generation_mode=mode)
        return run.emitter.emit(
            data,
            mode=mode,
            elapsed=instant.elapsed,
            scenario=scenario,
            description=description,
            parameter=parameter,
            parameter_location=location,
            dedup=dedup,
        )

    def positive(values: dict[str, Any], scenario: CoverageScenario, description: str) -> Generator[Case, None, None]:
        case = make_case(values, scenario, description, GenerationMode.POSITIVE, Instant())
        if case is not None:
            yield case

    def negative(combination: dict[str, Any], dedup: Dedup) -> Generator[Case, None, None]:
        schema = _combination_schema(combination, required, parameter_set)
        declared = _container_without_wire_bounds(schema, parameter_set)
        context = _coverage_context(
            run,
            schema,
            location,
            [GenerationMode.NEGATIVE],
            is_required=bool(required),
            describes_whole_location=True,
        )
        iterator = cover_schema_iter(context, schema)
        if declared is not None:
            iterator = _drop_negatives_the_schema_accepts(iterator, declared, run.validator_cls)
        while True:
            instant = Instant()
            try:
                more = next(iterator)
            except StopIteration:
                break
            case = make_case(
                more.value, more.scenario, more.description, GenerationMode.NEGATIVE, instant, more.parameter, dedup
            )
            # Deduplicate before filtering so even a filtered case blocks a later wire duplicate.
            if case is None or more.scenario == CoverageScenario.OBJECT_MISSING_REQUIRED_PROPERTY:
                continue
            yield case

    # 1. Generate only required properties
    if required and all_params != required:
        only_required = {k: v for k, v in base_container.items() if k in required}
        if emits_positive:
            yield from positive(only_required, CoverageScenario.OBJECT_ONLY_REQUIRED, "Only required properties")
        if emits_negative:
            yield from negative(only_required, Dedup.WIRE_NEGATIVE_SET)

    # 2. Generate combinations with required properties and one optional property
    for opt_param in optional:
        container = {k: v for k, v in base_container.items() if k in required or k == opt_param}
        if container == base_container:
            continue
        if emits_positive:
            if opt_param in sendable_optional:
                scenario = CoverageScenario.OBJECT_REQUIRED_AND_OPTIONAL
                description = f"All required properties and optional '{opt_param}'"
            else:
                scenario = CoverageScenario.OBJECT_ONLY_REQUIRED
                description = "Only required properties"
            yield from positive(container, scenario, description)
        if emits_negative:
            yield from negative(container, Dedup.WIRE_REQUEST)

    # 3. Generate one combination for each size from 2 to N-1 of optional parameters
    if emits_positive:
        for size in range(2, len(sendable_optional)):
            sent = sendable_optional[:size]
            container = {k: v for k, v in base_container.items() if k in required or k in sent}
            yield from positive(
                container,
                CoverageScenario.OBJECT_REQUIRED_AND_OPTIONAL,
                f"All required and {size} optional properties",
            )


def _combination_schema(
    combination: dict[str, Any], required: set[str], parameter_set: list[OpenApiParameter]
) -> dict[str, Any]:
    properties = {
        parameter.name: _schema_to_violate(parameter, combination[parameter.name])
        for parameter in parameter_set
        if parameter.name in combination
    }
    schema: dict[str, Any] = {"properties": properties, "additionalProperties": False}
    # A required parameter the template could not fill is absent from the combination; requiring it
    # anyway would describe a container nothing satisfies.
    required_present = [name for name in required if name in properties]
    # Draft 4 rejects an empty `required` array.
    if required_present:
        schema["required"] = required_present
    # Each parameter keeps its bundled definitions next to itself, but their references point at
    # the document root - which is this schema, not the parameter it came from.
    bundle: dict[str, Any] = {}
    for property_schema in properties.values():
        bundle.update(property_schema.get(BUNDLE_STORAGE_KEY) or {})
    if bundle:
        schema[BUNDLE_STORAGE_KEY] = bundle
    return schema


def iter_coverage_cases(
    *,
    operation: OpenApiOperation,
    generation_modes: list[GenerationMode],
    generate_duplicate_query_parameters: bool,
    unexpected_methods: set[str],
    generation_config: GenerationConfig,
    extra_data_source: ResourcePool | None = None,
    unexpected_methods_seen: set[tuple[str, str]] | None = None,
    error_feedback: ErrorFeedbackStore | None = None,
    session: GenerationSession | None = None,
    overridden: frozenset[tuple[ParameterLocation, str]] = frozenset(),
) -> Generator[Case, None, None]:
    generators: dict[tuple[ParameterLocation, str], Generator[CoverageValue, None, None]] = {}
    serializers = operation.get_parameter_serializers()
    template = Template(
        serializers,
        optional_query=frozenset(parameter.name for parameter in operation.query if not parameter.is_required),
        json_encoded=frozenset(
            (parameter.location.container_name, parameter.name)
            for parameter in (*operation.headers, *operation.cookies)
            if _json_media_type(parameter) is not None
        ),
        encode_cookies=cookie_encoder(operation.cookies),
        listed_path_values=listed_path_values(operation.path_parameters),
        header_array_levels={
            parameter.name: 1 if inner_array_separator(parameter.definition) is None else 2
            for parameter in operation.headers
            if parameter.definition.get("type") == "array"
            and array_separator(parameter.definition, ParameterLocation.HEADER) is not None
        },
    )

    response_examples = list(operation.responses.iter_examples())
    custom_formats = _build_custom_formats(generation_config, GenerationMode.POSITIVE)
    validator_cls = operation.schema.adapter.jsonschema_validator_cls
    update_pattern = update_quantifier

    pool_pick = (
        PoolPick() if extra_data_source is None else extra_data_source.pick_correlated_values(operation=operation)
    )

    dictionary_values = {}
    if operation.schema.config.dictionaries:
        dictionary_values = leading_dictionary_values(
            operation,
            parameter_properties={
                location: cast(OpenApiParameterSet, operation.get_parameter_set(location)).schema["properties"]
                for location in NAMED_PARAMETER_LOCATIONS
            },
            body_schemas=(cast("OpenApiBody", item).optimized_schema for item in operation.body.items),
            pairs=_dictionary_pairs(operation, generation_config),
            generation_config=generation_config,
            validator_cls=validator_cls,
        )
    template.cookie_entries = [
        value
        for (location, _), value in dictionary_values.items()
        if location == ParameterLocation.COOKIE and isinstance(value, str)
    ]
    emitter = CaseEmitter(
        operation=operation,
        pool_pick=pool_pick,
        seen_positive=HashSet(),
        seen_negative=HashSet(),
    )
    run = CoverageRun(
        operation=operation,
        template=template,
        emitter=emitter,
        generators=generators,
        generation_modes=generation_modes,
        generation_config=generation_config,
        custom_formats=custom_formats,
        validator_cls=validator_cls,
        update_pattern=update_pattern,
        session=session,
        error_feedback=error_feedback,
        response_examples=response_examples,
        # A value the user bound to a parameter leads over one the API returned.
        provided_values={**pool_pick.values, **dictionary_values},
        overridden=overridden,
    )
    for parameter_set in (operation.path_parameters, operation.headers, operation.cookies, operation.query):
        if parameter_set:
            _reject_malformed_definition(operation, cast(OpenApiParameterSet, parameter_set).schema, validator_cls)
    _fill_template_parameters(run)
    if operation.has_skipped_required_body:
        # No body can be built, so every request is body-less; omitting the required body is the
        # only mutation this operation isolates, and any other one would be checked against the body.
        if GenerationMode.NEGATIVE in generation_modes:
            yield from _missing_body_case(run)
        return
    yield from _body_cases(run)
    if "body" not in template:
        yield from _default_positive_case(run)
    yield from _parameter_mutations(run)
    if not template.can_emit(GenerationMode.NEGATIVE):
        # The remaining blocks emit NEGATIVE param-mutation cases (missing/duplicate/etc.)
        # built off the template body. Combined with a fallback-negative body they would
        # mix two negatives in one case.
        return
    if GenerationMode.NEGATIVE in generation_modes:
        yield from _duplicate_query_cases(run, generate_duplicate_query_parameters)
        yield from _missing_required_cases(run)
    yield from _container_combinations(run)
    if GenerationMode.NEGATIVE in generation_modes:
        # Responses to these never move the operation to another configured user, so ordinary requests go first.
        yield from _unexpected_method_cases(run, unexpected_methods, unexpected_methods_seen)
        yield from _content_type_probes(run)

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field, replace
from itertools import chain, islice, zip_longest
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast, overload

import jsonschema_rs
import requests
from hypothesis.errors import InvalidArgument, Unsatisfiable

from schemathesis.config import GenerationConfig
from schemathesis.core import NOT_SET, NotSet, media_types
from schemathesis.core.errors import (
    InvalidSchema,
    RefResolutionError,
    RemoteDocumentError,
    UnresolvableReference,
    unresolvable_reference,
)
from schemathesis.core.jsonschema import (
    is_valid,
    make_validator_for,
    merge_ref_siblings,
    passes_validator,
    schema_with_bundle,
)
from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY
from schemathesis.core.jsonschema.resolver import Resolver, make_root_resolver, resolve_reference
from schemathesis.core.jsonschema.types import JsonSchema, iter_objects
from schemathesis.core.parameters import NAMED_PARAMETER_LOCATIONS, ContainerName, ParameterLocation
from schemathesis.core.time_budget import TimeBudget
from schemathesis.core.transforms import deepclone, jsonify_python_specific_types
from schemathesis.core.transport import DEFAULT_RESPONSE_TIMEOUT
from schemathesis.generation.case import Case
from schemathesis.generation.feedback import NO_FEEDBACK, FeedbackSources
from schemathesis.generation.hypothesis import examples
from schemathesis.generation.hypothesis._response_matching import find_matching_in_responses
from schemathesis.generation.meta import TestPhase
from schemathesis.schemas import APIOperation
from schemathesis.specs.openapi._hypothesis import (
    _canonical_strategy,
    jsonify_query_parameters,
    openapi_cases,
    snapped_float32_clone,
)
from schemathesis.specs.openapi.adapter.parameters import (
    OpenApiBody,
    OpenApiParameter,
    OpenApiParameterSet,
    _deep_merge_overlay,
)
from schemathesis.specs.openapi.adapter.references import example_object_value, follow_example_references
from schemathesis.specs.openapi.extra_data_source import OpenApiExtraDataSource

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    from schemathesis.specs.openapi.schemas import OpenApiOperation


@dataclass(slots=True)
class ParameterExample:
    container: ContainerName
    name: str
    value: Any
    # The name the spec gave this example, if any.
    example_name: str | None = None


@dataclass(slots=True)
class BodyExample:
    value: Any
    media_type: str


Example = ParameterExample | BodyExample


# Nested alternatives multiply, so one schema can combine into more examples than can ever be sent.
MAX_EXAMPLES_PER_SCHEMA = 1000
# Schemas that all refer to each other can be reached in exponentially many orders, each cutting different cycles.
MAX_REPEATED_VISITS = 1000

T = TypeVar("T")


@dataclass(slots=True)
class Visits(Generic[T]):
    """Results for each visited schema, one per set of references cut inside it."""

    # Schemas are keyed by `id`; holding each one keeps its `id` from being reused.
    _by_schema: dict[int, tuple[dict[str, Any], dict[frozenset[str], T]]] = field(default_factory=dict)
    _repeated: int = 0

    def find(self, schema: dict[str, Any], scope: Scope) -> T | None:
        """The result of an equal visit; past the limit, that of any earlier visit to the schema."""
        entry = self._by_schema.get(id(schema))
        if entry is None:
            return None
        _, results = entry
        result = results.get(scope.cut_references(schema))
        if result is None and self._repeated >= MAX_REPEATED_VISITS:
            # The fewer references were cut, the more of the schema the result covers.
            return results[min(results, key=len)]
        return result

    def record(self, schema: dict[str, Any], scope: Scope, result: T) -> T:
        _, results = self._by_schema.setdefault(id(schema), (schema, {}))
        self._repeated += bool(results)
        results[scope.cut_references(schema)] = result
        return result


@dataclass(slots=True)
class ReferenceIndex:
    """The references reachable from each schema and the schemas combined along the way."""

    merged: Visits[tuple[dict[str, Any], Resolver, tuple[str, ...]]] = field(default_factory=Visits)
    _with_siblings: dict[int, tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=dict)
    _by_schema: dict[int, tuple[dict[str, Any], frozenset[str]]] = field(default_factory=dict)
    _by_reference: dict[str, frozenset[str]] = field(default_factory=dict)

    def reachable(self, schema: dict[str, Any], resolver: Resolver) -> frozenset[str]:
        """References met by following every `$ref` inside the schema."""
        entry = self._by_schema.get(id(schema))
        if entry is None:
            targets = [self._reachable_through(reference, resolver) for reference in _iter_references(schema)]
            entry = self._by_schema[id(schema)] = (schema, frozenset().union(*targets))
        return entry[1]

    def _reachable_through(self, reference: str, resolver: Resolver) -> frozenset[str]:
        cached = self._by_reference.get(reference)
        if cached is not None:
            return cached
        seen: set[str] = set()
        stack = [(reference, resolver)]
        while stack:
            current, current_resolver = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            target_resolver, target = resolve_reference(current_resolver, current)
            stack.extend((nested, target_resolver) for nested in _iter_references(target))
        result = self._by_reference[reference] = frozenset(seen)
        return result

    def with_siblings(self, schema: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
        """The target of the schema's `$ref` with the keywords next to the `$ref` on top."""
        entry = self._with_siblings.get(id(schema))
        if entry is None:
            entry = self._with_siblings[id(schema)] = (
                schema,
                merge_ref_siblings(schema, target) if len(schema) > 1 else target,
            )
        return entry[1]


def _iter_references(schema: object) -> Iterator[str]:
    for node in iter_objects(schema):
        reference = node.get("$ref")
        if isinstance(reference, str):
            yield reference


@dataclass(frozen=True, slots=True)
class Scope:
    """How the references inside a schema resolve."""

    resolver: Resolver
    # References followed on the way to the schema; meeting one again closes a cycle.
    path: tuple[str, ...]
    merge_ref_siblings: bool
    index: ReferenceIndex = field(default_factory=ReferenceIndex)

    def cut_references(self, schema: dict[str, Any]) -> frozenset[str]:
        """References inside the schema that close a cycle here; scopes with equal ones walk it the same way."""
        if not self.path:
            return frozenset()
        return self.index.reachable(schema, self.resolver).intersection(self.path)


def merge_kwargs(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    mergeable_keys = {"path_parameters", "headers", "cookies", "query", "body"}

    for key, value in right.items():
        if key in mergeable_keys and key in left and isinstance(left[key], dict) and isinstance(value, dict):
            # kwargs takes precedence
            left[key] = {**left[key], **value}
            continue
        left[key] = value

    return left


def _dedup_key(value: Any) -> str:
    """Build a stable dedup key for a value, falling back to repr when values aren't JSON-serializable."""
    try:
        return jsonschema_rs.canonical.json.to_string(value)
    except (TypeError, ValueError):
        return repr(value)


def _get_pool_combinations(
    operation: APIOperation,
    extra_data_source: OpenApiExtraDataSource,
) -> list[dict[str, Any]]:
    """Return pool variants as parameter dicts, merging all locations into each slot."""
    per_location: list[list[dict[str, Any]]] = []
    for location in NAMED_PARAMETER_LOCATIONS:
        schema = _build_location_schema(operation, location)
        if schema is None:
            continue
        variants = extra_data_source.get_captured_variants(
            operation=operation,
            location=location,
            schema=schema,
        )
        if variants:
            container = location.container_name
            # Examples-phase combinations have no pool draws.
            per_location.append([{container: deepclone(variant.overlay)} for variant in variants])

    for body in operation.body:
        body_schema = body.resolved_schema
        if body_schema is None:
            continue
        variants = extra_data_source.get_captured_variants(
            operation=operation,
            location=ParameterLocation.BODY,
            schema=body_schema,
        )
        if variants:
            # Overlays for array items hold single fields, never a complete array body.
            object_variants = [v for v in variants if isinstance(v.overlay, dict)]
            if object_variants:
                per_location.append(
                    [{"body": deepclone(variant.overlay), "media_type": body.media_type} for variant in object_variants]
                )

    if not per_location:
        return []

    # Round-robin across locations: each slot gets pool values from all locations merged.
    n = max(len(variants) for variants in per_location)
    combinations: list[dict[str, Any]] = []
    for i in range(n):
        merged: dict[str, Any] = {}
        for location_variants in per_location:
            merged.update(location_variants[i % len(location_variants)])
        combinations.append(merged)
    return combinations


def _build_location_schema(
    operation: APIOperation,
    location: ParameterLocation,
) -> dict[str, Any] | None:
    """Return the merged parameter-set schema for the given location, or None when empty."""
    container = operation.get_parameter_set(location)
    assert isinstance(container, OpenApiParameterSet)
    schema = container.schema
    if not schema.get("properties"):
        return None
    return schema


def get_strategies_from_examples(
    operation: OpenApiOperation,
    feedback: FeedbackSources = NO_FEEDBACK,
    fill_missing: bool = False,
    **kwargs: Any,
) -> list[SearchStrategy[Case]]:
    """Build strategies from schema examples, augmented with pool values where available."""
    maps = operation.get_parameter_serializers()
    optional_query = frozenset(parameter.name for parameter in operation.query if not parameter.is_required)

    def serialize_components(case: Case) -> Case:
        """Apply parameter styles, such as `deepObject` for query parameters."""
        for container, map_func in maps.items():
            value = getattr(case, container)
            setattr(case, container, map_func(value))
        # Spec examples hold Python values; booleans and nulls need the JSON form other phases send.
        case.query = jsonify_query_parameters(case.query, optional_query)
        case.path_parameters = jsonify_python_specific_types(case.path_parameters)
        if case._meta is not None:
            # Rendering keeps the generated data; re-checking the rendered form would call the example negative.
            for location in NAMED_PARAMETER_LOCATIONS:
                case._meta.clear_dirty(location)
        return case

    # Top-level `examples` and `example` fields, `x-` prefixed in Open API 2
    schema_examples = list(extract_top_level(operation))
    schema_examples.extend(extract_from_schemas(operation))
    schema_combinations = list(produce_combinations(schema_examples))

    extra_data_source = feedback.extra_data_source
    # An example or a drawn body provides the fields a captured body leaves out; the merged body is checked.
    pool_combinations = (
        _get_pool_combinations(operation, extra_data_source)
        if isinstance(extra_data_source, OpenApiExtraDataSource)
        else []
    )

    if schema_combinations and pool_combinations:
        # Round-robin merge: schema as base, pool wins for overlapping keys.
        n = max(len(schema_combinations), len(pool_combinations))
        pool_augmented = [
            _with_pool_values(
                operation,
                schema_combinations[i % len(schema_combinations)],
                pool_combinations[i % len(pool_combinations)],
            )
            for i in range(n)
        ]
        # Keep original schema combinations; append pool-augmented ones that differ.
        schema_combination_keys = {_dedup_key(c) for c in schema_combinations}
        all_combinations = [
            *schema_combinations,
            *(c for c in pool_augmented if _dedup_key(c) not in schema_combination_keys),
        ]
    elif schema_combinations:
        all_combinations = schema_combinations
    elif pool_combinations and fill_missing:
        all_combinations = [_with_complete_pool_body(operation, combination) for combination in pool_combinations]
    else:
        all_combinations = []

    all_combinations = _with_defaults(operation, all_combinations, fill_missing=fill_missing)
    # Pool values reach these cases through the combinations above; generation only fills what they leave unset.
    generation_feedback = replace(feedback, extra_data_source=None)

    return [
        openapi_cases(
            operation=operation,
            phase=TestPhase.EXAMPLES,
            feedback=generation_feedback,
            **merge_kwargs(combination, kwargs),
        ).map(serialize_components)
        for combination in all_combinations
    ]


def _with_pool_values(
    operation: OpenApiOperation, combination: dict[str, Any], pool_combination: dict[str, Any]
) -> dict[str, Any]:
    """`combination` with captured values on top; a captured field deep in the body keeps the example's other fields."""
    result = {key: dict(value) if isinstance(value, dict) else value for key, value in combination.items()}
    pool_body = pool_combination.get("body")
    if isinstance(pool_body, dict):
        example_body = result.get("body")
        body: dict[str, Any] = deepclone(example_body) if isinstance(example_body, dict) else {}
        _deep_merge_overlay(body, pool_body)
        if passes_validator(body, _make_example_validator(_body_schema(operation, pool_combination["media_type"]))):
            pool_combination = {**pool_combination, "body": body}
        else:
            # The captured fields cannot make a conforming body here, so the example's body goes as is.
            pool_combination = {
                key: value for key, value in pool_combination.items() if key not in ("body", "media_type")
            }
    return merge_kwargs(result, pool_combination)


def _body_schema(operation: OpenApiOperation, media_type: str) -> JsonSchema:
    body = operation.get_body_for_media_type(media_type)
    assert body is not None
    return body.validation_schema


def _with_complete_pool_body(operation: OpenApiOperation, combination: dict[str, Any]) -> dict[str, Any]:
    """`combination` with the body fields its captured values leave out drawn from the schema."""
    result = {key: dict(value) if isinstance(value, dict) else value for key, value in combination.items()}
    pool_body = result.get("body")
    if not isinstance(pool_body, dict):
        return result
    schema = _body_schema(operation, combination["media_type"])
    validator = _make_example_validator(schema)
    if passes_validator(pool_body, validator):
        return result
    drawn = _draw_object(schema, operation) if isinstance(schema, dict) else None
    if drawn is not None:
        _deep_merge_overlay(drawn, pool_body)
        if passes_validator(drawn, validator):
            result["body"] = drawn
            return result
    # Generation fills the body when the captured fields cannot make one that conforms.
    del result["body"], result["media_type"]
    return result


def _with_defaults(
    operation: OpenApiOperation, combinations: list[dict[str, Any]], *, fill_missing: bool
) -> list[dict[str, Any]]:
    """Fill what the combinations leave unset with schema defaults; a required parameter's default counts as an example."""
    parameter_defaults: dict[str, dict[str, Any]] = {}
    has_required_default = False
    for parameter, value in _iter_parameter_defaults(operation):
        parameter_defaults.setdefault(parameter.location.container_name, {})[parameter.name] = value
        has_required_default = has_required_default or parameter.is_required
    if not (combinations or fill_missing or has_required_default):
        return combinations
    needs_body = not combinations or any("body" not in combination for combination in combinations)
    body_default = (
        next(_extract_body_examples_from_schemas(operation, defaults_as_examples=True), None) if needs_body else None
    )
    if not combinations:
        if not (has_required_default or parameter_defaults or body_default is not None):
            return combinations
        combinations = [{}]
    filled = []
    for combination in combinations:
        # Pool values may back the combination's containers, so defaults go into copies.
        result = dict(combination)
        for container, values in parameter_defaults.items():
            result[container] = {**values, **combination.get(container, {})}
        if "body" not in result and body_default is not None:
            result.update(body=body_default.value, media_type=body_default.media_type)
        filled.append(result)
    return filled


def _iter_parameter_defaults(operation: OpenApiOperation) -> Generator[tuple[OpenApiParameter, Any], None, None]:
    for parameter in operation.iter_parameters():
        schema = parameter.validation_schema
        # A recursive schema stays behind a `$ref`, so its default goes unseen and a value is generated instead.
        if (
            isinstance(schema, dict)
            and "default" in schema
            and passes_validator(schema["default"], _make_example_validator(schema))
        ):
            yield parameter, schema["default"]


def _definition_subschemas(
    definition: dict[str, Any], *, merge_ref_siblings: bool
) -> list[tuple[dict[str, Any] | bool, Scope]]:
    """Every subschema the definition's own schema expands to, or nothing when it declares no schema."""
    if "schema" not in definition:
        return []
    schema = definition["schema"]
    return list(_expand_subschemas(schema, Scope(make_root_resolver(schema), (), merge_ref_siblings)))


def extract_top_level(
    operation: OpenApiOperation,
) -> Generator[Example, None, None]:
    """Extract top-level parameter examples from `examples` & `example` fields."""
    merge_ref_siblings = operation.schema.adapter.ref_siblings_apply
    responses = list(operation.responses.iter_examples())
    for parameter in operation.iter_parameters():
        expanded = _definition_subschemas(parameter.definition, merge_ref_siblings=merge_ref_siblings)
        definitions = [parameter.definition, *(expanded_schema for expanded_schema, _ in expanded)]
        param_validator: jsonschema_rs.Validator | None = _make_example_validator(parameter.validation_schema)
        for definition in definitions:
            if definition is parameter.definition:
                validator = param_validator
            else:
                # Check against this subschema: it rejects an `example` breaking its own `pattern`, and the full
                # combined schema would reject strings several branches accept.
                validator = _make_example_validator(definition)
            # Both keywords are accepted in every version, like body examples
            for example_keyword in dict.fromkeys((parameter.adapter.example_keyword, "example", "x-example")):
                if isinstance(definition, dict) and example_keyword in definition:
                    value = definition[example_keyword]
                    if passes_validator(value, validator):
                        yield ParameterExample(
                            container=parameter.location.container_name,
                            name=parameter.name,
                            value=value,
                        )
        container_keywords = dict.fromkeys((parameter.adapter.examples_container_keyword, "examples", "x-examples"))
        for container_keyword in container_keywords:
            if container_keyword in parameter.definition:
                for example_name, value in extract_named_inner_examples(
                    parameter.definition[container_keyword],
                    parameter.resolver or operation.schema.root_resolver,
                    operation.schema.time_budget,
                ):
                    if passes_validator(value, param_validator):
                        yield ParameterExample(
                            container=parameter.location.container_name,
                            name=parameter.name,
                            value=value,
                            example_name=example_name,
                        )
        for expanded_schema, scope in expanded:
            if not isinstance(expanded_schema, dict):
                continue
            # A oneOf/anyOf branch's examples are checked against that branch, like its `example` above.
            expanded_validator = _make_example_validator(expanded_schema)
            for container_keyword in container_keywords:
                for value in _iter_schema_examples(
                    expanded_schema.get(container_keyword), scope.resolver, operation.schema.time_budget
                ):
                    if passes_validator(value, expanded_validator) and _example_survives_float32(
                        value, expanded_schema
                    ):
                        yield ParameterExample(
                            container=parameter.location.container_name, name=parameter.name, value=value
                        )
        for value in find_matching_in_responses(responses, parameter.name):
            if passes_validator(value, param_validator):
                yield ParameterExample(container=parameter.location.container_name, name=parameter.name, value=value)
    for alternative in operation.body:
        body = cast(OpenApiBody, alternative)
        body_validator: jsonschema_rs.Validator | None = _make_example_validator(body.validation_schema)
        # A deeper value still goes on the wire as the whole body, so the body schema checks it; float32 is separate.
        declared_validator: jsonschema_rs.Validator | None = _make_example_validator(
            body.validation_schema, snap_float32=False
        )

        expanded = _definition_subschemas(body.definition, merge_ref_siblings=merge_ref_siblings)
        definitions = [body.definition, *(expanded_schema for expanded_schema, _ in expanded)]
        for definition in definitions:
            # Open API 2 also supports `example`
            for example_keyword in dict.fromkeys((body.adapter.example_keyword, "example")):
                if isinstance(definition, dict) and example_keyword in definition:
                    value = definition[example_keyword]
                    is_valid = (
                        passes_validator(value, body_validator)
                        if definition is body.definition
                        else passes_validator(value, declared_validator)
                        and _example_survives_float32(value, definition)
                    )
                    yield from _body_example(value, body, declared_validator, operation, is_valid=is_valid)
        if body.adapter.examples_container_keyword in body.definition:
            for value in extract_inner_examples(
                body.definition[body.adapter.examples_container_keyword],
                body.resolver or operation.schema.root_resolver,
                operation.schema.time_budget,
                media_type=body.media_type,
            ):
                is_valid = passes_validator(value, body_validator)
                yield from _body_example(value, body, declared_validator, operation, is_valid=is_valid)
        for expanded_schema, scope in expanded:
            if isinstance(expanded_schema, dict):
                container = expanded_schema.get(body.adapter.examples_container_keyword)
                for value in _iter_schema_examples(container, scope.resolver, operation.schema.time_budget):
                    is_valid = passes_validator(value, declared_validator) and _example_survives_float32(
                        value, expanded_schema
                    )
                    yield from _body_example(value, body, declared_validator, operation, is_valid=is_valid)


def _body_example(
    value: object,
    body: OpenApiBody,
    validator: jsonschema_rs.Validator | None,
    operation: APIOperation,
    *,
    is_valid: bool,
) -> Iterator[BodyExample]:
    if is_valid:
        yield BodyExample(value=value, media_type=body.media_type)
        return
    # An invalid example may only omit values, which generation can fill in.
    completed = _completed_body_example(value, body.validation_schema, validator, operation)
    if completed is not None:
        yield BodyExample(value=completed, media_type=body.media_type)


@overload
def _resolve_bundled(schema: dict[str, Any], scope: Scope) -> tuple[dict[str, Any], Scope]: ...  # pragma: no cover


@overload
def _resolve_bundled(schema: bool, scope: Scope) -> tuple[bool, Scope]: ...  # pragma: no cover


def _resolve_bundled(schema: dict[str, Any] | bool, scope: Scope) -> tuple[dict[str, Any] | bool, Scope]:
    """Resolve $ref if present."""
    if isinstance(schema, dict):
        reference = schema.get("$ref")
        if isinstance(reference, str):
            # Cut cycles: the target was walked once already, and an empty schema has no example.
            if reference in scope.path:
                return {}, scope

            try:
                resolver, resolved_schema = resolve_reference(scope.resolver, reference)
            except RefResolutionError as exc:
                raise UnresolvableReference(reference) from exc

            # OAS 3.1 applies `$ref` siblings, so merge them in to keep constraints like `minLength` and examples.
            if scope.merge_ref_siblings and isinstance(resolved_schema, dict):
                resolved_schema = scope.index.with_siblings(schema, resolved_schema)

            # An alias component is itself a `$ref`, so follow the chain to the schema it names.
            return _resolve_bundled(resolved_schema, replace(scope, resolver=resolver, path=(*scope.path, reference)))

    return schema, scope


def _expand_subschemas(
    schema: dict[str, Any] | bool, scope: Scope, expanded: Visits[bool] | None = None
) -> Generator[tuple[dict[str, Any] | bool, Scope], None, None]:
    """Expand schema and all its subschemas."""
    schema, scope = _resolve_bundled(schema, scope)

    if isinstance(schema, dict):
        # Alternatives may share a schema, and expanding it again only repeats it.
        expanded = Visits() if expanded is None else expanded
        if expanded.find(schema, scope):
            return
        expanded.record(schema, scope, True)
        yield schema, scope
        yield from _expand_composition(schema, scope, expanded)
    else:
        yield schema, scope


def _expand_composition(
    schema: dict[str, Any], scope: Scope, expanded: Visits[bool]
) -> Generator[tuple[dict[str, Any] | bool, Scope], None, None]:
    """Expand the composition keywords of an already resolved schema."""
    # An alternative may be composed itself, and its examples live at any depth
    for key in ("anyOf", "oneOf"):
        for subschema in schema.get(key, []):
            yield from _expand_subschemas(subschema, scope, expanded)

    if schema.get("allOf"):
        merged, merged_scope = _merge_all_of(schema, scope)
        yield merged, merged_scope
        yield from _expand_composition(merged, merged_scope, expanded)


def _extend_list_keyword(merged: dict[str, Any], key: str, value: Any) -> None:
    """Extend a list-valued keyword, ignoring wrongly typed containers on either side."""
    if not isinstance(value, list):
        return
    current = merged.get(key)
    if not isinstance(current, list):
        current = merged[key] = []
    current.extend(value)


def _update_properties(merged: dict[str, Any], value: Any) -> None:
    """Update `properties`, ignoring wrongly typed containers on either side."""
    if not isinstance(value, dict):
        return
    current = merged.get("properties")
    if not isinstance(current, dict):
        current = merged["properties"] = {}
    current.update(value)


def _merge_all_of(schema: dict[str, Any], scope: Scope) -> tuple[dict[str, Any], Scope]:
    """Merge all `allOf` members into a single schema, with the parent's own keywords on top."""
    result = scope.index.merged.find(schema, scope)
    if result is None:
        merged, merged_scope = _merge_members(schema, scope)
        followed = merged_scope.path[len(scope.path) :]
        result = scope.index.merged.record(schema, scope, (merged, merged_scope.resolver, followed))
    merged, resolver, followed = result
    return merged, replace(scope, resolver=resolver, path=(*scope.path, *followed))


def _merge_members(schema: dict[str, Any], scope: Scope) -> tuple[dict[str, Any], Scope]:
    first, expanded_scope = _resolve_bundled(schema["allOf"][0], scope)
    # Clone so merging leaves the original schema intact
    merged: dict[str, Any] = deepclone(first) if isinstance(first, dict) else {}

    for sub in schema["allOf"][1:]:
        if isinstance(sub, dict):
            sub, _ = _resolve_bundled(sub, scope)
            for key, value in sub.items():
                if key == "properties":
                    _update_properties(merged, value)
                elif key == "required":
                    _extend_list_keyword(merged, "required", value)
                elif key == "examples":
                    _extend_list_keyword(merged, "examples", value)
                elif key == "example":
                    _extend_list_keyword(merged, "examples", [value])
                else:
                    merged[key] = value

    parent_has_example = "example" in schema or "examples" in schema

    # The parent's examples were yielded already, so the merged ones would duplicate them
    if parent_has_example:
        merged.pop("example", None)
        merged.pop("examples", None)

    for key, value in schema.items():
        if key in ("allOf", "example", "examples", BUNDLE_STORAGE_KEY):
            # `allOf` is merged, parent examples were yielded, and bundled schemas would recurse forever
            continue
        elif key == "properties":
            _update_properties(merged, value)
        elif key == "required":
            _extend_list_keyword(merged, "required", value)
        else:
            merged[key] = value

    if merged.get("allOf"):
        # A member may inherit through `allOf` itself, and its properties belong in the same merge
        return _merge_members(merged, expanded_scope)

    return merged, expanded_scope


def _unpack_example_object(
    example: dict[str, Any], resolver: Resolver, time_budget: TimeBudget, *, media_type: str | None
) -> Generator[Any, None, None]:
    """Extract the value from a single OAS3 Example Object."""
    try:
        target = follow_example_references(example, resolver)
    except RefResolutionError as exc:
        reason = str(exc) if isinstance(exc.__cause__, RemoteDocumentError) else None
        raise UnresolvableReference(unresolvable_reference(exc), reason) from exc
    if isinstance(target, NotSet):
        return
    # A chain that ends on a bare value names that value as the example
    if not isinstance(target, dict):
        yield target
        return
    example = target
    value = example_object_value(example)
    if not isinstance(value, NotSet):
        yield value
    elif "externalValue" in example:
        try:
            # Report a warning if not available?
            yield load_external_example(example["externalValue"], time_budget)
        except requests.RequestException:
            pass
    elif "serializedValue" in example:
        serialized = example["serializedValue"]
        # Only a body's serialized form is the whole payload: a parameter's also includes its name and delimiters,
        # and a multipart one needs its boundary declared in a header
        if media_type is None or not isinstance(serialized, str) or media_types.is_multipart(media_type):
            return
        if not media_types.is_json_lenient(media_type):
            yield serialized.encode("utf-8")
            return
        # JSON text is read back into data, so it is checked against the schema like `dataValue`
        try:
            data = json.loads(serialized)
        except json.JSONDecodeError:
            return
        yield data
    elif example:
        yield example


def extract_inner_examples(
    examples: dict[str, Any] | list, resolver: Resolver, time_budget: TimeBudget, *, media_type: str | None = None
) -> Generator[Any, None, None]:
    """Extract exact examples values from the `examples` dictionary."""
    for _, value in extract_named_inner_examples(examples, resolver, time_budget, media_type=media_type):
        yield value


def _iter_schema_examples(container: object, resolver: Resolver, time_budget: TimeBudget) -> Generator[Any, None, None]:
    """Example values held by an `examples` container that sits inside a schema."""
    # A list is the JSON Schema form of raw values; a mapping is the Open API form of named Example Objects.
    if isinstance(container, dict):
        yield from extract_inner_examples(container, resolver, time_budget)
    elif isinstance(container, list):
        yield from container


def extract_named_inner_examples(
    examples: dict[str, Any] | list, resolver: Resolver, time_budget: TimeBudget, *, media_type: str | None = None
) -> Generator[tuple[str | None, Any], None, None]:
    """Extract exact example values together with their names."""
    if isinstance(examples, dict):
        for name, example in examples.items():
            if isinstance(example, dict):
                for value in _unpack_example_object(example, resolver, time_budget, media_type=media_type):
                    yield name, value
    elif isinstance(examples, list):
        for example in examples:
            if isinstance(example, dict):
                for value in _unpack_example_object(example, resolver, time_budget, media_type=media_type):
                    yield None, value
            else:
                yield None, example


_EXTERNAL_EXAMPLES: dict[str, bytes] = {}


def load_external_example(url: str, time_budget: TimeBudget) -> bytes:
    """Fetch the example an `externalValue` points to."""
    if url not in _EXTERNAL_EXAMPLES:
        with time_budget.limit_request(DEFAULT_RESPONSE_TIMEOUT) as timeout:
            response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        _EXTERNAL_EXAMPLES[url] = response.content
    return _EXTERNAL_EXAMPLES[url]


def extract_from_schemas(
    operation: OpenApiOperation,
) -> Generator[Example, None, None]:
    """Extract examples from parameters' schema definitions."""
    for parameter in operation.iter_parameters():
        for value in _iter_accepted_examples(operation, parameter.validation_schema):
            yield ParameterExample(container=parameter.location.container_name, name=parameter.name, value=value)
    yield from _extract_body_examples_from_schemas(operation, defaults_as_examples=False)


def _extract_body_examples_from_schemas(
    operation: OpenApiOperation, *, defaults_as_examples: bool
) -> Generator[BodyExample, None, None]:
    for alternative in operation.body:
        body = cast(OpenApiBody, alternative)
        for value in _iter_accepted_examples(
            operation, body.validation_schema, defaults_as_examples=defaults_as_examples
        ):
            yield BodyExample(value=value, media_type=body.media_type)


def _iter_accepted_examples(
    operation: OpenApiOperation, schema: JsonSchema, *, defaults_as_examples: bool = False
) -> Generator[Any, None, None]:
    """Examples declared in the schema, or built from its nested ones, that the schema accepts."""
    if isinstance(schema, bool):
        return
    # A value built from deeper examples goes on the wire as a whole, so the whole schema checks it.
    validator = _make_example_validator(schema, snap_float32=False)
    scope = Scope(make_root_resolver(schema), (), operation.schema.adapter.ref_siblings_apply)
    for example_keyword, examples_container_keyword in (("example", "examples"), ("x-example", "x-examples")):
        keys = (example_keyword, examples_container_keyword, *(("default",) if defaults_as_examples else ()))
        if not _mentions_any_key(schema, keys):
            continue
        walk = ExampleWalk(
            operation=operation,
            example_keyword=example_keyword,
            examples_container_keyword=examples_container_keyword,
            root_schema=schema,
            defaults_as_examples=defaults_as_examples,
        )
        accepted = (value for value in extract_from_schema(walk, schema, scope) if passes_validator(value, validator))
        yield from islice(accepted, MAX_EXAMPLES_PER_SCHEMA)


def _mentions_any_key(schema: dict[str, Any], keys: tuple[str, ...]) -> bool:
    # The walk may take exponentially many paths; one pass over the bundle, which holds each subschema once, skips it.
    return any(key in node for node in iter_objects(schema) for key in keys)


def _make_example_validator(schema: Any, *, snap_float32: bool = True) -> jsonschema_rs.Validator | None:
    # Float32-snap so spec examples that collapse once narrowed (e.g. `5e-324` under `exclusiveMinimum: 0`) are evicted.
    if not isinstance(schema, dict):
        return None
    # Sample values constrain nothing, and a YAML tag like `!!binary` can put a value there no validator accepts.
    if "example" in schema or "examples" in schema:
        schema = {key: value for key, value in schema.items() if key not in ("example", "examples")}
    try:
        return make_validator_for(snapped_float32_clone(schema) if snap_float32 else schema)
    except ValueError:
        return None


def _example_survives_float32(value: object, schema: Any) -> bool:
    """False only when float32 narrowing alone invalidates `value`."""
    snapped = snapped_float32_clone(schema)
    if snapped is schema:
        return True
    try:
        snapped_validator = make_validator_for(snapped)
        declared_validator = make_validator_for(schema)
    except jsonschema_rs.ValidationError:
        return True
    return passes_validator(value, snapped_validator) or not passes_validator(value, declared_validator)


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """`overlay` wins at every leaf, so a value the spec declares is never replaced by a generated one."""
    result = dict(base)
    for key, value in overlay.items():
        current = result.get(key)
        result[key] = _deep_merge(current, value) if isinstance(current, dict) and isinstance(value, dict) else value
    return result


# Failures that adding an omitted value can clear; anything else remains however the rest is filled in.
_COMPLETABLE_ERROR_KINDS = frozenset({"required", "anyOf", "oneOf"})


def _completed_body_example(
    value: object,
    validation_schema: Any,
    validator: jsonschema_rs.Validator | None,
    operation: APIOperation,
) -> dict[str, Any] | None:
    """The example with the values it omits drawn from the schema, or `None` when that still does not conform."""
    if not isinstance(value, dict) or validator is None or not isinstance(validation_schema, dict):
        return None
    # Drawing a whole body is expensive, so the cheap check for what cannot be salvaged comes first.
    try:
        if any(error.kind.name not in _COMPLETABLE_ERROR_KINDS for error in validator.iter_errors(value)):
            return None
    except ValueError:
        # `is_valid` tolerates a value outside the JSON types, but listing its errors raises on one.
        return None
    generated = _draw_object(validation_schema, operation)
    if generated is None:
        return None
    merged = _deep_merge(generated, value)
    return merged if passes_validator(merged, validator) else None


def _draw_object(validation_schema: dict[str, Any], operation: APIOperation) -> dict[str, Any] | None:
    config = operation.schema.config.generation_for(operation=operation, phase="examples")
    generated = _generate_single_example(validation_schema, config, operation.schema.adapter.jsonschema_validator_cls)
    return generated if isinstance(generated, dict) else None


@dataclass(slots=True)
class ExampleWalk:
    """State that stays fixed while one schema is walked for examples."""

    operation: OpenApiOperation
    example_keyword: str
    examples_container_keyword: str
    root_schema: dict[str, Any]
    defaults_as_examples: bool = False
    visits: Visits[list[Any]] = field(default_factory=Visits)


def _own_examples(walk: ExampleWalk, schema: dict[str, Any]) -> Generator[Any, None, None]:
    validation_schema = schema_with_bundle(schema, walk.root_schema)

    if walk.example_keyword in schema:
        candidate = schema[walk.example_keyword]
        if is_valid(candidate, validation_schema):
            yield candidate

    container = schema.get(walk.examples_container_keyword)
    if isinstance(container, list):
        for candidate in container:
            if is_valid(candidate, validation_schema):
                yield candidate


def _yield_examples_from_properties(
    walk: ExampleWalk, *, properties: dict[str, Any], required: set[str], scope: Scope
) -> Generator[Any, None, None]:
    variants: dict[str, list[Any]] = {}
    to_generate: dict[str, Any] = {}
    defaults: dict[str, Any] = {}

    for name, subschema in properties.items():
        if isinstance(subschema, dict) and subschema.get("$ref") in scope.path:
            # A cut cycle has no example; a required property draws from its own schema, as an empty one gives `null`.
            if name in required:
                to_generate[name] = subschema
            continue
        values: list[Any] = []
        seen: set[str] = set()
        for expanded_schema, expanded_scope in _expand_subschemas(subschema, scope):
            if isinstance(expanded_schema, bool):
                to_generate[name] = expanded_schema
                continue

            if (
                "default" in expanded_schema
                and name not in defaults
                and is_valid(expanded_schema["default"], schema_with_bundle(expanded_schema, walk.root_schema))
            ):
                defaults[name] = expanded_schema["default"]

            for value in _own_examples(walk, expanded_schema):
                seen.add(_dedup_key(value))
                values.append(value)
            # A composed property reaches the same nested examples through itself and through each of its alternatives
            for value in _nested_examples(walk, expanded_schema, expanded_scope):
                key = _dedup_key(value)
                if key not in seen:
                    seen.add(key)
                    values.append(value)

            if not values:
                to_generate[name] = expanded_schema
                continue

            variants[name] = values

    if variants or (walk.defaults_as_examples and defaults):
        # A documented default is often the only value a server is known to accept, so it beats a generated one.
        for name, value in defaults.items():
            variants.setdefault(name, [value])
        operation = walk.operation
        config = operation.schema.config.generation_for(operation=operation, phase="examples")
        for name, subschema in to_generate.items():
            if name in variants:
                continue
            if isinstance(subschema, dict):
                subschema = schema_with_bundle(subschema, walk.root_schema)
            generated = _generate_single_example(subschema, config, operation.schema.adapter.jsonschema_validator_cls)
            if generated is NOT_SET or not is_valid(generated, subschema):
                continue
            variants[name] = [generated]

        total_combinations = max(len(v) for v in variants.values())
        for idx in range(total_combinations):
            yield {name: values[idx % len(values)] for name, values in variants.items()}


def _required_names(schema: dict[str, Any]) -> set[str]:
    required = schema.get("required")
    # `required: true` on a schema is a common mistake that names no properties.
    return set(required) if isinstance(required, list) else set()


def _yield_examples_per_branch(
    walk: ExampleWalk,
    *,
    parent_properties: dict[str, Any],
    required: set[str],
    branches: list[dict[str, Any]],
    scope: Scope,
) -> Generator[Any, None, None]:
    # Identify which properties are used by at least one branch
    names_by_branch: list[set[str]] = []
    for branch in branches:
        props = set(branch.get("properties", {}).keys())
        required_names = _required_names(branch)
        names_by_branch.append(props | required_names)

    all_branch_names: set[str] = set().union(*names_by_branch)
    alternatives: list[list[Any]] = []

    for branch_idx, branch in enumerate(branches):
        branch_names = names_by_branch[branch_idx]
        branch_own = branch.get("properties", {})

        # Active: parent properties shared (not used by any branch) OR used by this branch
        active: dict[str, Any] = {
            name: sub for name, sub in parent_properties.items() if name not in all_branch_names or name in branch_names
        }
        # Add branch-only properties (defined in the branch, not in parent)
        for name, sub in branch_own.items():
            if name not in parent_properties:
                active[name] = sub

        values = _yield_examples_from_properties(
            walk,
            properties=active,
            required=required | _required_names(branch),
            scope=scope,
        )
        alternatives.append(list(values))
    yield from _all_alternatives(alternatives)


def _all_alternatives(alternatives: list[list[Any]]) -> Iterator[Any]:
    """Examples of every alternative, in turns when there are too many to keep, so that none is left out."""
    if sum(map(len, alternatives)) <= MAX_EXAMPLES_PER_SCHEMA:
        return chain.from_iterable(alternatives)
    turns = zip_longest(*alternatives, fillvalue=NOT_SET)
    return (value for turn in turns for value in turn if not isinstance(value, NotSet))


def _nested_examples(walk: ExampleWalk, schema: dict[str, Any], scope: Scope) -> list[Any]:
    """Examples of a schema inside the walked one, extracted once however many ways lead to it."""
    values = walk.visits.find(schema, scope)
    if values is None:
        values = list(islice(extract_from_schema(walk, schema, scope), MAX_EXAMPLES_PER_SCHEMA))
        walk.visits.record(schema, scope, values)
    return values


def extract_from_schema(walk: ExampleWalk, schema: dict[str, Any], scope: Scope) -> Generator[Any, None, None]:
    """Extract all examples from a single schema definition."""
    # This implementation supports only `properties`, `items`, and their `allOf` / `oneOf` / `anyOf` compositions
    schema, scope = _resolve_bundled(schema, scope)

    properties_to_process = schema.get("properties")
    if not isinstance(properties_to_process, dict):
        properties_to_process = {}

    if schema.get("allOf"):
        merged, merged_scope = _merge_all_of(schema, scope)
        if isinstance(merged.get("properties"), dict):
            properties_to_process = merged["properties"]
            # Keep the merged references on the path, or a cycle through `allOf` members alone goes unnoticed.
            scope = merged_scope

    # Required fields missing from `properties` get a non-null schema, so a value is generated for each.
    required = _required_names(schema)
    required_missing = [f for f in required if f not in properties_to_process]
    if required_missing:
        properties_to_process = {
            **properties_to_process,
            **{f: {"not": {"type": "null"}} for f in required_missing},
        }

    if properties_to_process:
        # Detect top-level oneOf/anyOf branches for per-branch generation
        branches = [
            branch for keyword in ("oneOf", "anyOf") for branch in schema.get(keyword, []) if isinstance(branch, dict)
        ]

        if branches:
            values = _yield_examples_per_branch(
                walk,
                parent_properties=properties_to_process,
                required=required,
                branches=branches,
                scope=scope,
            )
        else:
            values = _yield_examples_from_properties(
                walk,
                properties=properties_to_process,
                required=required,
                scope=scope,
            )
        for value in values:
            if all(f in value for f in required):
                yield value

    elif "items" in schema and isinstance(schema["items"], dict):
        # Each inner value should be wrapped in an array, respecting minItems
        min_items = schema.get("minItems", 1)
        length = max(min_items, 1)
        for expanded_schema, _ in _expand_subschemas(schema["items"], scope):
            if isinstance(expanded_schema, dict):
                for value in _own_examples(walk, expanded_schema):
                    yield [value] * length
        for value in _nested_examples(walk, schema["items"], scope):
            yield [value] * length

    else:
        # A purely composed schema holds its property examples inside each alternative
        yield from _all_alternatives(
            [
                _nested_examples(walk, branch, scope)
                for keyword in ("oneOf", "anyOf")
                for branch in schema.get(keyword, [])
                if isinstance(branch, dict)
            ]
        )


def _generate_single_example(
    schema: dict[str, Any],
    generation_config: GenerationConfig,
    validator_cls: type[jsonschema_rs.Validator],
) -> Any:
    # A schema with no values to draw from contributes nothing rather than a value it does not accept.
    try:
        strategy = _canonical_strategy(schema, generation_config, validator_cls)
        return examples.generate_one(strategy)
    except (
        InvalidSchema,
        InvalidArgument,
        Unsatisfiable,
        RefResolutionError,
        jsonschema_rs.ValidationError,
        jsonschema_rs.ReferencingError,
    ):
        return NOT_SET


def produce_combinations(examples: list[Example]) -> Generator[dict[str, Any], None, None]:
    """Generate a minimal set of combinations for the given list of parameters."""
    # Split regular parameters & body variants first
    parameters: dict[str, dict[str, list[tuple[str | None, Any]]]] = {}
    bodies: dict[str, list] = {}
    for example in examples:
        if isinstance(example, ParameterExample):
            container_examples = parameters.setdefault(example.container, {})
            parameter_examples = container_examples.setdefault(example.name, [])
            parameter_examples.append((example.example_name, example.value))
        else:
            values = bodies.setdefault(example.media_type, [])
            values.append(example.value)

    if bodies:
        parameter_combinations = list(_produce_parameter_combinations(parameters)) if parameters else [{}]
        body_combinations = [
            {"media_type": media_type, "body": value} for media_type, values in bodies.items() for value in values
        ]
        for idx in range(max(len(parameter_combinations), len(body_combinations))):
            yield {
                **body_combinations[idx % len(body_combinations)],
                **parameter_combinations[idx % len(parameter_combinations)],
            }
    elif parameters:
        yield from _produce_parameter_combinations(parameters)


def _produce_parameter_combinations(
    parameters: dict[str, dict[str, list[tuple[str | None, Any]]]],
) -> Generator[dict[str, Any], None, None]:
    parameters = _align_shared_example_names(parameters)
    total_combinations = max(
        len(variants) for container_variants in parameters.values() for variants in container_variants.values()
    )
    for idx in range(total_combinations):
        yield {
            container: {
                name: parameter_variants[idx % len(parameter_variants)][1]
                for name, parameter_variants in container_variants.items()
            }
            for container, container_variants in parameters.items()
        }


def _align_shared_example_names(
    parameters: dict[str, dict[str, list[tuple[str | None, Any]]]],
) -> dict[str, dict[str, list[tuple[str | None, Any]]]]:
    """Line up equally-named examples so positional pairing puts them in the same request."""
    occurrences: Counter[str] = Counter()
    for container_variants in parameters.values():
        for variants in container_variants.values():
            occurrences.update(list(dict.fromkeys(name for name, _ in variants if name is not None)))
    shared: dict[str | None, int] = {
        name: index for index, name in enumerate(name for name, count in occurrences.items() if count > 1)
    }
    if not shared:
        return parameters
    # Unshared examples keep their relative order behind the shared ones.
    return {
        container: {
            name: sorted(variants, key=lambda variant: shared.get(variant[0], len(shared)))
            for name, variants in container_variants.items()
        }
        for container, container_variants in parameters.items()
    }

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Protocol

from schemathesis.core.error_feedback.store import (
    BoundDirection,
    DateTimeShape,
    DateTimeShapePayload,
    EnumPayload,
    ErrorFeedbackStore,
    FormatPayload,
    NumericBoundPayload,
    Observation,
    ObservationKind,
    ParameterPath,
    PatternPayload,
    SizeBoundPayload,
    TypeMismatchPayload,
)
from schemathesis.core.jsonschema import BUNDLE_STORAGE_KEY, matches_pattern, maybe_resolve_bundled, resolve_bundled_ref
from schemathesis.core.jsonschema.patterns import is_valid_python_regex, normalize_regex
from schemathesis.core.jsonschema.types import ALL_TYPES, JsonSchema, get_type
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.registries import Registry
from schemathesis.core.transforms import deepclone, is_array_index
from schemathesis.specs.openapi.adapter.protocol import is_draft_2020_12
from schemathesis.specs.openapi.converter import INTEGER_FORMAT_BOUNDS

if TYPE_CHECKING:
    from schemathesis.specs.openapi.schemas import OpenApiOperation


class Adjustment(Protocol):
    """Mutates a schema per server-error observations; `apply` gets only observations whose `kind` is in `handles`."""

    handles: frozenset[ObservationKind]

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        """Mutate `schema` in place or return a replacement."""
        ...  # pragma: no cover


ADJUSTMENTS: Registry[type[Adjustment]] = Registry()


def apply_adjustments(
    *,
    operation: OpenApiOperation,
    location: ParameterLocation,
    schema: JsonSchema,
    store: ErrorFeedbackStore,
) -> JsonSchema:
    """Run every registered adjustment over `schema` in turn, each with the observations its `handles` matches."""
    observations = store.observations(operation_label=operation.label, location=location)
    if not observations:
        return schema
    # Single clone shared across all adjustments.
    current: JsonSchema = deepclone(schema) if isinstance(schema, dict) else schema
    for adjustment_cls in ADJUSTMENTS.get_all():
        adjustment = adjustment_cls()
        relevant = tuple(o for o in observations if o.kind in adjustment.handles)
        if not relevant:
            continue
        current = adjustment.apply(
            operation=operation,
            location=location,
            schema=current,
            observations=relevant,
        )
    return current


def _forbids_path(
    schema: dict[str, Any], path: ParameterPath, bundled: object, visited: dict[tuple[int, ParameterPath], bool]
) -> bool:
    """Whether no value valid against `schema` can hold `path`, because a closed object on the way omits its key."""
    if not path:
        return False
    schema = resolve_bundled_ref(schema, bundled)
    key = (id(schema), path)
    if key not in visited:
        # A schema that reaches itself through its own branches adds nothing on the second visit.
        visited[key] = False
        visited[key] = _closes_path(schema, path, bundled, visited)
    return visited[key]


def _closes_path(
    schema: dict[str, Any], path: ParameterPath, bundled: object, visited: dict[tuple[int, ParameterPath], bool]
) -> bool:
    # A value satisfies one member of every group, so a group whose members all forbid the path forbids it.
    return _closes_key(schema, path[0], bundled) or any(
        all(_forbids_path(member, member_path, bundled, visited) for member, member_path in group)
        for group in _path_groups(schema, path)
    )


def _closes_key(schema: dict[str, Any], step: str | int, bundled: object) -> bool:
    """Whether `schema` itself rejects an object holding the key `step`."""
    if not isinstance(step, str):
        return False
    if schema.get("additionalProperties") is False and not _names_property(schema, step):
        return True
    return schema.get("unevaluatedProperties") is False and not _declares_name(schema, step, bundled)


def _path_groups(schema: dict[str, Any], path: ParameterPath) -> list[list[tuple[dict[str, Any], ParameterPath]]]:
    """Subschemas a value at `schema` must hold `path` against, grouped so that each group needs one of its members.

    The property takes the rest of `path`, each `allOf` branch all of it; `oneOf`/`anyOf` branches form one group.
    """
    step, rest = path[0], path[1:]
    properties = schema.get("properties")
    declared = properties.get(step) if isinstance(step, str) and isinstance(properties, dict) else None
    groups = [[(declared, rest)]] if rest and isinstance(declared, dict) else []
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        groups.extend([(branch, path)] for branch in all_of if isinstance(branch, dict))
    for keyword in ("oneOf", "anyOf"):
        branches = schema.get(keyword)
        # A boolean branch is never inspected, so its group cannot be trusted to forbid the path.
        if isinstance(branches, list) and branches and all(isinstance(branch, dict) for branch in branches):
            groups.append([(branch, path) for branch in branches])
    return groups


def _names_property(schema: dict[str, Any], name: str) -> bool:
    """Whether `name` is in `properties` of `schema` or matches one of its `patternProperties` patterns."""
    properties = schema.get("properties")
    if isinstance(properties, dict) and name in properties:
        return True
    patterns = schema.get("patternProperties")
    return isinstance(patterns, dict) and any(
        isinstance(pattern, str) and matches_pattern(pattern)(name) for pattern in patterns
    )


def _declares_name(schema: dict[str, Any], name: str, bundled: object) -> bool:
    """Whether `schema` or a branch it composes names `name` through `properties` or `patternProperties`."""
    return any(_names_property(candidate, name) for candidate in _composed_schemas(schema, bundled, set()))


def _composed_schemas(schema: dict[str, Any], bundled: object, seen: set[int]) -> Iterator[dict[str, Any]]:
    """`schema` and every schema its `allOf`/`oneOf`/`anyOf` branches reach, each once."""
    schema = resolve_bundled_ref(schema, bundled)
    key = id(schema)
    if key in seen:
        return
    seen.add(key)
    yield schema
    for branch in _composed_branches(schema):
        yield from _composed_schemas(branch, bundled, seen)


def _composed_branches(schema: dict[str, Any]) -> list[dict[str, Any]]:
    branches: list[dict[str, Any]] = []
    for keyword in ("allOf", "oneOf", "anyOf"):
        value = schema.get(keyword)
        if isinstance(value, list):
            branches.extend(branch for branch in value if isinstance(branch, dict))
    return branches


def _targets_allowing_path(
    location: ParameterLocation,
    root: dict[str, Any],
    targets: list[dict[str, Any]],
    path: ParameterPath,
    bundled: object,
) -> list[dict[str, Any]]:
    """The `targets` that a valid value can extend along `path`, or none when the container as a whole forbids it."""
    if _forbids_path(_container_as_declared(root, location), path, bundled, {}):
        return []
    # The root was just checked as the container.
    return [target for target in targets if target is root or not _forbids_path(target, path, bundled, {})]


def _container_as_declared(root: dict[str, Any], location: ParameterLocation) -> dict[str, Any]:
    if location is ParameterLocation.BODY:
        return root
    # Parameter containers are closed only to keep generation to declared parameters; servers may require others.
    return {key: value for key, value in root.items() if key != "additionalProperties"}


def _require_unless_closed(obj: dict[str, Any], leaf: str, bundled: object) -> None:
    """Mark `leaf` as required on `obj` unless `obj` forbids it as an undeclared property."""
    if not _forbids_path(obj, (leaf,), bundled, {}):
        _ensure_required_in_object(obj, leaf)


def _is_object_schema(schema: dict[str, Any]) -> bool:
    # Without `type`, `properties` or `required` mark an object.
    if "type" in schema:
        return "object" in get_type(schema)
    return "properties" in schema or "required" in schema


def _collect_object_targets(schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Root + every object branch of `oneOf`/`anyOf`/`allOf` worth descending into."""
    schema = maybe_resolve_bundled(schema)
    targets: list[dict[str, Any]] = []
    if _is_object_schema(schema):
        targets.append(schema)
    for keyword in ("oneOf", "anyOf", "allOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict) and _is_object_schema(branch):
                    targets.append(branch)
    return targets


def _collect_property_names_through_all_of(schema: dict[str, Any], bundled: object, seen: set[int]) -> tuple[str, ...]:
    schema = resolve_bundled_ref(schema, bundled)
    schema_id = id(schema)
    if schema_id in seen:
        return ()
    seen.add(schema_id)

    properties = schema.get("properties")
    names = tuple(properties) if isinstance(properties, dict) else ()
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        for branch in all_of:
            if isinstance(branch, dict):
                names += _collect_property_names_through_all_of(branch, bundled, seen)
    return names


def _ensure_required_in_object(obj: dict[str, Any], leaf: str) -> None:
    """Mark `leaf` as required on `obj`, injecting a non-blank string property when absent."""
    properties = obj.setdefault("properties", {})
    existing_required = obj.get("required")
    required = existing_required if isinstance(existing_required, list) else []

    prop = properties.get(leaf)
    if not isinstance(prop, dict):
        # Absent or a boolean schema: the server requires a real value, so install a non-blank string.
        properties[leaf] = {"type": "string", "minLength": 1}
    elif "string" in get_type(prop):
        # Tighten strings only; never coerce a declared non-string type.
        current = prop.get("minLength")
        if not isinstance(current, int) or current < 1:
            prop["minLength"] = 1

    if leaf not in required:
        required = [*required, leaf]
    obj["required"] = required


def _walk_and_apply(schema: dict[str, Any], path: ParameterPath, bundled: object) -> None:
    """Mark the leaf of `path` as required, creating missing objects only on paths without array steps.

    An array step needs a declared `items` schema, as the element shape is unknown.
    """
    if not path or not isinstance(path[-1], str):
        return
    *prefix, leaf = path
    assert isinstance(leaf, str)
    if any(isinstance(step, int) for step in prefix):
        for target in _walk_to_properties(schema, tuple(prefix), bundled):
            _require_unless_closed(target, leaf, bundled)
        return
    current = schema
    for step in prefix:
        assert isinstance(step, str)
        properties = current.setdefault("properties", {})
        nested = properties.get(step)
        if not isinstance(nested, dict):
            nested = {"type": "object", "properties": {}}
            properties[step] = nested
        current = resolve_bundled_ref(nested, bundled)
    _ensure_required_in_object(current, leaf)


# Length keywords per container type, mirroring Bean Validation `@Size`/`@Length`; other types have none.
_SIZE_KEYWORDS: dict[str, tuple[str, str]] = {
    "string": ("minLength", "maxLength"),
    "array": ("minItems", "maxItems"),
    "object": ("minProperties", "maxProperties"),
}


def _apply_size_bound_to_property(prop: dict[str, Any], payload: SizeBoundPayload) -> None:
    """Layer min/max keywords onto `prop` for every applicable schema type."""
    for prop_type in get_type(prop):
        keywords = _SIZE_KEYWORDS.get(prop_type)
        if keywords is None:
            continue
        min_keyword, max_keyword = keywords
        # Tighter wins: a server bound overrides only a looser declared one, so user constraints stay intact.
        if payload.min is not None:
            existing_min = prop.get(min_keyword)
            if not isinstance(existing_min, int) or payload.min > existing_min:
                prop[min_keyword] = payload.min
        if payload.max is not None:
            existing_max = prop.get(max_keyword)
            if not isinstance(existing_max, int) or payload.max < existing_max:
                prop[max_keyword] = payload.max


def _walk_to_property(
    schema: dict[str, Any], path: ParameterPath, bundled: object
) -> tuple[ParameterPath, dict[str, Any]] | None:
    """Descend `schema` along `path`; return the path with array steps as integers and the first leaf prop dict."""
    typed_path, leaves = _walk(schema, path, bundled)
    return (typed_path, leaves[0]) if leaves else None


def _walk_to_properties(schema: dict[str, Any], path: ParameterPath, bundled: object) -> list[dict[str, Any]]:
    """Descend `schema` along `path`; return every leaf prop dict a value at that path must satisfy."""
    return _walk(schema, path, bundled)[1]


def _walk(schema: dict[str, Any], path: ParameterPath, bundled: object) -> tuple[ParameterPath, list[dict[str, Any]]]:
    """Descend `schema` along `path`, returning the path with array steps as integers and the leaves it reaches.

    A step follows `properties` and branches declaring it; a digit step no node declares follows `items`.
    """
    if not path:
        return path, []
    current = [resolve_bundled_ref(schema, bundled)]
    typed_path: list[str | int] = []
    for step in path:
        name = str(step)
        found = [prop for node in current for prop in _declared_properties(node, name, bundled, set())]
        if found:
            typed_path.append(name)
        elif isinstance(step, int) or is_array_index(step):
            found = [node["items"] for node in current if isinstance(node.get("items"), dict)]
            typed_path.append(int(step))
        else:
            typed_path.append(step)
        # Branches sharing one component resolve to the same dict; keep it once.
        current = list({id(leaf): leaf for leaf in (resolve_bundled_ref(nested, bundled) for nested in found)}.values())
    return tuple(typed_path), current


def _declared_properties(node: dict[str, Any], name: str, bundled: object, seen: set[int]) -> list[dict[str, Any]]:
    node = resolve_bundled_ref(node, bundled)
    if id(node) in seen:
        return []
    seen.add(id(node))
    properties = node.get("properties")
    declared = properties.get(name) if isinstance(properties, dict) else None
    if isinstance(declared, dict):
        return [declared]
    # Any `oneOf`/`anyOf` branch may match, so each declaring branch gets the constraint; `allOf` repeats are harmless.
    found = []
    for keyword in ("allOf", "oneOf", "anyOf"):
        branches = node.get(keyword)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict):
                    found.extend(_declared_properties(branch, name, bundled, seen))
    return found


def _apply_format_to_property(prop: dict[str, Any], name: str) -> None:
    """Set `format: <name>` on a string property when none is already declared."""
    if "string" not in get_type(prop):
        return
    if "format" in prop:
        return
    prop["format"] = name


@ADJUSTMENTS.register
class FormatAdjustment:
    """Set the `format` a 4xx reveals on string properties that declare none."""

    handles = frozenset({ObservationKind.FORMAT})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        targets = _collect_object_targets(schema)
        if not targets:
            return schema

        for observation in observations:
            assert isinstance(observation.payload, FormatPayload)
            for target in targets:
                for prop in _walk_to_properties(target, observation.parameter_path, schema.get(BUNDLE_STORAGE_KEY)):
                    _apply_format_to_property(prop, observation.payload.name)

        return schema


@ADJUSTMENTS.register
class SizeBoundAdjustment:
    """Apply server-reported `@Size`/`@Length` bounds to declared properties; missing ones are not created."""

    handles = frozenset({ObservationKind.SIZE_BOUND})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        targets = _collect_object_targets(schema)
        if not targets:
            return schema

        for observation in observations:
            assert isinstance(observation.payload, SizeBoundPayload)
            for target in targets:
                for prop in _walk_to_properties(target, observation.parameter_path, schema.get(BUNDLE_STORAGE_KEY)):
                    _apply_size_bound_to_property(prop, observation.payload)

        return schema


def _coerce_numeric_bound(value: int | float, types: list[str]) -> int | float:
    """Emit integers when the property is integer-typed and the bound is integral."""
    if "integer" in types and "number" not in types and isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _apply_numeric_bound_to_property(
    prop: dict[str, Any],
    payload: NumericBoundPayload,
    *,
    is_2020_12: bool,
) -> None:
    """Write one numeric bound onto `prop`; skip when an existing constraint covers this direction."""
    types = get_type(prop)
    items = prop.get("items")
    if "array" in types and isinstance(items, dict):
        # A repeated parameter is reported under its own name while the bound constrains each element.
        _apply_numeric_bound_to_property(items, payload, is_2020_12=is_2020_12)
        return
    if "number" not in types and "integer" not in types:
        return
    bound = _coerce_numeric_bound(payload.bound, types)
    format = prop.get("format")
    format_bounds = INTEGER_FORMAT_BOUNDS.get(format) if "integer" in types and isinstance(format, str) else None
    if payload.direction is BoundDirection.MIN:
        # A bound equal to the integer format's width came from `format`, so the server's bound is sharper.
        synthetic = format_bounds is not None and prop.get("minimum") == format_bounds[0]
        if not synthetic and ("minimum" in prop or "exclusiveMinimum" in prop):
            return
        if is_2020_12 and payload.exclusive:
            prop["exclusiveMinimum"] = bound
        else:
            prop["minimum"] = bound
            if payload.exclusive:
                prop["exclusiveMinimum"] = True
    else:
        synthetic = format_bounds is not None and prop.get("maximum") == format_bounds[1]
        if not synthetic and ("maximum" in prop or "exclusiveMaximum" in prop):
            return
        if is_2020_12 and payload.exclusive:
            prop["exclusiveMaximum"] = bound
        else:
            prop["maximum"] = bound
            if payload.exclusive:
                prop["exclusiveMaximum"] = True


@ADJUSTMENTS.register
class NumericBoundAdjustment:
    """Apply server-reported numeric bounds, picking the keyword shape from the operation's draft."""

    handles = frozenset({ObservationKind.NUMERIC_BOUND})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        targets = _collect_object_targets(schema)
        if not targets:
            return schema

        is_2020_12 = is_draft_2020_12(operation.schema.adapter)
        for observation in observations:
            assert isinstance(observation.payload, NumericBoundPayload)
            for target in targets:
                for prop in _walk_to_properties(target, observation.parameter_path, schema.get(BUNDLE_STORAGE_KEY)):
                    _apply_numeric_bound_to_property(prop, observation.payload, is_2020_12=is_2020_12)

        return schema


def _apply_pattern_to_property(prop: dict[str, Any], regex: str) -> None:
    """Write `pattern: <regex>` on a string property when none is already declared."""
    if "string" not in get_type(prop):
        return
    if "pattern" in prop:
        return
    # Python accepts `\A`/`\Z` but the validator does not, so those anchors get translated too.
    needs_translation = not is_valid_python_regex(regex) or regex.startswith("\\A") or regex.endswith("\\Z")
    if not needs_translation:
        prop["pattern"] = regex
        return
    translated = normalize_regex(regex)
    if translated is not None:
        prop["pattern"] = translated


@ADJUSTMENTS.register
class PatternAdjustment:
    """Inject `pattern` onto string properties when the server reveals it via `@Pattern` 4xx."""

    handles = frozenset({ObservationKind.PATTERN})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        targets = _collect_object_targets(schema)
        if not targets:
            return schema

        for observation in observations:
            assert isinstance(observation.payload, PatternPayload)
            for target in targets:
                for prop in _walk_to_properties(target, observation.parameter_path, schema.get(BUNDLE_STORAGE_KEY)):
                    _apply_pattern_to_property(prop, observation.payload.regex)

        return schema


# Formats of the standard `java.time`, `java.net` and `java.util` types; unknown types are skipped.
_JAVA_TYPE_TO_FORMAT: dict[str, str] = {
    "java.time.LocalDate": "date",
    "java.time.Instant": "date-time",
    "java.time.OffsetDateTime": "date-time",
    "java.time.ZonedDateTime": "date-time",
    "java.util.Date": "date-time",
    "java.util.UUID": "uuid",
    "java.net.URI": "uri",
    "java.net.URL": "uri",
}


# `LocalDateTime` refuses the zone every `date-time` value carries, and no standard format describes a zoneless one.
# Days stop at 28, so every month accepts them; Java's `yyyy` has no year 0.
LOCAL_DATE_TIME_PATTERN = (
    "^[1-9][0-9]{3}-(0[1-9]|1[0-2])-(0[1-9]|1[0-9]|2[0-8])T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$"
)
SPACED_LOCAL_DATE_TIME_PATTERN = LOCAL_DATE_TIME_PATTERN.replace("T", " ")
# The error reveals neither the order nor the separators: both leading numbers fit a day and a month, and every
# common separator is tried.
_DAY_FIRST_DATE = (
    "("
    + "|".join(
        f"(0[1-9]|1[0-2]){separator}(0[1-9]|1[0-2]){separator}[1-9][0-9]{{3}}" for separator in ("-", "/", "[.]")
    )
    + ")"
)
DAY_FIRST_DATE_PATTERN = f"^{_DAY_FIRST_DATE}$"
DAY_FIRST_DATE_TIME_PATTERN = f"^{_DAY_FIRST_DATE}[ T]?([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$"


_DATE_TIME_SHAPE_KEYWORDS: dict[DateTimeShape, dict[str, str]] = {
    DateTimeShape.DATE: {"format": "date"},
    DateTimeShape.ZONELESS: {"pattern": LOCAL_DATE_TIME_PATTERN},
    DateTimeShape.ZONELESS_SPACED: {"pattern": SPACED_LOCAL_DATE_TIME_PATTERN},
    DateTimeShape.DAY_FIRST_DATE: {"pattern": DAY_FIRST_DATE_PATTERN},
    DateTimeShape.DAY_FIRST_DATE_TIME: {"pattern": DAY_FIRST_DATE_TIME_PATTERN},
}


def _apply_date_time_shape(prop: dict[str, Any], shape: DateTimeShape) -> None:
    """Restrict a string property to `shape`, replacing a declared `date-time`."""
    # A server that wants the day first refuses ISO dates too.
    replaced = ("date-time", "date") if shape is DateTimeShape.DAY_FIRST_DATE else ("date-time",)
    if "string" not in get_type(prop) or prop.get("format", "date-time") not in replaced:
        return
    # The default for `LocalDateTime` yields to the shape an error reveals; any other pattern is the schema's own.
    if prop.get("pattern", LOCAL_DATE_TIME_PATTERN) != LOCAL_DATE_TIME_PATTERN:
        return
    prop.pop("format", None)
    prop.pop("pattern", None)
    prop.update(_DATE_TIME_SHAPE_KEYWORDS[shape])


_JSON_SCHEMA_TYPES = frozenset(ALL_TYPES)


def _apply_type_correction(prop: dict[str, Any], type_name: str) -> None:
    """Rewrite scalar `type` when it disagrees with the server-reported one; skip composed and structural types."""
    if "anyOf" in prop or "oneOf" in prop or "allOf" in prop:
        return
    declared = prop.get("type")
    # Read the raw `type`: `get_type` cannot tell a missing `type` from an explicit list.
    if isinstance(declared, list):
        return  # explicitly composed
    # A scalar rewrite would orphan `properties` or `items`, so the mismatch stays.
    if declared in ("object", "array"):
        return
    if declared == type_name:
        return  # already matches
    prop["type"] = type_name


@ADJUSTMENTS.register
class TypeMismatchAdjustment:
    """Apply type mismatches: JSON Schema type names correct `type`; Java types map to `format` or `pattern`."""

    handles = frozenset({ObservationKind.TYPE_MISMATCH})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        targets = _collect_object_targets(schema)
        if not targets:
            return schema

        for observation in observations:
            assert isinstance(observation.payload, TypeMismatchPayload)
            type_name = observation.payload.type_name
            for target in targets:
                for prop in _walk_to_properties(target, observation.parameter_path, schema.get(BUNDLE_STORAGE_KEY)):
                    if type_name in _JSON_SCHEMA_TYPES:
                        _apply_type_correction(prop, type_name)
                    elif type_name == "java.time.LocalDateTime":
                        _apply_date_time_shape(prop, DateTimeShape.ZONELESS)
                    else:
                        format_name = _JAVA_TYPE_TO_FORMAT.get(type_name)
                        if format_name is not None:
                            _apply_format_to_property(prop, format_name)

        return schema


@ADJUSTMENTS.register
class DateTimeShapeAdjustment:
    """Replace `date-time` with the shape a date-time parse error reveals."""

    # Registered after the type mismatches, whose default for `LocalDateTime` it overrides.
    handles = frozenset({ObservationKind.DATE_TIME_SHAPE})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        targets = _collect_object_targets(schema)
        if not targets:
            return schema

        for observation in observations:
            assert isinstance(observation.payload, DateTimeShapePayload)
            for target in targets:
                for prop in _walk_to_properties(target, observation.parameter_path, schema.get(BUNDLE_STORAGE_KEY)):
                    _apply_date_time_shape(prop, observation.payload.shape)

        return schema


def _apply_enum_to_property(prop: dict[str, Any], values: tuple[str, ...]) -> None:
    """Set `enum: [...]` on a string property when none is already declared."""
    if "string" not in get_type(prop):
        return
    if "enum" in prop:
        return
    prop["enum"] = list(values)


@ADJUSTMENTS.register
class EnumAdjustment:
    """Inject `enum` from a Jackson enum-deserialization message onto the resolved property."""

    handles = frozenset({ObservationKind.ENUM})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        targets = _collect_object_targets(schema)
        if not targets:
            return schema

        for observation in observations:
            assert isinstance(observation.payload, EnumPayload)
            for target in targets:
                for prop in _walk_to_properties(target, observation.parameter_path, schema.get(BUNDLE_STORAGE_KEY)):
                    _apply_enum_to_property(prop, observation.payload.values)

        return schema


@ADJUSTMENTS.register
class RequiredFieldAdjustment:
    """Mark fields the server calls mandatory as `required` with `minLength: 1`, in the root and every object branch.

    An object that forbids undeclared properties never gains one.
    """

    handles = frozenset({ObservationKind.MUST_NOT_BE_BLANK})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        targets = _collect_object_targets(schema)
        if not targets:
            return schema

        bundled = schema.get(BUNDLE_STORAGE_KEY)
        root = maybe_resolve_bundled(schema)
        for observation in observations:
            path = observation.parameter_path
            for target in _targets_allowing_path(location, root, targets, path, bundled):
                _walk_and_apply(target, path, bundled)

        return schema


@ADJUSTMENTS.register
class UnexpectedPropertyAdjustment:
    """Drop properties the server reported as unrecognized; closed body and query schemas then never send them."""

    handles = frozenset({ObservationKind.UNEXPECTED_PROPERTY})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        targets = _collect_object_targets(schema)
        if not targets:
            return schema

        for observation in observations:
            # Unexpected-property observations always have a one-name path.
            assert observation.parameter_path
            name = observation.parameter_path[0]
            assert isinstance(name, str)
            for target in targets:
                properties = target.get("properties")
                if properties is not None:
                    assert isinstance(properties, dict)
                    properties.pop(name, None)
                required = target.get("required")
                if required is not None:
                    assert isinstance(required, list)
                    if name in required:
                        required.remove(name)
                        if not required:
                            # `required` must contain at least one item per JSON Schema.
                            target.pop("required", None)

        return schema


@ADJUSTMENTS.register
class AdditionalPropertiesAdjustment:
    """Set `additionalProperties: false` on objects that rejected unknown keys; an empty path means the body."""

    handles = frozenset({ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        if not isinstance(schema, dict):
            return schema

        bundled = schema.get(BUNDLE_STORAGE_KEY)
        for observation in observations:
            path = observation.parameter_path
            for root in [schema] if not path else _walk_to_properties(schema, path, bundled):
                # A closed `allOf` branch would forbid the properties its siblings declare.
                all_of = maybe_resolve_bundled(root).get("allOf")
                siblings = {id(branch) for branch in all_of} if isinstance(all_of, list) else set()
                for target in _collect_object_targets(root):
                    if id(target) not in siblings:
                        # Closing an object that composes through `allOf` must keep the properties its branches declare.
                        if isinstance(target.get("allOf"), list):
                            properties = target.setdefault("properties", {})
                            if isinstance(properties, dict):
                                for name in _collect_property_names_through_all_of(target, bundled, set()):
                                    properties.setdefault(name, {})
                        target["additionalProperties"] = False

        return schema

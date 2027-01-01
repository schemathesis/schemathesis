from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from itertools import pairwise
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
    ObservationPayload,
    ParameterPath,
    PatternPayload,
    SizeBoundPayload,
    TypeMismatchPayload,
)
from schemathesis.core.jsonschema import (
    BUNDLE_STORAGE_KEY,
    is_bare_reference,
    is_valid,
    iter_branches,
    iter_composed,
    matches_pattern,
    property_schemas,
    resolve_bundled_ref,
    schema_with_bundle,
)
from schemathesis.core.jsonschema.patterns import is_valid_python_regex, normalize_regex
from schemathesis.core.jsonschema.types import ALL_TYPES, JsonSchema, get_types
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


def adjusted_kinds() -> frozenset[ObservationKind]:
    """Kinds of observations that change a schema."""
    return frozenset(kind for adjustment in ADJUSTMENTS.get_all() for kind in adjustment.handles)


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
    # A value satisfies both the target of a `$ref` and the keywords next to it.
    for node in iter_composed(schema, bundled, ()):
        key = (id(node), path)
        if key not in visited:
            # A schema that reaches itself through its own branches adds nothing on the second visit.
            visited[key] = False
            visited[key] = _forbids_path_uncached(node, path, bundled, visited)
        if visited[key]:
            return True
    return False


def _forbids_path_uncached(
    schema: dict[str, Any], path: ParameterPath, bundled: object, visited: dict[tuple[int, ParameterPath], bool]
) -> bool:
    # A value satisfies one member of every group, so a group whose members all forbid the path forbids it.
    return _forbids_key(schema, path[0], bundled) or any(
        all(_forbids_path(member, member_path, bundled, visited) for member, member_path in group)
        for group in _path_groups(schema, path)
    )


def _forbids_key(schema: dict[str, Any], step: str | int, bundled: object) -> bool:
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
    return any(_names_property(candidate, name) for candidate in iter_composed(schema, bundled))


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


def _require_unless_forbidden(obj: dict[str, Any], leaf: str, bundled: object) -> None:
    """Mark `leaf` as required on `obj` unless `obj` forbids it as an undeclared property."""
    if not _forbids_path(obj, (leaf,), bundled, {}):
        _ensure_required_in_object(_node_declaring(obj, leaf, bundled), leaf)


def _is_object_schema(schema: dict[str, Any]) -> bool:
    # Without `type`, `properties` or `required` mark an object.
    if "type" in schema:
        return "object" in get_types(schema)
    return "properties" in schema or "required" in schema


def _collect_object_targets(schema: dict[str, Any], bundled: object) -> list[dict[str, Any]]:
    """Root + every object branch of `oneOf`/`anyOf`/`allOf` worth descending into."""
    nodes = list(iter_composed(schema, bundled, ()))
    targets: list[dict[str, Any]] = []
    if any(_is_object_schema(node) for node in nodes):
        # The keywords next to a `$ref` and its target describe one object.
        targets.append(next(node for node in nodes if not is_bare_reference(node)))
    for node in nodes:
        for branch in iter_branches(node, ("oneOf", "anyOf", "allOf")):
            if isinstance(branch, dict) and _is_object_schema(branch):
                targets.append(branch)
    return targets


def _node_declaring(schema: dict[str, Any], name: str | int, bundled: object) -> dict[str, Any]:
    """The schema, among `schema` and its reference targets, that declares `name`; the last one when none does."""
    nodes = list(iter_composed(schema, bundled, ()))
    return next((node for node in nodes if name in (node.get("properties") or {})), nodes[-1])


def _ensure_required_in_object(obj: dict[str, Any], leaf: str) -> None:
    """Mark `leaf` as required on `obj`, injecting a non-blank string property when absent."""
    properties = obj.setdefault("properties", {})
    existing_required = obj.get("required")
    required = existing_required if isinstance(existing_required, list) else []

    prop = properties.get(leaf)
    if not isinstance(prop, dict):
        # Absent or a boolean schema: the server requires a real value, so install a non-blank string.
        properties[leaf] = {"type": "string", "minLength": 1}
    elif "string" in get_types(prop):
        # Tighten strings only; never coerce a declared non-string type.
        current = prop.get("minLength")
        if not isinstance(current, int) or current < 1:
            prop["minLength"] = 1

    if leaf not in required:
        required = [*required, leaf]
    obj["required"] = required


def _require_leaf(schema: dict[str, Any], path: ParameterPath, bundled: object) -> None:
    """Mark the leaf of `path` as required, creating missing objects only on paths without array steps.

    An array step needs a declared `items` schema, as the element shape is unknown.
    """
    if not path or not isinstance(path[-1], str):
        return
    *prefix, leaf = path
    assert isinstance(leaf, str)
    if any(isinstance(step, int) for step in prefix):
        for target in _walk(schema, tuple(prefix), bundled)[1]:
            _require_unless_forbidden(target, leaf, bundled)
        return
    current = _node_declaring(schema, path[0], bundled)
    for step, following in pairwise(path):
        assert isinstance(step, str)
        properties = current.setdefault("properties", {})
        nested = properties.get(step)
        if not isinstance(nested, dict):
            nested = {"type": "object", "properties": {}}
            properties[step] = nested
        current = _node_declaring(nested, following, bundled)
    _ensure_required_in_object(current, leaf)


# Length keywords per container type, mirroring Bean Validation `@Size`/`@Length`; other types have none.
_SIZE_KEYWORDS: dict[str, tuple[str, str]] = {
    "string": ("minLength", "maxLength"),
    "array": ("minItems", "maxItems"),
    "object": ("minProperties", "maxProperties"),
}


def _apply_size_bound_to_property(prop: dict[str, Any], payload: SizeBoundPayload) -> None:
    """Layer min/max keywords onto `prop` for every applicable schema type."""
    for prop_type in get_types(prop):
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
    return (typed_path, resolve_bundled_ref(leaves[0], bundled)) if leaves else None


def _walk_to_properties(schema: dict[str, Any], path: ParameterPath, bundled: object) -> list[dict[str, Any]]:
    """Descend `schema` along `path`; return every leaf prop dict a value at that path must satisfy."""
    leaves = (resolve_bundled_ref(leaf, bundled) for leaf in _walk(schema, path, bundled)[1])
    # Branches sharing one component resolve to the same dict; keep it once.
    return list({id(leaf): leaf for leaf in leaves}.values())


def _walk(schema: dict[str, Any], path: ParameterPath, bundled: object) -> tuple[ParameterPath, list[dict[str, Any]]]:
    """Descend `schema` along `path`, returning the path with array steps as integers and the leaves it reaches.

    A step follows `properties` and branches declaring it; a digit step no node declares follows `items`.
    """
    if not path:
        return path, []
    current = [schema]
    typed_path: list[str | int] = []
    for step in path:
        name = str(step)
        found = [prop for node in current for prop in _declared_properties(node, name, bundled, set())]
        if found:
            typed_path.append(name)
        elif isinstance(step, int) or is_array_index(step):
            nodes = [node for root in current for node in iter_composed(root, bundled, ())]
            found = [node["items"] for node in nodes if isinstance(node.get("items"), dict)]
            typed_path.append(int(step))
        else:
            typed_path.append(step)
        current = list({id(nested): nested for nested in found}.values())
    return tuple(typed_path), current


def _declared_properties(node: dict[str, Any], name: str, bundled: object, seen: set[int]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for part in iter_composed(node, bundled, ()):
        if id(part) in seen:
            break
        seen.add(id(part))
        properties = part.get("properties")
        declared = properties.get(name) if isinstance(properties, dict) else None
        if isinstance(declared, dict):
            found.append(declared)
            continue
        # Any `oneOf`/`anyOf` branch may match, so each declaring branch gets the constraint; `allOf` repeats are harmless.
        for branch in iter_branches(part, ("allOf", "oneOf", "anyOf")):
            if isinstance(branch, dict):
                found.extend(_declared_properties(branch, name, bundled, seen))
    return found


def _apply_format_to_property(prop: dict[str, Any], name: str) -> None:
    """Set `format: <name>` on a string property when none is already declared."""
    if "string" not in get_types(prop):
        return
    if "format" in prop:
        return
    prop["format"] = name


def _observed_properties(
    schema: JsonSchema, observations: tuple[Observation, ...]
) -> Iterator[tuple[Observation, dict[str, Any]]]:
    """Every property schema the observations are about, paired with its observation."""
    if not isinstance(schema, dict):
        return
    bundled = schema.get(BUNDLE_STORAGE_KEY)
    targets = _collect_object_targets(schema, bundled)
    for observation in observations:
        for target in targets:
            for prop in _walk_to_properties(target, observation.parameter_path, bundled):
                yield observation, prop


class PropertyAdjustment(ABC):
    """An adjustment that changes each property the server complained about on its own."""

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        for observation, prop in _observed_properties(schema, observations):
            self.adjust(prop, observation.payload, operation)
        return schema

    @abstractmethod
    def adjust(self, prop: dict[str, Any], payload: ObservationPayload, operation: OpenApiOperation) -> None:
        raise NotImplementedError


@ADJUSTMENTS.register
class FormatAdjustment(PropertyAdjustment):
    """Set the `format` a 4xx reveals on string properties that declare none."""

    handles = frozenset({ObservationKind.FORMAT})

    def adjust(self, prop: dict[str, Any], payload: ObservationPayload, operation: OpenApiOperation) -> None:
        assert isinstance(payload, FormatPayload)
        _apply_format_to_property(prop, payload.name)


@ADJUSTMENTS.register
class SizeBoundAdjustment(PropertyAdjustment):
    """Apply server-reported `@Size`/`@Length` bounds to declared properties; missing ones are not created."""

    handles = frozenset({ObservationKind.SIZE_BOUND})

    def adjust(self, prop: dict[str, Any], payload: ObservationPayload, operation: OpenApiOperation) -> None:
        assert isinstance(payload, SizeBoundPayload)
        _apply_size_bound_to_property(prop, payload)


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
    types = get_types(prop)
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
        keyword, exclusive_keyword, format_bound = "minimum", "exclusiveMinimum", format_bounds and format_bounds[0]
    else:
        keyword, exclusive_keyword, format_bound = "maximum", "exclusiveMaximum", format_bounds and format_bounds[1]
    # A bound equal to the integer format's width came from `format`, so the server's bound is sharper.
    synthetic = format_bound is not None and prop.get(keyword) == format_bound
    if not synthetic and (keyword in prop or exclusive_keyword in prop):
        return
    if is_2020_12 and payload.exclusive:
        prop[exclusive_keyword] = bound
    else:
        prop[keyword] = bound
        if payload.exclusive:
            prop[exclusive_keyword] = True


@ADJUSTMENTS.register
class NumericBoundAdjustment(PropertyAdjustment):
    """Apply server-reported numeric bounds, picking the keyword shape from the operation's draft."""

    handles = frozenset({ObservationKind.NUMERIC_BOUND})

    def adjust(self, prop: dict[str, Any], payload: ObservationPayload, operation: OpenApiOperation) -> None:
        assert isinstance(payload, NumericBoundPayload)
        _apply_numeric_bound_to_property(prop, payload, is_2020_12=is_draft_2020_12(operation.schema.adapter))


def _apply_pattern_to_property(prop: dict[str, Any], regex: str) -> None:
    """Write `pattern: <regex>` on a string property when none is already declared."""
    if "string" not in get_types(prop):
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
class PatternAdjustment(PropertyAdjustment):
    """Inject `pattern` onto string properties when the server reveals it via `@Pattern` 4xx."""

    handles = frozenset({ObservationKind.PATTERN})

    def adjust(self, prop: dict[str, Any], payload: ObservationPayload, operation: OpenApiOperation) -> None:
        assert isinstance(payload, PatternPayload)
        _apply_pattern_to_property(prop, payload.regex)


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
    if "string" not in get_types(prop) or prop.get("format", "date-time") not in replaced:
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
    # Read the raw `type`: `get_types` cannot tell a missing `type` from an explicit list.
    if isinstance(declared, list):
        return  # explicitly composed
    # A scalar rewrite would orphan `properties` or `items`, so the mismatch stays.
    if declared in ("object", "array"):
        return
    if declared == type_name:
        return  # already matches
    prop["type"] = type_name


@ADJUSTMENTS.register
class TypeMismatchAdjustment(PropertyAdjustment):
    """Apply type mismatches: JSON Schema type names correct `type`; Java types map to `format` or `pattern`."""

    handles = frozenset({ObservationKind.TYPE_MISMATCH})

    def adjust(self, prop: dict[str, Any], payload: ObservationPayload, operation: OpenApiOperation) -> None:
        assert isinstance(payload, TypeMismatchPayload)
        type_name = payload.type_name
        if type_name in _JSON_SCHEMA_TYPES:
            _apply_type_correction(prop, type_name)
        elif type_name == "java.time.LocalDateTime":
            _apply_date_time_shape(prop, DateTimeShape.ZONELESS)
        else:
            format_name = _JAVA_TYPE_TO_FORMAT.get(type_name)
            if format_name is not None:
                _apply_format_to_property(prop, format_name)


@ADJUSTMENTS.register
class DateTimeShapeAdjustment(PropertyAdjustment):
    """Replace `date-time` with the shape a date-time parse error reveals."""

    # Registered after the type mismatches, whose default for `LocalDateTime` it overrides.
    handles = frozenset({ObservationKind.DATE_TIME_SHAPE})

    def adjust(self, prop: dict[str, Any], payload: ObservationPayload, operation: OpenApiOperation) -> None:
        assert isinstance(payload, DateTimeShapePayload)
        _apply_date_time_shape(prop, payload.shape)


@ADJUSTMENTS.register
class EnumAdjustment:
    """Add the `enum` a 4xx reveals to properties that declare none and accept at least one of its values."""

    handles = frozenset({ObservationKind.ENUM})

    def apply(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
        observations: tuple[Observation, ...],
    ) -> JsonSchema:
        for observation, prop in _observed_properties(schema, observations):
            payload = observation.payload
            assert isinstance(payload, EnumPayload)
            if "enum" in prop:
                continue
            # Some servers name the enclosing object instead of the field, and an object accepts none of the values.
            declared = schema_with_bundle(prop, schema)
            if any(is_valid(value, declared) for value in payload.values):
                prop["enum"] = list(payload.values)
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

        bundled = schema.get(BUNDLE_STORAGE_KEY)
        targets = _collect_object_targets(schema, bundled)
        if not targets:
            return schema

        for observation in observations:
            path = observation.parameter_path
            for target in _targets_allowing_path(location, schema, targets, path, bundled):
                _require_leaf(target, path, bundled)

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

        bundled = schema.get(BUNDLE_STORAGE_KEY)
        targets = [
            node for target in _collect_object_targets(schema, bundled) for node in iter_composed(target, bundled, ())
        ]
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
            for root in [schema] if not path else _walk(schema, path, bundled)[1]:
                # A closed `allOf` branch would forbid the properties its siblings declare.
                siblings = {
                    id(branch)
                    for node in iter_composed(root, bundled, ())
                    for branch in iter_branches(node, ("allOf",))
                }
                for target in _collect_object_targets(root, bundled):
                    if id(target) not in siblings:
                        # Closing an object that composes through `allOf` must keep the properties its branches declare.
                        if isinstance(target.get("allOf"), list) or "$ref" in target:
                            properties = target.setdefault("properties", {})
                            if isinstance(properties, dict):
                                for node in iter_composed(target, bundled, ("allOf",)):
                                    for name in property_schemas(node):
                                        properties.setdefault(name, {})
                        target["additionalProperties"] = False

        return schema

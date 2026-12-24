from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, TypeGuard, TypeVar, overload

import jsonschema_rs

from schemathesis.core.jsonschema import DRAFT_03_DIALECT, bundled_name, is_unsatisfiable
from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY
from schemathesis.core.jsonschema.numeric import INT32_RANGE, INT64_RANGE, is_numeric_bound
from schemathesis.core.jsonschema.patterns import (
    enforced_pattern,
    is_valid_jsonschema_rs_regex,
    pattern_length_bounds,
    update_quantifier,
)
from schemathesis.core.jsonschema.types import JsonSchema, get_type
from schemathesis.core.transforms import deepclone
from schemathesis.core.validation import contains_lone_surrogate, replace_lone_surrogates
from schemathesis.specs.openapi.discriminator import get_implicit_discriminator_value


@overload
def to_json_schema(
    schema: dict[str, Any],
    nullable_keyword: str,
    is_response_schema: bool = False,
    update_quantifiers: bool = True,
    clone: bool = True,
    upgrade_legacy_exclusive_bounds: bool = False,
    convert_prefix_items: bool = True,
    convert_if_then_else: bool = True,
    name_to_uri: dict[str, str] | None = None,
    merge_ref_siblings: bool = True,
) -> dict[str, Any]: ...  # pragma: no cover


@overload
def to_json_schema(
    schema: bool,
    nullable_keyword: str,
    is_response_schema: bool = False,
    update_quantifiers: bool = True,
    clone: bool = True,
    upgrade_legacy_exclusive_bounds: bool = False,
    convert_prefix_items: bool = True,
    convert_if_then_else: bool = True,
    name_to_uri: dict[str, str] | None = None,
    merge_ref_siblings: bool = True,
) -> bool: ...  # pragma: no cover


def to_json_schema(
    schema: dict[str, Any] | bool,
    nullable_keyword: str,
    is_response_schema: bool = False,
    update_quantifiers: bool = True,
    clone: bool = True,
    upgrade_legacy_exclusive_bounds: bool = False,
    convert_prefix_items: bool = True,
    convert_if_then_else: bool = True,
    name_to_uri: dict[str, str] | None = None,
    merge_ref_siblings: bool = True,
) -> dict[str, Any] | bool:
    if isinstance(schema, bool):
        return schema
    if clone:
        schema = deepclone(schema)
    return _to_json_schema(
        schema,
        nullable_keyword=nullable_keyword,
        is_response_schema=is_response_schema,
        update_quantifiers=update_quantifiers,
        exact_definitions=_exact_definitions(schema)
        if update_quantifiers and isinstance(schema, dict)
        else frozenset(),
        upgrade_legacy_exclusive_bounds=upgrade_legacy_exclusive_bounds,
        convert_prefix_items=convert_prefix_items,
        convert_if_then_else=convert_if_then_else,
        name_to_uri=name_to_uri,
        merge_ref_siblings=merge_ref_siblings,
    )


def _to_json_schema(
    schema: JsonSchema,
    *,
    nullable_keyword: str,
    is_negated: bool = False,
    is_exact: bool = False,
    exact_definitions: frozenset[str] = frozenset(),
    is_response_schema: bool = False,
    update_quantifiers: bool = True,
    upgrade_legacy_exclusive_bounds: bool = False,
    convert_prefix_items: bool = True,
    convert_if_then_else: bool = True,
    name_to_uri: dict[str, str] | None = None,
    merge_ref_siblings: bool = True,
    bundle: dict[str, Any] | None = None,
) -> JsonSchema:
    if not isinstance(schema, dict):
        return schema if isinstance(schema, bool) else {}
    if bundle is None:
        nested_bundle = schema.get(BUNDLE_STORAGE_KEY)
        if isinstance(nested_bundle, dict):
            bundle = nested_bundle

    # Converted schemas are Draft 4/7, so drop an embedded dialect; Draft 3 stays so it is reported as unsupported.
    if schema.get("$schema", DRAFT_03_DIALECT) != DRAFT_03_DIALECT:
        del schema["$schema"]

    # OpenAPI 3.0 and Swagger 2.0 ignore `$ref` siblings; dropping them keeps generation in line with validation.
    if not merge_ref_siblings and "$ref" in schema:
        nullable = schema.get(nullable_keyword)
        for key in list(schema):
            if key != "$ref" and key != BUNDLE_STORAGE_KEY:
                del schema[key]
        if nullable:
            schema[nullable_keyword] = nullable

    _repair_annotations(schema)

    if upgrade_legacy_exclusive_bounds:
        _upgrade_legacy_exclusive_bounds(schema)
        _upgrade_legacy_tuple_items(schema)

    if schema.get(nullable_keyword):
        del schema[nullable_keyword]
        enum = schema.get("enum")
        # An `enum` that omits null forbids null, so requests keep it as written; responses stay lenient.
        if is_response_schema or not isinstance(enum, list) or None in enum:
            bundled = schema.pop(BUNDLE_STORAGE_KEY, None)
            schema = {"anyOf": [schema, {"type": "null"}]}
            if bundled:
                schema[BUNDLE_STORAGE_KEY] = bundled
    schema_type = schema.get("type")
    # Responses read an `enum` missing a `type`-listed null as incomplete; requests keep it and never send null.
    if is_response_schema and isinstance(schema_type, list) and "null" in schema_type:
        enum = schema.get("enum")
        if isinstance(enum, list) and None not in enum:
            enum.append(None)
    if schema_type == "file":
        schema["type"] = "string"
        schema["format"] = "binary"
    _normalize_enum(schema)

    if not is_response_schema:
        _restrict_integer_format(schema)

    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        # Keep a pattern the validator compiles though Python cannot: dropping it draws values the API rejects.
        enforced = pattern if is_negated and is_valid_jsonschema_rs_regex(pattern) else enforced_pattern(pattern)
        if enforced is None:
            del schema["pattern"]
        else:
            schema["pattern"] = enforced
    elif pattern is not None:
        # E.g. YAML reads an unquoted `00:00:00.00` as a float; no regex is left to enforce.
        del schema["pattern"]
    if not isinstance(schema.get("examples", []), list):
        # Anything but a list holds no examples to read.
        del schema["examples"]
    # Narrowing a pattern drops values its schema allows, which widens an enclosing `not` or `oneOf`.
    if update_quantifiers and not is_exact:
        update_pattern_in_schema(schema)
    # Some schemas put a boolean `required` on the property itself
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, subschema in properties.items():
            if not isinstance(subschema, dict):
                continue
            is_required = subschema.get("required")
            if is_required is True:
                required = schema.setdefault("required", [])
                if name not in required:
                    required.append(name)
                del subschema["required"]
            elif is_required is False:
                if "required" in schema and name in schema["required"]:
                    schema["required"].remove(name)
                del subschema["required"]

    if is_response_schema:
        if (
            schema_type is None
            or schema_type == "object"
            or (isinstance(schema_type, list) and "object" in schema_type)
        ):
            # Write-only properties should not occur in responses
            rewrite_properties(schema, lambda subschema: is_write_only(subschema, bundle))
    else:
        # Read-only properties should not occur in requests
        rewrite_properties(schema, lambda subschema: is_read_only(subschema, bundle))

    ensure_required_properties(schema)

    # Generation reads Draft 4/7 tuples, `items: [...]`; Draft 2020-12 validators need `prefixItems` intact.
    if convert_prefix_items and "prefixItems" in schema:
        prefix_items = schema.pop("prefixItems")
        if "items" in schema:
            # When both prefixItems and items exist, items becomes additionalItems
            schema["additionalItems"] = schema.pop("items")
        schema["items"] = prefix_items

    # Rewrite `if`/`then`/`else` as `anyOf` for coverage; Draft 2020-12 validators need the originals.
    if convert_if_then_else:
        _rewrite_if_then_else(schema)

    if schema_type == "array" and convert_prefix_items:
        _rewrite_allof_of_contains_consts(schema)

    if not is_response_schema:
        _pin_discriminator_property(schema, name_to_uri, bundle)

    for keyword, value in schema.items():
        if keyword in IN_VALUE and isinstance(value, dict):
            schema[keyword] = _to_json_schema(
                value,
                nullable_keyword=nullable_keyword,
                is_negated=is_negated != (keyword == "not"),
                is_exact=is_exact or keyword in EXACT_KEYWORDS,
                exact_definitions=exact_definitions,
                is_response_schema=is_response_schema,
                update_quantifiers=update_quantifiers,
                upgrade_legacy_exclusive_bounds=upgrade_legacy_exclusive_bounds,
                convert_prefix_items=convert_prefix_items,
                convert_if_then_else=convert_if_then_else,
                name_to_uri=name_to_uri,
                merge_ref_siblings=merge_ref_siblings,
                bundle=bundle,
            )
        elif keyword in IN_ITEM and isinstance(value, list):
            for idx, subschema in enumerate(value):
                value[idx] = _to_json_schema(
                    subschema,
                    nullable_keyword=nullable_keyword,
                    is_negated=is_negated,
                    is_exact=is_exact or keyword in EXACT_KEYWORDS,
                    exact_definitions=exact_definitions,
                    is_response_schema=is_response_schema,
                    update_quantifiers=update_quantifiers,
                    upgrade_legacy_exclusive_bounds=upgrade_legacy_exclusive_bounds,
                    convert_prefix_items=convert_prefix_items,
                    convert_if_then_else=convert_if_then_else,
                    name_to_uri=name_to_uri,
                    merge_ref_siblings=merge_ref_siblings,
                    bundle=bundle,
                )
        elif keyword in IN_CHILD and isinstance(value, dict):
            for name, subschema in value.items():
                value[name] = _to_json_schema(
                    subschema,
                    nullable_keyword=nullable_keyword,
                    is_negated=is_negated,
                    is_exact=is_exact or (keyword == BUNDLE_STORAGE_KEY and name in exact_definitions),
                    exact_definitions=exact_definitions,
                    is_response_schema=is_response_schema,
                    update_quantifiers=update_quantifiers,
                    upgrade_legacy_exclusive_bounds=upgrade_legacy_exclusive_bounds,
                    convert_prefix_items=convert_prefix_items,
                    convert_if_then_else=convert_if_then_else,
                    name_to_uri=name_to_uri,
                    merge_ref_siblings=merge_ref_siblings,
                    bundle=bundle,
                )

    # A property an `allOf` branch forbids, e.g. after the read/write-only rewrite, would make `required` unsatisfiable.
    required = schema.get("required")
    if isinstance(required, list) and required:
        forbidden = _forbidden_in_allof_branches(schema, None if is_response_schema else bundle)
        if forbidden:
            new_required = [name for name in required if name not in forbidden]
            if new_required:
                schema["required"] = new_required
            else:
                schema.pop("required", None)

    return schema


def _forbidden_in_allof_branches(schema: dict[str, Any], read_only_bundle: Mapping[str, Any] | None) -> set[str]:
    """Properties no value satisfies in an `allOf` branch, nested branches included.

    With `read_only_bundle`, referenced branches count too, including their not yet converted `readOnly` properties.
    """
    forbidden: set[str] = set()
    all_of = schema.get("allOf")
    pending: list[object] = list(all_of) if isinstance(all_of, list) else []
    seen: set[int] = set()
    while pending:
        branch = pending.pop()
        if not isinstance(branch, dict) or id(branch) in seen:
            continue
        seen.add(id(branch))
        properties = branch.get("properties")
        if isinstance(properties, dict):
            for name, subschema in properties.items():
                if is_unsatisfiable(subschema) or (
                    read_only_bundle is not None and is_read_only(subschema, read_only_bundle)
                ):
                    forbidden.add(name)
        name = bundled_name(branch.get("$ref"))
        if read_only_bundle is not None and name is not None:
            pending.append(read_only_bundle.get(name))
        nested = branch.get("allOf")
        if isinstance(nested, list):
            pending.extend(nested)
    return forbidden


def _pin_discriminator_property(
    schema: dict[str, Any],
    name_to_uri: dict[str, str] | None,
    bundle: dict[str, Any] | None = None,
) -> None:
    """Wrap each oneOf/anyOf branch in `allOf` pinning the discriminator values that select it."""
    discriminator = schema.get("discriminator")
    if not isinstance(discriminator, dict):
        return
    property_name = discriminator.get("propertyName")
    if not property_name:
        return
    explicit_mapping: dict[str, object] = discriminator.get("mapping") or {}
    # Several values may map to one schema, given by its name or a URI ending in it; an empty value has no tag
    name_to_values: dict[str, list[str]] = {}
    for value, target in explicit_mapping.items():
        if not isinstance(target, str):
            continue
        values = name_to_values.setdefault(get_implicit_discriminator_value(target), [])
        if value:
            values.append(value)
    default_mapping = discriminator.get("defaultMapping")
    # Absent and unmapped values select the `defaultMapping` schema, given by its name or a URI ending in it
    default_name = get_implicit_discriminator_value(default_mapping) if isinstance(default_mapping, str) else None

    for keyword in ("anyOf", "oneOf"):
        items = schema.get(keyword)
        if not isinstance(items, list):
            continue
        # Values that select a branch other than the default one
        routed: set[str] = set()
        default_index: int | None = None
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            ref = item.get("$ref")
            if not isinstance(ref, str):
                continue
            # Map a bundled ref (e.g. "#/x-bundled/schema1") back to its original URI to get the schema name
            resolved_ref = ref
            branch_name = bundled_name(ref)
            if name_to_uri and branch_name is not None:
                original_uri = name_to_uri.get(branch_name, "")
                if "#" in original_uri:
                    resolved_ref = "#" + original_uri.split("#", 1)[1]
                elif original_uri:
                    # A whole-file reference is named after its file: `cat.json` names `cat`.
                    resolved_ref = get_implicit_discriminator_value(original_uri)
            schema_name = get_implicit_discriminator_value(resolved_ref)
            if schema_name == default_name:
                default_index = idx
                continue
            if default_name is not None:
                routed.add(schema_name)
                routed.update(branch_tag_values(ref, property_name, bundle) or ())
            disc_values = name_to_values.get(schema_name)
            if disc_values is not None:
                if disc_values:
                    items[idx] = {"allOf": [item, {"properties": {property_name: {"enum": disc_values}}}]}
                continue
            # Without an explicit mapping, the branch's literal tag (`"function"`) wins over its name (`FunctionTool`).
            disc_value = _branch_literal_tag(ref, property_name, bundle)
            if disc_value is None:
                # A polymorphic target keeps its tags on inner branches, which would all reject its schema name.
                if _branch_is_polymorphic(ref, bundle):
                    continue
                disc_value = schema_name
                allowed = branch_tag_values(ref, property_name, bundle)
                # The branch lists the values it takes and this one is not among them.
                if allowed is not None and disc_value not in allowed:
                    continue
            if not disc_value:
                continue
            # Draft 4, used by OpenAPI 2.0 and 3.0, ignores `const`, so the pin is an `enum`.
            items[idx] = {"allOf": [item, {"properties": {property_name: {"enum": [disc_value]}}}]}
        if default_index is not None:
            routed.update(
                value
                for value, target in explicit_mapping.items()
                if value and isinstance(target, str) and get_implicit_discriminator_value(target) != default_name
            )
            if routed:
                # The default branch takes an absent tag and every value no other branch matches
                pin = {"properties": {property_name: {"not": {"enum": sorted(routed)}}}}
                items[default_index] = {"allOf": [items[default_index], pin]}


def _branch_literal_tag(ref: str, property_name: str, bundle: dict[str, JsonSchema] | None) -> str | None:
    """The single value the branch itself pins for the discriminator property, if any."""
    values = branch_tag_values(ref, property_name, bundle)
    if values is not None and len(values) == 1:
        return next(iter(values))
    return None


def branch_tag_values(
    ref: str, property_name: str, bundle: dict[str, Any] | None, seen: set[str] | None = None
) -> set[str] | None:
    """Literal values the branch itself allows for the discriminator property, or `None` when unconstrained."""
    name = bundled_name(ref)
    if bundle is None or name is None:
        return None
    seen = seen if seen is not None else set()
    if name in seen:
        return None
    seen.add(name)
    bundled = bundle.get(name)
    if not isinstance(bundled, dict):
        return None
    return _tag_values_in_schema(bundled, property_name, bundle, seen)


def _tag_values_in_schema(
    schema: dict[str, Any], property_name: str, bundle: dict[str, Any], seen: set[str]
) -> set[str] | None:
    properties = schema.get("properties")
    values = _tag_literals(properties.get(property_name)) if isinstance(properties, dict) else None
    # The tag is often declared in a shared base the branch pulls in through `allOf`.
    for branch in schema.get("allOf") or []:
        if not isinstance(branch, dict):
            continue
        ref = branch.get("$ref")
        if isinstance(ref, str):
            branch_values = branch_tag_values(ref, property_name, bundle, seen)
        else:
            branch_values = _tag_values_in_schema(branch, property_name, bundle, seen)
        if branch_values is not None:
            values = branch_values if values is None else values & branch_values
    return values


def _tag_literals(schema: JsonSchema | None) -> set[str] | None:
    if not isinstance(schema, dict):
        return None
    const = schema.get("const")
    if isinstance(const, str):
        return {const}
    enum = schema.get("enum")
    if isinstance(enum, list):
        return {value for value in enum if isinstance(value, str)} or None
    # A nullable tag is written as a union in OpenAPI 3.1, putting its literals one level down.
    for keyword in ("anyOf", "oneOf"):
        variants = schema.get(keyword)
        if not isinstance(variants, list):
            continue
        collected: set[str] = set()
        for variant in variants:
            if isinstance(variant, dict) and variant.get("type") == "null":
                continue
            variant_values = _tag_literals(variant)
            if variant_values is None:
                return None
            collected |= variant_values
        return collected or None
    return None


def _branch_is_polymorphic(ref: str, bundle: dict[str, Any] | None) -> bool:
    name = bundled_name(ref)
    if bundle is None or name is None:
        return False
    bundled = bundle.get(name)
    if not isinstance(bundled, dict):
        return False
    return "oneOf" in bundled or "anyOf" in bundled


def _rewrite_allof_of_contains_consts(schema: dict[str, Any]) -> None:
    # Draft 4 ignores `contains`, so a positional `items` prefix forces the values in; Draft 2020-12 uses `contains`.
    all_of = schema.get("allOf")
    if not isinstance(all_of, list) or len(all_of) < 2:
        return
    if isinstance(schema.get("items"), list):
        return
    consts = []
    keep = []
    for entry in all_of:
        if (
            isinstance(entry, dict)
            and len(entry) == 1
            and isinstance(entry.get("contains"), dict)
            and entry["contains"].keys() == {"const"}
        ):
            # OpenAPI 3.0 schemas are read as Draft 4, which has no `const`.
            consts.append({"enum": [entry["contains"]["const"]]})
        else:
            keep.append(entry)
    if len(consts) < 2:
        return
    original_items = schema.get("items")
    if isinstance(original_items, dict):
        schema["additionalItems"] = original_items
    schema["items"] = consts
    if keep:
        schema["allOf"] = keep
    else:
        schema.pop("allOf", None)
    min_items = schema.get("minItems")
    if not isinstance(min_items, int) or min_items < len(consts):
        schema["minItems"] = len(consts)


def _rewrite_if_then_else(schema: dict[str, Any]) -> None:
    # Flatten `if`/`then`/`else` into `anyOf` branches so coverage's anyOf machinery exercises both paths.
    if "if" not in schema:
        return
    if_sub = schema.pop("if")
    then_sub = schema.pop("then", None)
    else_sub = schema.pop("else", None)

    # Bare `if` with no `then`/`else` is a JSON Schema tautology; drop without adding constraints.
    if then_sub is None and else_sub is None:
        return

    if then_sub is not None:
        then_branch: Any = {"allOf": [if_sub, then_sub]}
    else:
        then_branch = if_sub

    # A separate copy, so rewriting the condition where it must hold leaves the negated one intact.
    negated_if = deepclone(if_sub)
    if else_sub is not None:
        else_branch: Any = {"allOf": [{"not": negated_if}, else_sub]}
    else:
        else_branch = {"not": negated_if}

    new_anyof = [then_branch, else_branch]

    # Compose with existing `anyOf`/`allOf` so author-declared constraints are preserved.
    if "anyOf" in schema:
        existing_anyof = schema.pop("anyOf")
        existing_allof = schema.setdefault("allOf", [])
        existing_allof.append({"anyOf": existing_anyof})
        existing_allof.append({"anyOf": new_anyof})
    elif "allOf" in schema:
        schema["allOf"].append({"anyOf": new_anyof})
    else:
        schema["anyOf"] = new_anyof


INTEGER_FORMAT_BOUNDS = {"int32": INT32_RANGE, "int64": INT64_RANGE}

# Declared bounds outside the integer `format` range: values stay inside the format, violations step past these bounds.
DECLARED_MINIMUM_KEY = "x-schemathesis-declared-minimum"
DECLARED_MAXIMUM_KEY = "x-schemathesis-declared-maximum"


def _restrict_integer_format(schema: dict[str, Any]) -> None:
    # `format` is an annotation; bound keywords keep integers in the fixed-width range and stay negatable.
    format = schema.get("format")
    if not isinstance(format, str):
        return
    bounds = INTEGER_FORMAT_BOUNDS.get(format)
    if bounds is None or "integer" not in get_type(schema):
        return
    minimum, maximum = bounds
    # A declared bound tighter than the format wins; one looser than the format contradicts it.
    current = schema.get("minimum")
    if is_numeric_bound(current):
        if current < minimum:
            schema[DECLARED_MINIMUM_KEY] = current
        schema["minimum"] = max(current, minimum)
    else:
        schema["minimum"] = minimum
    current = schema.get("maximum")
    if is_numeric_bound(current):
        if current > maximum:
            schema[DECLARED_MAXIMUM_KEY] = current
        schema["maximum"] = min(current, maximum)
    else:
        schema["maximum"] = maximum


def _repair_annotations(schema: dict[str, Any]) -> None:
    """Replace lone surrogates in annotations, as the validator refuses the whole schema because of them."""
    for keyword, value in schema.items():
        # Most values are ASCII strings, so the cheapest test goes first.
        if isinstance(value, str):
            if value.isascii():
                continue
        elif not isinstance(value, (dict, list)):
            continue
        if (
            keyword in ANNOTATION_KEYWORDS or (isinstance(keyword, str) and keyword.startswith("x-"))
        ) and keyword != BUNDLE_STORAGE_KEY:
            schema[keyword] = repair_lone_surrogates(value)


def repair_lone_surrogates(value: object) -> object:
    """The value itself, or a copy without lone surrogates if it has any."""
    # Serializing is several times cheaper than walking a large example in Python.
    try:
        jsonschema_rs.canonical.json.to_string(value)
    except ValueError:
        return replace_lone_surrogates(value) if contains_lone_surrogate(value) else value
    return value


def _normalize_enum(schema: dict[str, Any]) -> None:
    # Draft 4 rejects an empty `enum` or one with equal members; both have an equivalent valid form.
    enum = schema.get("enum")
    if not isinstance(enum, list):
        return
    if not enum:
        del schema["enum"]
        schema["not"] = {}
        return
    seen = set()
    unique = []
    for value in enum:
        try:
            key = jsonschema_rs.canonical.json.to_string(value)
        except ValueError:
            # Binary YAML values have no JSON form to compare by.
            unique.append(value)
            continue
        if key not in seen:
            seen.add(key)
            unique.append(value)
    if len(unique) != len(enum):
        schema["enum"] = unique


def _upgrade_legacy_exclusive_bounds(schema: dict[str, Any]) -> None:
    for exclusive_key, bound_key in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        exclusive = schema.get(exclusive_key)
        if not isinstance(exclusive, bool):
            continue
        if not exclusive:
            schema.pop(exclusive_key, None)
            continue

        bound = schema.get(bound_key)
        if isinstance(bound, bool) or not isinstance(bound, (int, float)):
            # `exclusive* = true` without a numeric bound can't be represented in modern drafts.
            schema.pop(exclusive_key, None)
            continue
        schema[exclusive_key] = bound
        schema.pop(bound_key, None)


def _upgrade_legacy_tuple_items(schema: dict[str, Any]) -> None:
    # Draft 2020-12 writes a tuple as `prefixItems` and the schema for the rest as `items`.
    items = schema.get("items")
    if not isinstance(items, list) or "prefixItems" in schema:
        return
    schema["prefixItems"] = items
    if "additionalItems" in schema:
        schema["items"] = schema.pop("additionalItems")
    else:
        del schema["items"]


def ensure_required_properties(schema: dict[str, Any]) -> None:
    if schema.get("additionalProperties") is not False:
        return

    required = schema.get("required")
    if not required or not isinstance(required, list):
        return

    properties = schema.setdefault("properties", {})
    if not isinstance(properties, dict):
        return

    for name in required:
        if name not in properties:
            properties[name] = {}


ANNOTATION_KEYWORDS = frozenset(
    (
        "$comment",
        "default",
        "description",
        "example",
        "examples",
        "externalDocs",
        "title",
        "xml",
    )
)
IN_VALUE = frozenset(
    (
        "additionalProperties",
        "contains",
        "contentSchema",
        "else",
        "if",
        "items",
        "not",
        "propertyNames",
        "then",
        "unevaluatedItems",
        "unevaluatedProperties",
    )
)
IN_ITEM = frozenset(
    (
        "allOf",
        "anyOf",
        "oneOf",
        "prefixItems",
    )
)
# Subschemas whose rejected values matter too, so narrowing them changes what the enclosing schema allows.
EXACT_KEYWORDS = frozenset(("if", "not", "oneOf"))
IN_CHILD = frozenset(
    (
        "$defs",
        "definitions",
        "dependentSchemas",
        "patternProperties",
        "properties",
        BUNDLE_STORAGE_KEY,
    )
)


def _exact_definitions(schema: dict[str, Any]) -> frozenset[str]:
    """Bundled schemas referenced from a position where their rejected values matter."""
    bundle = schema.get(BUNDLE_STORAGE_KEY)
    if not isinstance(bundle, dict):
        return frozenset()
    found: set[str] = set()

    def visit(node: object, is_exact: bool) -> None:
        if isinstance(node, list):
            for item in node:
                visit(item, is_exact)
            return
        if not isinstance(node, dict):
            return
        name = bundled_name(node.get("$ref"))
        if is_exact and name is not None and name not in found and name in bundle:
            found.add(name)
            visit(bundle[name], True)
        for keyword, value in node.items():
            if keyword in IN_VALUE or keyword in IN_ITEM:
                visit(value, is_exact or keyword in EXACT_KEYWORDS)
            elif keyword in IN_CHILD and isinstance(value, dict):
                visit(list(value.values()), is_exact)

    visit(schema, False)
    return frozenset(found)


def update_pattern_in_schema(schema: dict[str, Any]) -> None:
    pattern = schema.get("pattern")
    min_length = schema.get("minLength")
    max_length = schema.get("maxLength")
    if pattern and (min_length or max_length):
        new_pattern = update_quantifier(pattern, min_length, max_length)
        # The validator's regex engine refuses quantifiers with bounds in the thousands; the original pattern works.
        if new_pattern != pattern and is_valid_jsonschema_rs_regex(new_pattern):
            apply_rewritten_pattern(schema, new_pattern, min_length, max_length)


def apply_rewritten_pattern(
    schema: dict[str, Any], new_pattern: str, min_length: int | None, max_length: int | None
) -> None:
    """Install a rewritten pattern, keeping every bound it does not encode on its own."""
    new_min, new_max = pattern_length_bounds(new_pattern)
    schema["pattern"] = new_pattern
    if min_length is not None and new_min >= min_length:
        schema.pop("minLength", None)
    if max_length is not None and new_max is not None and new_max <= max_length:
        schema.pop("maxLength", None)


def rewrite_properties(schema: dict[str, Any], predicate: Callable[[dict[str, Any]], bool]) -> None:
    required = schema.get("required", [])
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, subschema in list(properties.items()):
            if predicate(subschema):
                if isinstance(required, list) and name in required:
                    required.remove(name)
                properties[name] = {"not": {}}
    if not schema.get("required"):
        schema.pop("required", None)
    if not schema.get("properties"):
        schema.pop("properties", None)


def permit_forbidden_properties(schema: object) -> bool:
    """Let properties nothing can satisfy accept any value again, in place; returns whether anything changed."""
    changed = False
    if isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for name, subschema in properties.items():
                if is_unsatisfiable(subschema):
                    properties[name] = {}
                    changed = True
        for value in schema.values():
            changed |= permit_forbidden_properties(value)
    elif isinstance(schema, list):
        for value in schema:
            changed |= permit_forbidden_properties(value)
    return changed


WRITE_ONLY_KEYWORDS = ("writeOnly", "x-writeOnly")


def is_write_only(schema: object, bundle: Mapping[str, Any] | None = None) -> TypeGuard[dict[str, Any]]:
    return has_annotation(schema, WRITE_ONLY_KEYWORDS, bundle, _follow_bundled_reference)


def is_read_only(schema: object, bundle: Mapping[str, Any] | None) -> bool:
    """Whether a truthy `readOnly` applies to `schema`.

    Counts the schema itself, a bundled `$ref` target, `allOf` branches and the non-null side of a nullable union.
    """
    return has_annotation(schema, ("readOnly",), bundle, _follow_bundled_reference)


def _follow_bundled_reference(
    bundle: Mapping[str, Any] | None, node: Mapping[str, Any]
) -> tuple[Mapping[str, Any] | None, object] | None:
    name = bundled_name(node.get("$ref"))
    if bundle is None or name is None:
        return None
    return bundle, bundle.get(name)


Scope = TypeVar("Scope")


def has_annotation(
    schema: object,
    keywords: tuple[str, ...],
    scope: Scope,
    follow_reference: Callable[[Scope, Mapping[str, Any]], tuple[Scope, object] | None],
) -> bool:
    """Whether a truthy annotation from `keywords` applies to `schema`.

    `follow_reference` returns a `$ref` target with the scope for references inside it, or `None` if unresolvable.
    """
    pending: list[tuple[Scope, object]] = [(scope, schema)]
    seen: set[int] = set()
    while pending:
        current_scope, node = pending.pop()
        if not isinstance(node, dict) or id(node) in seen:
            continue
        seen.add(id(node))
        if any(node.get(keyword) for keyword in keywords):
            return True
        if "$ref" in node:
            target = follow_reference(current_scope, node)
            if target is not None:
                pending.append(target)
        all_of = node.get("allOf")
        if isinstance(all_of, list):
            pending.extend((current_scope, branch) for branch in all_of)
        for keyword in ("anyOf", "oneOf"):
            variants = node.get(keyword)
            if isinstance(variants, list):
                non_null = [variant for variant in variants if variant != {"type": "null"}]
                if len(non_null) == 1:
                    pending.append((current_scope, non_null[0]))
    return False

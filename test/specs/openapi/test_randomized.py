from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache, partial
from typing import Any, NamedTuple

import hypothesis.errors
import jsonschema_rs
import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st
from hypothesis.strategies import SearchStrategy

import schemathesis
import schemathesis.engine
from schemathesis.config import HealthCheck as SchemathesisHealthCheck
from schemathesis.config import SchemathesisConfig
from schemathesis.core.errors import InvalidSchema, UnboundPrefix
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue
from schemathesis.core.result import Ok
from schemathesis.core.transport import LOWERCASE_HTTP_METHODS
from schemathesis.engine import events
from schemathesis.generation.jsonschema.builder import build
from schemathesis.specs.openapi import definitions
from schemathesis.specs.openapi.formats import get_default_format_strategies
from schemathesis.specs.openapi.schemas import OpenApiSchema
from test.apps.builders import build_schema, make_permissive_flask_app

IGNORED_EXCEPTIONS = (hypothesis.errors.Unsatisfiable, hypothesis.errors.FailedHealthCheck)
config = SchemathesisConfig.from_dict({})
config.projects.default.update(suppress_health_check=[SchemathesisHealthCheck.all])
config.projects.default.phases.update(phases=["examples", "fuzzing"])
config.projects.default.generation.update(max_examples=10)

SEED = "seed"
# What every reference is repointed at, shaped so any media type has something to serialize.
SEED_SCHEMA: JsonSchemaObject = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 8},
        "count": {"type": "integer"},
        "tags": {"type": "array", "items": {"type": "string", "maxLength": 4}, "maxItems": 2},
    },
    "required": ["name"],
}
# Examples load `externalValue` over the network, and a drawn URL may point at a real host that never responds.
EXTERNAL_VALUE = "http://127.0.0.1:1/example.json"
# A drawn media type names no serializer; these do.
MEDIA_TYPES = (
    "application/json",
    "application/xml",
    "application/x-www-form-urlencoded",
    "multipart/form-data",
    "text/plain",
    "application/octet-stream",
)
# The meta-schemas assert `format: regex` on every `pattern`, which arbitrary text does not satisfy.
REGEX_FORMAT = st.sampled_from(["^a+$", "[0-9]{2}", "x|y", ".*", "[a-z]{1,4}"])
EMPTY: JsonSchemaObject = {"maxProperties": 0}
METHODS = ("get", "put", "post", "delete", "options", "head", "patch")
# `trace` arrived in Open API 3.0, `query` in 3.2.
METHODS_30 = (*METHODS, "trace")
METHODS_32 = (*METHODS_30, "query")
LOCATIONS_3 = ("query", "header", "path", "cookie")


# `eq=False` keeps the identity hash, so a spec holding its meta-schema can key a cache.
@dataclass(frozen=True, eq=False)
class Spec:
    """One Open API version, and the names its parts go by."""

    schema: JsonSchemaObject
    validator: jsonschema_rs.Validator
    draft: int
    container: str
    seed_location: tuple[str, ...]
    path_item: str
    operation: str
    request_body: str
    # Location -> the definition a parameter in it is drawn from.
    parameters: Mapping[str, str]
    methods: tuple[str, ...]
    body_as_parameter: bool = False
    media_type_keys: tuple[str, ...] = ()
    parameter_required: tuple[str, ...] = ("in",)

    @property
    def seed_pointer(self) -> str:
        return "#/" + "/".join((*self.seed_location, SEED))

    @property
    def has_webhooks(self) -> bool:
        return "webhooks" in self.schema["properties"]

    def seed_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {SEED: SEED_SCHEMA}
        for key in reversed(self.seed_location):
            document = {key: document}
        return document


SPECS: dict[str, Spec] = {
    "2.0": Spec(
        schema=definitions.SWAGGER_20,
        validator=definitions.SWAGGER_20_VALIDATOR,
        draft=jsonschema_rs.Draft4,
        container="definitions",
        seed_location=("definitions",),
        path_item="pathItem",
        operation="operation",
        request_body="bodyParameter",
        # Swagger 2.0 writes each parameter location as its own definition.
        parameters={
            "query": "queryParameterSubSchema",
            "header": "headerParameterSubSchema",
            "path": "pathParameterSubSchema",
            "formData": "formDataParameterSubSchema",
        },
        methods=METHODS,
        body_as_parameter=True,
        media_type_keys=("consumes", "produces"),
        parameter_required=("name", "in", "type"),
    ),
    "3.0": Spec(
        schema=definitions.OPENAPI_30,
        validator=definitions.OPENAPI_30_VALIDATOR,
        draft=jsonschema_rs.Draft4,
        container="definitions",
        seed_location=("components", "schemas"),
        path_item="PathItem",
        operation="Operation",
        request_body="RequestBody",
        parameters=dict.fromkeys(LOCATIONS_3, "Parameter"),
        methods=METHODS_30,
    ),
    "3.1": Spec(
        schema=definitions.OPENAPI_31,
        validator=definitions.OPENAPI_31_VALIDATOR,
        draft=jsonschema_rs.Draft202012,
        container="$defs",
        seed_location=("components", "schemas"),
        path_item="path-item",
        operation="operation",
        request_body="request-body",
        parameters=dict.fromkeys(LOCATIONS_3, "parameter"),
        methods=METHODS_30,
    ),
    "3.2": Spec(
        schema=definitions.OPENAPI_32,
        validator=definitions.OPENAPI_32_VALIDATOR,
        draft=jsonschema_rs.Draft202012,
        container="$defs",
        seed_location=("components", "schemas"),
        path_item="path-item",
        operation="operation",
        request_body="request-body",
        parameters=dict.fromkeys(LOCATIONS_3, "parameter"),
        methods=METHODS_32,
    ),
}


class Entry(NamedTuple):
    """One path item, and the operation spliced into it under `method`."""

    item: dict[str, Any]
    method: str
    operation: dict[str, Any]


SCHEMA_KEYWORDS = ("additionalProperties", "items", "not", "propertyNames", "contains", "if", "then", "else")
SCHEMA_MAP_KEYWORDS = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
SCHEMA_LIST_KEYWORDS = ("allOf", "anyOf", "oneOf", "prefixItems")
# How far past its required keys a drawn object may run, and how big arrays and free strings get.
EXTRA_KEYS = 3
MAX_ITEMS = 2
MAX_LENGTH = 12
# The document also has `paths`, `webhooks` and its definition container.
EXTRA_ROOT_KEYS = 8
MAX_PATH_ITEMS = 2
MAX_WEBHOOKS = 1


def _capped_schema(node: JsonSchema, *, root: bool = False) -> JsonSchema:
    """The meta-schema with every object, array and free string capped."""
    # One filter rejection anywhere kills the whole example, so smaller documents mean more of them.
    if not isinstance(node, dict):
        return node
    result = dict(node)
    for keyword in SCHEMA_KEYWORDS:
        if isinstance(result.get(keyword), dict):
            result[keyword] = _capped_schema(result[keyword])
    for keyword in SCHEMA_MAP_KEYWORDS:
        if isinstance(result.get(keyword), dict):
            result[keyword] = {name: _capped_schema(entry) for name, entry in result[keyword].items()}
    for keyword in SCHEMA_LIST_KEYWORDS:
        if isinstance(result.get(keyword), list):
            result[keyword] = [_capped_schema(entry, root=root) for entry in result[keyword]]
    types = result.get("type")
    types = {types} if isinstance(types, str) else set(types or ())
    if ("object" in types or {"properties", "patternProperties"} & result.keys()) and not root:
        result.setdefault("maxProperties", len(result.get("required", ())) + EXTRA_KEYS)
    if "array" in types or "items" in result:
        result.setdefault("maxItems", MAX_ITEMS)
    if types == {"string"} and not {"pattern", "format", "enum", "const"} & result.keys():
        result.setdefault("maxLength", MAX_LENGTH)
    return result


@lru_cache
def _metaschema(spec: Spec) -> JsonSchemaObject:
    bounded = _capped_schema(spec.schema)
    assert isinstance(bounded, dict)
    return bounded


@lru_cache
def _formats() -> dict[str, SearchStrategy]:
    return {**get_default_format_strategies(), "regex": REGEX_FORMAT}


def _schema_strategy(spec: Spec, schema: JsonSchema) -> SearchStrategy[JsonValue]:
    return build(schema, draft=spec.draft, formats=_formats())


def _as_object(value: JsonValue) -> dict[str, Any]:
    """A drawn definition, checked rather than cast."""
    assert isinstance(value, dict), value
    return value


@lru_cache
def _definition(spec: Spec, name: str, location: str | None = None) -> SearchStrategy[dict[str, Any]]:
    # `type` is left off several Swagger 2.0 definitions, so an unpinned draw comes back as a number.
    pinned: JsonSchemaObject = {"type": "object"}
    if location is not None:
        pinned["properties"] = {"in": {"const": location}}
        pinned["required"] = list(spec.parameter_required)
    body = {
        "allOf": [{"$ref": f"#/{spec.container}/{name}"}, pinned],
        spec.container: _metaschema(spec)[spec.container],
    }
    return _schema_strategy(spec, body).map(_as_object)


@lru_cache
def _skeleton(spec: Spec) -> SearchStrategy[dict[str, Any]]:
    # `paths`, `webhooks` and the container are replaced wholesale, so drawing their contents is waste.
    pinned = {"paths": EMPTY, "webhooks": EMPTY, spec.container: EMPTY, "components": EMPTY}
    overlay = {
        "properties": {key: value for key, value in pinned.items() if key in spec.schema["properties"]},
        "maxProperties": len(spec.schema.get("required", ())) + EXTRA_ROOT_KEYS,
    }
    return _schema_strategy(spec, {"allOf": [_capped_schema(spec.schema, root=True), overlay]}).map(_as_object)


@lru_cache
def _entry(spec: Spec) -> SearchStrategy[Entry]:
    # Sampling leans on the first enum member, so an unpinned `in` never reaches `path` or `cookie`.
    parameters = st.tuples(
        *[st.none() | _definition(spec, name, location) for location, name in spec.parameters.items()]
    ).map(lambda drawn: [value for value in drawn if value is not None])
    return st.builds(
        Entry,
        _definition(spec, spec.path_item),
        st.sampled_from(spec.methods),
        st.builds(
            partial(_operation, spec=spec),
            _definition(spec, spec.operation),
            parameters,
            _definition(spec, spec.request_body),
        ),
    )


@lru_cache
def openapi_documents(version: str) -> SearchStrategy[dict[str, Any]]:
    """Documents drawn from the meta-schema of one Open API version."""
    # Whatever the spec declares is reachable, not only what a hand-written strategy remembered.
    spec = SPECS[version]
    entries = st.lists(_entry(spec), min_size=1, max_size=MAX_PATH_ITEMS)
    hooks = st.lists(_entry(spec), max_size=MAX_WEBHOOKS) if spec.has_webhooks else st.just([])
    media_types = st.lists(st.sampled_from(MEDIA_TYPES), min_size=1, max_size=2, unique=True)
    return st.builds(partial(_assemble, spec=spec), _skeleton(spec), entries, hooks, media_types)


def _operation(
    operation: dict[str, Any], parameters: list[dict[str, Any]], request_body: dict[str, Any], *, spec: Spec
) -> dict[str, Any]:
    # The meta-schema leaves all three optional, so they are almost never drawn together.
    result = dict(operation)
    named = [_parameter_with_name(parameter, f"p{index}") for index, parameter in enumerate(parameters)]
    if spec.body_as_parameter:
        # Swagger 2.0 writes a body as a parameter, and `formData` takes the same slot.
        if not any(parameter.get("in") == "formData" for parameter in named):
            named.append({**request_body, "name": "body", "in": "body", "required": True})
    else:
        result["requestBody"] = request_body
    result["parameters"] = named
    result.setdefault("responses", {"200": {"description": "OK"}})
    return result


def _parameter_with_name(parameter: dict[str, Any], name: str) -> dict[str, Any]:
    # A drawn name is arbitrary text, which no path template can hold and no header may be empty.
    result = {**parameter, "name": name}
    if result.get("in") == "path":
        result["required"] = True
    return result


def _assemble(
    document: dict[str, Any], entries: list[Entry], hooks: list[Entry], media_types: list[str], *, spec: Spec
) -> dict[str, Any]:
    result = {**document, "paths": _items(entries)}
    if hooks:
        result["webhooks"] = {f"h{index}": item for index, item in enumerate(_items(hooks).values())}
    result.update(spec.seed_document())
    for key in spec.media_type_keys:
        result[key] = list(media_types)
    return _document_with_resolved_references(result, media_types, spec)


def _items(entries: list[Entry]) -> dict[str, dict[str, Any]]:
    items = {}
    for index, entry in enumerate(entries):
        item = entry.item
        shared = item.get("parameters")
        if isinstance(shared, list):
            # A reference has nothing to name.
            item = {
                **item,
                "parameters": [
                    parameter if "$ref" in parameter else _parameter_with_name(parameter, f"i{position}")
                    for position, parameter in enumerate(shared)
                    if isinstance(parameter, dict)
                ],
            }
        names = [
            parameter["name"]
            for source in (item.get("parameters"), entry.operation.get("parameters"))
            if isinstance(source, list)
            for parameter in source
            if isinstance(parameter, dict) and parameter.get("in") == "path"
        ]
        template = f"/p{index}" + "".join(f"/{{{name}}}" for name in names)
        items[template] = {**item, entry.method: entry.operation}
    return items


# Maps keyed by names the document picks, where an entry called `content` is not a body.
NAMED_MAPS = frozenset(
    {
        "callbacks",
        "content",
        "encoding",
        "examples",
        "headers",
        "links",
        "patternProperties",
        "properties",
        "variables",
        "$defs",
        "dependentSchemas",
    }
)


def _document_with_resolved_references(document: dict[str, Any], media_types: list[str], spec: Spec) -> dict[str, Any]:
    """Every reference resolves, and every body is written in a media type that can be encoded."""
    pointer = spec.seed_pointer

    def walk(value: JsonValue, *, named: bool = False) -> JsonValue:
        if isinstance(value, dict):
            result: dict[str, JsonValue] = {
                key: walk(item, named=not named and key in NAMED_MAPS) for key, item in value.items()
            }
            if isinstance(result.get("$ref"), str):
                result["$ref"] = pointer
            if isinstance(result.get("externalValue"), str):
                result["externalValue"] = EXTERNAL_VALUE
            content = result.get("content")
            if isinstance(content, dict) and not named:
                entries = list(content.values()) or [{"schema": {"$ref": pointer}}]
                result["content"] = {
                    media_types[index % len(media_types)]: entry for index, entry in enumerate(entries)
                }
            # Swagger 2.0 operations may override the document-level media types with drawn ones.
            for key in spec.media_type_keys:
                if isinstance(result.get(key), list) and result[key]:
                    result[key] = list(media_types)
            return result
        if isinstance(value, list):
            # Distinct references become one after repointing, and lists like `parameters` must stay unique.
            items = [walk(item) for item in value]
            return [item for index, item in enumerate(items) if item not in items[:index]]
        return value

    return _as_object(walk(document))


def _is_rejection(error: Exception) -> bool:
    if isinstance(error, IGNORED_EXCEPTIONS):
        return True
    # A random `xml.prefix` without `xml.namespace` is a schema mistake that Schemathesis reports by design.
    return isinstance(error, (InvalidSchema, UnboundPrefix))


@pytest.fixture(scope="module")
def catch_all_url(app_runner):
    return app_runner.openapi_url(make_permissive_flask_app(build_schema({})), path="")


@pytest.mark.parametrize("version", sorted(SPECS))
def test_random_schemas(catch_all_url, version, hypothesis_max_examples):
    # Each document is a full engine run, so the nightly budget is capped to fit the 300s test timeout.
    @given(data=st.data())
    @settings(
        max_examples=min(hypothesis_max_examples or 25, 200),
        phases=[Phase.generate],
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )
    def run(data):
        raw = data.draw(openapi_documents(version))
        assert SPECS[version].validator.is_valid(raw), raw
        schema = schemathesis.openapi.from_dict(raw, config=config)
        schema.config.update(base_url=catch_all_url)
        for event in schemathesis.engine.from_schema(schema).execute():
            assert not isinstance(event, events.FatalError), repr(event)
            if isinstance(event, events.NonFatalError) and not _is_rejection(event.value):
                raise AssertionError(str(event.info)) from event.value

    run()


_OK_RESPONSES = {"responses": {"200": {"description": "OK"}}}
# `paths` entries that are not usable path templates, spliced beside the drawn operations.
HOSTILE_PATHS: dict[str, dict[str, JsonValue]] = {
    "extension_object": {"x-vendor": {"note": "text"}},
    "extension_array": {"x-vendor": []},
    "path_item_array": {"/broken": []},
    "path_item_without_methods": {"/only-parameters": {"parameters": []}},
    "uppercase_method": {"/upper": {"GET": _OK_RESPONSES}},
    "path_item_reference_to_array": {"/alias": {"$ref": "#/paths/~1vendor"}, "/vendor": []},
    "duplicate_operation_ids": {
        "/first": {"get": {"operationId": "shared", **_OK_RESPONSES}},
        "/second": {"get": {"operationId": "shared", **_OK_RESPONSES}},
    },
    "malformed_parameters": {"/bad-parameters": {"get": {"parameters": "oops", **_OK_RESPONSES}}},
    "unresolvable_parameter_reference": {
        "/dangling": {"get": {"parameters": [{"$ref": "#/components/parameters/Missing"}], **_OK_RESPONSES}}
    },
}


# Operation nodes that hold nothing an adapter can read, spliced beside a healthy operation.
UNPARSABLE_OPERATIONS: dict[str, dict[str, JsonValue]] = {
    "empty_operation": {"/empty": {"get": {}}},
    "scalar_operation": {"/scalar": {"get": "text"}},
    "array_operation": {"/array": {"get": []}},
}


def _hostile_document(version: str, hostile: dict[str, JsonValue]) -> dict[str, Any]:
    """The smallest document a version accepts, holding one healthy operation beside a hostile entry."""
    # The hostile entry is the subject here, so a drawn envelope around it would only cost time.
    root = {"swagger": "2.0"} if version == "2.0" else {"openapi": f"{version}.0"}
    healthy = {"/healthy": {"get": _OK_RESPONSES}}
    return {**root, "info": {"title": "Test", "version": "1.0"}, "paths": {**healthy, **hostile}}


def _without_empty_operations(document: dict[str, Any]) -> dict[str, Any]:
    # An operation with an empty definition is reached by the parsing walks, but is neither a lookup entry
    # nor a selected operation.
    paths = {
        path: {
            key: _non_empty_values(value) if key == "additionalOperations" else value
            for key, value in item.items()
            if value != {} or key not in LOWERCASE_HTTP_METHODS
        }
        for path, item in document["paths"].items()
    }
    return {**document, "paths": paths}


def _non_empty_values(operations: dict[str, Any]) -> dict[str, Any]:
    return {method: definition for method, definition in operations.items() if definition != {}}


def _walker_labels(schema: OpenApiSchema) -> dict[str, list[str]]:
    """What each separate walk over `paths` reports, as `METHOD /path` labels."""
    from_all_operations = []
    for result in schema.get_all_operations():
        if isinstance(result, Ok):
            reached = result.ok()
        else:
            reached = result.err()
            # A broken path item names no method, and no other walk reports it at all.
            if reached.method is None:
                continue
        from_all_operations.append(f"{reached.method.upper()} {reached.path}")
    return {
        "get_all_operations": sorted(from_all_operations),
        "iter_operations": sorted(
            f"{method.upper()} {path}" for method, path, _ in schema._operations.iter_operations()
        ),
        "path_and_method_maps": sorted(f"{method.upper()} {path}" for path in list(schema) for method in schema[path]),
        "operation_lookup": sorted(
            f"{entry.method.upper()} {entry.path}" for entry in schema._operation_lookup.entries()
        ),
    }


def _assert_walkers_agree(schema: OpenApiSchema) -> int:
    """Assert every walk over `paths` reaches the same operations, and return how many."""
    labels = _walker_labels(schema)
    assert labels == dict.fromkeys(labels, labels["get_all_operations"])
    total = len(labels["get_all_operations"])
    assert (schema.statistic.operations.total, schema.statistic.operations.selected) == (total, total)
    return total


@pytest.mark.parametrize("version", sorted(SPECS))
@given(data=st.data())
@settings(phases=[Phase.generate], deadline=None, suppress_health_check=list(HealthCheck), max_examples=10)
def test_walkers_agree_on_valid_documents(version, data):
    raw = _without_empty_operations(data.draw(openapi_documents(version)))
    assert SPECS[version].validator.is_valid(raw), raw
    schema = schemathesis.openapi.from_dict(raw)
    total = _assert_walkers_agree(schema)
    # No path item is broken here, so every result names an operation the other walks reach too.
    assert len(list(schema.get_all_operations())) == total


@pytest.mark.parametrize("version", sorted(SPECS))
def test_repointed_references_keep_parameters_unique(version):
    spec = SPECS[version]
    item = {"post": {**_OK_RESPONSES, "parameters": [{"$ref": "#/first"}, {"$ref": "#/second"}]}}
    document = _assemble(
        _hostile_document(version, {}), [Entry(item, "get", _OK_RESPONSES)], [], ["application/json"], spec=spec
    )
    assert document["paths"]["/p0"]["post"]["parameters"] == [{"$ref": spec.seed_pointer}]


@pytest.mark.parametrize("version", ["3.0", "3.1"])
def test_entries_named_content_keep_their_value(version):
    spec = SPECS[version]
    media_type = {"encoding": {"content": {"style": "form"}}}
    operation = {**_OK_RESPONSES, "requestBody": {"content": {"application/json": media_type}}}
    document = _assemble(
        _hostile_document(version, {}), [Entry({}, "post", operation)], [], ["application/json"], spec=spec
    )
    assert document["paths"]["/p0"]["post"]["requestBody"]["content"] == {"application/json": media_type}
    assert spec.validator.is_valid(document)


def test_operation_media_types_are_encodable():
    operation = {**_OK_RESPONSES, "consumes": ["1/0"], "produces": ["1/0"]}
    document = _assemble(
        _hostile_document("2.0", {}), [Entry({}, "post", operation)], [], ["application/json"], spec=SPECS["2.0"]
    )
    assert document["paths"]["/p0"]["post"] == {
        **_OK_RESPONSES,
        "consumes": ["application/json"],
        "produces": ["application/json"],
    }


@pytest.mark.parametrize("hostile", sorted(HOSTILE_PATHS))
@pytest.mark.parametrize("version", sorted(SPECS))
def test_walkers_agree_on_hostile_paths(version, hostile):
    _assert_walkers_agree(schemathesis.openapi.from_dict(_hostile_document(version, HOSTILE_PATHS[hostile])))


@pytest.mark.parametrize("unparsable", sorted(UNPARSABLE_OPERATIONS))
@pytest.mark.parametrize("version", sorted(SPECS))
def test_unparsable_operations_are_neither_looked_up_nor_selected(version, unparsable):
    entry = UNPARSABLE_OPERATIONS[unparsable]
    schema = schemathesis.openapi.from_dict(_hostile_document(version, entry))
    reached = sorted(("GET /healthy", *(f"GET {path}" for path in entry)))
    assert _walker_labels(schema) == {
        "get_all_operations": reached,
        "iter_operations": reached,
        "path_and_method_maps": reached,
        # A node with nothing to read cannot become an operation, so no reference names it.
        "operation_lookup": ["GET /healthy"],
    }
    # The document still declares it, but a run can never pick it up.
    assert (schema.statistic.operations.total, schema.statistic.operations.selected) == (len(reached), 1)

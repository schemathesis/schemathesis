"""Project settings for generated SOAP requests."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import unquote

from schemathesis.config._dictionaries import BODY_PREFIX, WILDCARD, ParameterDictionaryBinding
from schemathesis.core.errors import IncorrectUsage
from schemathesis.core.transforms import split_body_path
from schemathesis.specs.soap.content import GROUP_KEY
from schemathesis.specs.soap.converter import DEFINITIONS, HEADERS_KEY

if TYPE_CHECKING:
    from collections.abc import Iterable

    from schemathesis.config import ProjectConfig
    from schemathesis.config._operations import OperationConfig
    from schemathesis.config._projects import ProjectsConfig
    from schemathesis.core.jsonschema.types import JsonSchemaObject, JsonValue
    from schemathesis.specs.soap.converter import RequestSchema


def refuse_settings_without_effect(projects: ProjectsConfig, title: str) -> None:
    """Raise an error if the config of the service has settings that never apply to SOAP operations."""
    project = projects.named.get(title)
    if project is None:
        if projects.named:
            # The top level is shared with projects that can use its settings.
            return
        project = projects.default
    levels: list[ProjectConfig | OperationConfig] = [project, *project.operations.operations]
    for level in levels:
        for key, value in level.parameters.items():
            if not key.startswith(BODY_PREFIX):
                raise IncorrectUsage(
                    f"`{key}` in `[parameters]` has no effect on SOAP operations. "
                    "Set message values with `body.<path>` keys and HTTP headers with `headers`"
                )
            if isinstance(value, ParameterDictionaryBinding):
                raise IncorrectUsage(f"Dictionaries have no effect on SOAP operations. Set `{key}` to a fixed value")
        if any(section.generation.dictionaries for section in (level, level.phases.fuzzing, level.phases.stateful)):
            raise IncorrectUsage("Dictionaries have no effect on SOAP operations. Remove `generation.dictionaries`")
        if level.auth.all_openapi_schemes:
            raise IncorrectUsage(
                "`[auth.openapi]` and `[auth.dynamic.openapi]` have no effect on SOAP operations. "
                "Set credentials with `headers`, `[auth.basic]`, `[auth.ws_security]` "
                "or a `body.$header.<path>` key in `[parameters]`"
            )


def with_fixed_values(request: RequestSchema, values: Iterable[tuple[str, JsonValue]]) -> RequestSchema:
    """Schemas of requests that have `values` at their paths; a path the request has no place for is skipped."""
    schema, headers = request.schema, request.headers
    for path, value in values:
        segments = split_body_path(path)
        if segments[0] == HEADERS_KEY:
            if headers is not None:
                headers = _with_value_at(headers, segments[1:], value)
        elif schema is not None:
            schema = _with_value_at(schema, segments, value)
    return replace(request, schema=schema, headers=headers)


def fixed_body_values(request: RequestSchema, values: Iterable[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    """The `values` that the message has a place for outside its headers, by path."""
    return {
        path: value
        for path, value in values
        if with_fixed_values(request, [(path, value)]).schema is not request.schema
    }


def _with_value_at(schema: JsonSchemaObject, segments: list[str], value: JsonValue) -> JsonSchemaObject:
    definitions = schema.get("$defs", {})
    fixed = _with_fixed_value(schema, segments, value, definitions)
    return schema if fixed is None else {**fixed, "$defs": definitions}


def _with_fixed_value(
    schema: JsonSchemaObject, segments: list[str], value: JsonValue, definitions: dict[str, JsonSchemaObject]
) -> JsonSchemaObject | None:
    """Schema that allows only `value` at the path and requires what leads to it; `None` if the path leads nowhere."""
    if not segments:
        return {"const": value}
    if "$ref" in schema:
        name = unquote(schema["$ref"].removeprefix(DEFINITIONS))
        return _with_fixed_value(definitions[name], segments, value, definitions)
    # A value for the items of a list says nothing about whether to send the list.
    is_required = WILDCARD not in segments
    for keyword in ("anyOf", "allOf"):
        if keyword in schema:
            branches = [(branch, _with_fixed_value(branch, segments, value, definitions)) for branch in schema[keyword]]
            if all(fixed is None for _, fixed in branches):
                return None
            if keyword == "anyOf" and is_required:
                return {**schema, keyword: [fixed for _, fixed in branches if fixed is not None]}
            return {**schema, keyword: [branch if fixed is None else fixed for branch, fixed in branches]}
    segment, *rest = segments
    if segment == WILDCARD:
        items = _with_fixed_value(schema["items"], rest, value, definitions) if "items" in schema else None
        return None if items is None else {**schema, "items": items}
    properties = schema.get("properties", {})
    for key, item in properties.items():
        if key.startswith(GROUP_KEY):
            fixed = _with_fixed_value(item, segments, value, definitions)
        else:
            fixed = _with_fixed_value(item, rest, value, definitions) if key == segment else None
        if fixed is not None:
            required = [*schema.get("required", []), *([key] if is_required else [])]
            return {**schema, "properties": {**properties, key: fixed}, "required": list(dict.fromkeys(required))}
    return None

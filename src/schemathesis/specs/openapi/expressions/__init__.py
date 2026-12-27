"""Runtime expressions.

https://swagger.io/docs/specification/links/#runtime-expressions
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from schemathesis.core import NOT_SET
from schemathesis.core.deserialization import DeserializationContext, deserialize_response
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import (
    UNRESOLVABLE,
    Unresolvable,
    resolve_pointer_all,
    to_wire_text,
    whole_float_as_integer,
)
from schemathesis.generation.stateful.state_machine import StepOutput
from schemathesis.specs.openapi.expressions import lexer, nodes, parser
from schemathesis.specs.openapi.expressions.errors import RuntimeExpressionError
from schemathesis.specs.openapi.expressions.nodes import BodyResponse

__all__ = ["MultiMatch", "lexer", "nodes", "parser"]


@dataclass(slots=True)
class MultiMatch:
    """Multiple wildcard candidates; the substitution layer picks one via `draw(sampled_from(...))`."""

    values: list[Any]


def evaluate(
    expr: Any, output: StepOutput, evaluate_nested: bool = False, *, location: ParameterLocation | None = None
) -> Any:
    """Evaluate `expr` against `output` for a value sent in `location`."""
    if isinstance(expr, (dict, list)) and evaluate_nested:
        return _evaluate_nested(expr, output, partial(evaluate, evaluate_nested=True, location=location))
    if not isinstance(expr, str):
        # Can be a non-string constant
        return expr
    parsed = parser.parse(expr)
    if location == ParameterLocation.BODY and len(parsed) == 1 and isinstance(parsed[0], nodes.NonBodyRequest):
        return whole_float_as_integer(parsed[0].evaluate_for_body(output))
    # Another path parameter takes `$request.path` values percent-encoded, as cases store them.
    keep_path_encoding = location == ParameterLocation.PATH
    parts = [
        whole_float_as_integer(
            node.evaluate(output, keep_path_encoding=keep_path_encoding)
            if isinstance(node, nodes.NonBodyRequest)
            else node.evaluate(output)
        )
        for node in parsed
    ]
    if len(parts) == 1:
        return parts[0]  # keep the return type the same as the internal value type
    if any(isinstance(part, Unresolvable) for part in parts):
        return UNRESOLVABLE
    return "".join(str(part) for part in parts if part is not None)


def evaluate_wildcard(expr: Any, output: StepOutput, *, location: ParameterLocation | None = None) -> Any:
    """Evaluate `expr` with `*` pointer segments as wildcards: one value, a `MultiMatch`, or `UNRESOLVABLE` if none.

    Handles only single-node `$response.body#/.../*/...` expressions; request bodies are evaluated per value.
    """
    if isinstance(expr, (dict, list)):
        return _evaluate_nested(expr, output, partial(evaluate_wildcard, location=location))
    if not isinstance(expr, str) or "/*" not in expr:
        return evaluate(expr, output, location=location)
    [node] = parser.parse(expr)
    assert isinstance(node, BodyResponse) and node.pointer is not None
    response = output.response
    content_type = nodes.link_media_type(response)
    context = DeserializationContext(operation=output.case.operation, case=output.case)
    document = deserialize_response(response, content_type, context=context)
    matches = resolve_pointer_all(document, node.pointer[1:])
    if isinstance(matches, list):
        matches = [whole_float_as_integer(match) for match in matches]
        if len(matches) == 1:
            return matches[0]
        if matches:
            return MultiMatch(matches)
    return UNRESOLVABLE


def may_be_percent_encoded(expr: str) -> bool:
    """Whether `expr` gives text that may be percent-encoded: recorded path parameters, parts of URLs or constants."""
    parsed = parser.parse(expr)
    return all(isinstance(node, nodes.String) for node in parsed) or any(
        (isinstance(node, nodes.NonBodyRequest) and node.location == "path")
        or (isinstance(node, (nodes.NonBodyRequest, nodes.HeaderResponse, BodyResponse)) and node.extractor is not None)
        for node in parsed
    )


def prefer_recorded(value: object, recorded: object) -> object:
    """`value` with each wildcard match narrowed to `recorded` when it is among the matches, else to the first one."""
    if isinstance(value, MultiMatch):
        return recorded if recorded in value.values else value.values[0]
    if isinstance(value, dict):
        fields = recorded if isinstance(recorded, dict) else {}
        return {key: prefer_recorded(item, fields.get(key, NOT_SET)) for key, item in value.items()}
    if isinstance(value, list):
        items = recorded if isinstance(recorded, list) else []
        return [
            prefer_recorded(item, items[index] if index < len(items) else NOT_SET) for index, item in enumerate(value)
        ]
    return value


def body_pointers(expressions: object) -> list[str]:
    """JSON Pointers into the parent's response body that link expressions, possibly nested, extract from."""
    pointers: list[str] = []
    pending = [expressions]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            try:
                parsed = parser.parse(item)
            except RuntimeExpressionError:
                continue
            pointers.extend(
                node.pointer[1:] for node in parsed if isinstance(node, nodes.BodyResponse) and node.pointer
            )
    return pointers


def _evaluate_nested(
    expr: dict[str, Any] | list, output: StepOutput, evaluate_value: Callable[[Any, StepOutput], Any]
) -> Any:
    if isinstance(expr, dict):
        result_dict = {}
        for key, value in expr.items():
            new_key = _evaluate_object_key(key, output)
            if new_key is UNRESOLVABLE:
                return new_key
            new_value = evaluate_value(value, output)
            if new_value is UNRESOLVABLE:
                return new_value
            result_dict[new_key] = new_value
        return result_dict
    result_list = []
    for item in expr:
        new_value = evaluate_value(item, output)
        if new_value is UNRESOLVABLE:
            return new_value
        result_list.append(new_value)
    return result_list


def _evaluate_object_key(key: str, output: StepOutput) -> Any:
    evaluated = evaluate(key, output)
    if evaluated is UNRESOLVABLE:
        return evaluated
    return to_wire_text(evaluated)

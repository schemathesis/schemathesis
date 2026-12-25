import json
import re
from io import BytesIO

import pytest
import requests
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from urllib3 import HTTPResponse

from schemathesis.core.transforms import UNRESOLVABLE, resolve_pointer
from schemathesis.core.transport import Response
from schemathesis.generation.stateful.state_machine import StepOutput
from schemathesis.specs.openapi import expressions
from schemathesis.specs.openapi.expressions.errors import RuntimeExpressionError
from schemathesis.specs.openapi.expressions.lexer import Token

DOCUMENT = {
    "foo": ["bar", "baz"],
    "": 0,
    "a/b": 1,
    "c%d": 2,
    "e^f": 3,
    "g|h": 4,
    "i\\j": 5,
    'k"l': 6,
    " ": 7,
    "m~n": 8,
    "bool-value": True,
    "null-value": None,
}


@pytest.fixture
def operation(ctx):
    instance = ctx.openapi.load_operation(
        "PUT /users/{user_id}",
        {"requestBody": ctx.openapi.request_body({}, required=None)},
    )
    instance.base_url = "http://127.0.0.1:8080/api"
    return instance


@pytest.fixture
def case(operation):
    return operation.Case(
        path_parameters={"user_id": 5},
        query={"username": "foo"},
        headers={"X-Token": "secret"},
        body={"a": 1},
    )


@pytest.fixture(scope="module")
def response():
    response = requests.Response()
    response._content = json.dumps(DOCUMENT).encode()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response.headers["X-Response"] = "Y"
    response.raw = HTTPResponse(body=BytesIO(response._content), status=200, headers=response.headers)
    return Response.from_requests(response, True)


@pytest.fixture
def output(case, response):
    return StepOutput(response=response, case=case)


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("", ""),
        ("foo", "foo"),
        ("$url", "http://127.0.0.1:8080/api/users/5?username=foo"),
        ("$method", "PUT"),
        ("$statusCode", "200"),
        ("ID_{$method}", "ID_PUT"),
        ("a#b", "a#b"),
        ("item#{$request.path.user_id}", "item#5"),
        ("{$method}#a", "PUT#a"),
        ("$request.query.username", "foo"),
        ("spam_{$request.query.username}_baz_{$request.query.username}", "spam_foo_baz_foo"),
        ("spam_{$request.query.unknown}", UNRESOLVABLE),
        ("spam_{$request.path.user_id}", "spam_5"),
        ("spam_{$request.path.unknown}", UNRESOLVABLE),
        ("spam_{$request.header.X-Token}", "spam_secret"),
        ("spam_{$request.header.x-token}", "spam_secret"),
        ("spam_{$request.header.x-unknown}", UNRESOLVABLE),
        ("$request.path.user_id", 5),
        ("$request.body", {"a": 1}),
        ("$request.body#/a", 1),
        ("$request.body#/unknown", UNRESOLVABLE),
        ("{$request.body}", {"a": 1}),
        ("{$response.body}", DOCUMENT),
        ("spam_{$response.header.X-Response}", "spam_Y"),
        ("spam_{$response.header.x-response}", "spam_Y"),
        ("$response.body#/foo/0", "bar"),
        ("$response.body#/g|h", 4),
        (42, 42),
        ("$response.body", DOCUMENT),
        ("ID_{$response.body#/g|h}", "ID_4"),
        ("ID_{$response.body#/g|h}_{$response.body#/a~1b}", "ID_4_1"),
        ("eq.{$response.body#/g|h}", "eq.4"),
        ("eq.{$response.body#/unknown}", UNRESOLVABLE),
        ("eq.{$response.header.Content-Type#regex:/(.+)}", "eq.json"),
        ("eq.{$response.header.Content-Type#regex:qwe(.+)}", UNRESOLVABLE),
        ("eq.{$response.header.Unknown}", UNRESOLVABLE),
        ("eq.{$request.query.username#regex:f(.+)}", "eq.oo"),
        ("eq.{$request.query.username#regex:t(.+)}", UNRESOLVABLE),
        ("eq.{$request.query.unknown}", UNRESOLVABLE),
        ("$request.path.user_id#regex:(.+)", "5"),
        ("eq.{$request.path.user_id#regex:(.+)}", "eq.5"),
        ("$request.path.user_id#regex:6(.+)", UNRESOLVABLE),
        ("$response.body#/foo/0#regex:b(.+)", "ar"),
        ("ID_{$response.body#/foo/1#regex:b(.+)}", "ID_az"),
        ("$response.body#/foo/0#regex:q(.+)", UNRESOLVABLE),
        ("$response.body#/g|h#regex:(.+)", UNRESOLVABLE),
        ("$response.body#/unknown#regex:(.+)", UNRESOLVABLE),
    ],
)
def test_evaluate(output, expr, expected):
    assert expressions.evaluate(expr, output) == expected


@pytest.mark.parametrize("value", [5, 2.0, 2.5, True], ids=["integer", "whole-float", "float", "boolean"])
@pytest.mark.parametrize("location", ["path", "query", "header"])
def test_regex_reads_request_parameter_as_embedded_text(operation, response, location, value):
    values = {"value": value}
    output = StepOutput(response=response, case=operation.Case(path_parameters=values, query=values, headers=values))
    expression = f"$request.{location}.value"
    embedded = expressions.evaluate(f"ID_{{{expression}}}", output)
    assert expressions.evaluate(f"ID_{{{expression}#regex:(.+)}}", output) == embedded


@pytest.mark.parametrize("value", [[1, 2], {"a": 1}], ids=["array", "object"])
def test_regex_does_not_extract_from_array_or_object_request_parameter(operation, response, value):
    output = StepOutput(response=response, case=operation.Case(query={"value": value}))
    assert expressions.evaluate("$request.query.value#regex:(.+)", output) is UNRESOLVABLE


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ({"key": "value"}, {"key": "value"}),
        ({"key": "$response.body#/a~1b"}, {"key": 1}),
        ({"$response.body#/": "value"}, {"0": "value"}),
        ({"$response.body#/unknown": "value"}, UNRESOLVABLE),
        ({"$response.body#/foo": "value"}, {'["bar", "baz"]': "value"}),
        ({"$response.body#/foo/unknown": "value"}, UNRESOLVABLE),
        ({"$response.body#/a~1b": "value"}, {"1": "value"}),
        ({"$response.body#/bool-value": "value"}, {"true": "value"}),
        ({"$response.body#/null-value": "value"}, {"null": "value"}),
        (["$response.body#/foo/unknown"], UNRESOLVABLE),
        (
            {"key": "$response.body#/foo/0", "items": ["$response.body#/foo/1", "literal", 42]},
            {"items": ["baz", "literal", 42], "key": "bar"},
        ),
    ],
)
def test_expressions_nested_in_body_are_evaluated(output, expr, expected):
    assert expressions.evaluate(expr, output, evaluate_nested=True) == expected


@pytest.mark.parametrize(
    "expr",
    [
        "$u",
        "$urlfoo",
        "{{$foo.$bar}}",
        "{$foo",
        "$foo}",
        "$request..",
        "$request.unknown",
        "$request.body.unknown",
        "$response..",
        "$response.unknown",
        "$response.body.something",
        "$response.header..",
        "$response.header.unknown#wrong",
        "$response.header.unknown#regex:[",
        "$response.header.unknown#regex:(.+)(.+)",
        "$response.body#/foo#regex:[",
        "$response.body#/foo#regex:(.+)(.+)",
        "$response}",
        "$request",
        "$response",
        "$request.",
        "$response.",
        "$request.query",
        "$request.query.",
        "$response.header.",
    ],
)
def test_invalid_expression(output, expr):
    with pytest.raises(RuntimeExpressionError):
        expressions.evaluate(expr, output)


def test_body_pointers_skip_malformed_expressions():
    # Requests also hold literal text, which only looks like an expression.
    pointers = expressions.body_pointers(
        {"id": "$response.body#/id", "price": "$5", "tags": ["{$response.body#/tag}", "{$response.body", 1]}
    )
    assert sorted(pointers) == ["/id", "/tag"]


@pytest.mark.parametrize(
    ("expr", "suggestion"),
    [
        ("$response.body.0.id", "$response.body#/0/id"),
        ("$request.body.user.name", "$request.body#/user/name"),
        ("{$response.body.id}", "$response.body#/id"),
    ],
)
def test_dotted_body_path_suggests_pointer(output, expr, suggestion):
    with pytest.raises(RuntimeExpressionError, match=re.escape(f"Did you mean `{suggestion}`?")):
        expressions.evaluate(expr, output)


@pytest.mark.parametrize("expr", ["$request.body$method", "$response.body$statusCode", "$request.body."])
def test_invalid_body_suffix_has_plain_error(output, expr):
    with pytest.raises(RuntimeExpressionError) as exc:
        expressions.evaluate(expr, output)
    assert str(exc.value) == f"Invalid expression: {expr}"


@given(expr=(st.text() | (st.lists(st.sampled_from([".", "}", "{", "$"]) | st.text()).map("".join))))
@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_random_expression(expr, output):
    try:
        expressions.evaluate(expr, output)
    except RuntimeExpressionError:
        pass


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("$url", [Token.variable("$url", 3)]),
        ("foo", [Token.string("foo", 2)]),
        ("foo1", [Token.string("foo1", 3)]),
        ("{}", [Token.lbracket(0), Token.rbracket(1)]),
        ("{foo}", [Token.lbracket(0), Token.string("foo", 3), Token.rbracket(4)]),
        ("{$foo}", [Token.lbracket(0), Token.variable("$foo", 4), Token.rbracket(5)]),
        (
            "foo{$bar}spam",
            [
                Token.string("foo", 2),
                Token.lbracket(3),
                Token.variable("$bar", 7),
                Token.rbracket(8),
                Token.string("spam", 12),
            ],
        ),
        ("$foo.bar", [Token.variable("$foo", 3), Token.dot(4), Token.string("bar", 7)]),
        ("$foo.$bar", [Token.variable("$foo", 3), Token.dot(4), Token.variable("$bar", 8)]),
        (
            "{$foo.$bar}",
            [Token.lbracket(0), Token.variable("$foo", 4), Token.dot(5), Token.variable("$bar", 9), Token.rbracket(10)],
        ),
        (
            "$request.body#/foo/bar",
            [Token.variable("$request", 7), Token.dot(8), Token.string("body", 12), Token.pointer("#/foo/bar", 21)],
        ),
    ],
)
def test_lexer(expr, expected):
    tokens = list(expressions.lexer.tokenize(expr))
    assert tokens == expected
    assert tokens[-1].end == len(expr) - 1


@pytest.mark.parametrize(
    ("pointer", "expected"),
    [
        ("", DOCUMENT),
        ("abc", UNRESOLVABLE),
        ("/foo/123", UNRESOLVABLE),
        ("/foo", ["bar", "baz"]),
        ("/foo/0", "bar"),
        ("/", 0),
        ("/a~1b", 1),
        ("/c%d", 2),
        ("/c%d/foo", UNRESOLVABLE),
        ("/e^f", 3),
        ("/g|h", 4),
        ("/i\\j", 5),
        ('/k"l', 6),
        ("/ ", 7),
        ("/m~0n", 8),
    ],
)
def test_pointer(pointer, expected):
    assert resolve_pointer(DOCUMENT, pointer) == expected


WILDCARD_DOC = {
    "data": [
        {"id": "a", "tags": [1, 2]},
        {"id": "b", "tags": [3]},
        {"id": "c", "tags": []},
    ],
    "single": {"id": "lone"},
    "empty": [],
    "one": [{"id": "solo"}],
}


@pytest.fixture
def wildcard_output(case, response_factory):
    response = response_factory.requests(content=json.dumps(WILDCARD_DOC).encode())
    wrapped = Response.from_requests(response, True)
    return StepOutput(response=wrapped, case=case)


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("$response.body#/single/id", "lone"),
        ("$response.body#/data/1/id", "b"),
        ("$response.body#/one/*/id", "solo"),
        ("$response.body#/data/*/id", expressions.MultiMatch(["a", "b", "c"])),
        ("$response.body#/data/*/tags/*", expressions.MultiMatch([1, 2, 3])),
        ("$response.body#/empty/*", UNRESOLVABLE),
        ("$response.body#/missing", UNRESOLVABLE),
        ("$method", "PUT"),
    ],
    ids=[
        "literal-key-passthrough",
        "list-index-passthrough",
        "wildcard-single-match",
        "multi-set-multimatch",
        "nested-wildcard-multimatch",
        "empty-fan-out-unresolvable",
        "structural-failure",
        "literal-expression-passthrough",
    ],
)
def test_evaluate_wildcard(wildcard_output, expr, expected):
    assert expressions.evaluate_wildcard(expr, wildcard_output) == expected

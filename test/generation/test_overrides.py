from schemathesis.config import SchemathesisConfig
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.overrides import Override, for_operation


def test_qualified_key_wins_over_bare(ctx):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "user_id", {"type": "integer"}, required=None)],
        },
        config=SchemathesisConfig.from_dict({"parameters": {"user_id": 1, "query.user_id": 2}}),
    )
    assert for_operation(operation.schema.config, operation=operation).query == {"user_id": 2}


def test_applied_headers_stay_case_insensitive(ctx):
    operation = ctx.openapi.load_operation("GET /items")
    case = operation.Case()
    Override(headers={"Authorization": "Bearer token"}).apply_to(case)
    assert case.headers["authorization"] == "Bearer token"


def test_item_override_leaves_null_in_place_of_an_array(ctx):
    schema = {
        "type": "object",
        "required": ["tags"],
        "properties": {"tags": {"type": ["array", "null"], "items": {"type": "string"}, "const": None}},
        "additionalProperties": False,
    }
    operation = ctx.openapi.load_operation(
        "POST /items",
        {"requestBody": ctx.openapi.request_body(schema)},
        version="3.1.0",
        config=SchemathesisConfig.from_dict({"parameters": {"body.tags[*]": "x"}}),
    )
    assert [case.body for case in generate_many(operation.as_strategy(), 1)] == [{"tags": None}]

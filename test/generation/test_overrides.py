from schemathesis.config import SchemathesisConfig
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

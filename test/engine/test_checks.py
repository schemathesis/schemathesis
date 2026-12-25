import pytest

from schemathesis.core.failures import FailureGroup
from schemathesis.core.transport import Response
from schemathesis.engine._validate import validate_response
from schemathesis.engine.recorder import ScenarioRecorder
from test.utils import check_context


def test_deduplication(ctx, response_factory):
    # See GH-1394
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {"200": ctx.openapi.response({"type": "integer"})},
        },
    )
    case = operation.Case()
    response = Response.from_requests(response_factory.requests(), True)
    recorder = ScenarioRecorder(label="test")
    recorder.record_case(parent_id=None, case=case, transition=None, is_transition_applied=False)
    recorder.record_response(case_id=case.id, response=response)
    with pytest.raises(FailureGroup):
        validate_response(
            case=case,
            ctx=check_context(),
            recorder=recorder,
            response=response,
            continue_on_failure=False,
        )
    assert (
        len([check for checks in recorder.checks.values() for check in checks if check.failure_info is not None]) == 1
    )


@pytest.mark.parametrize(
    "reference", ["sibling", "other-scenario", None], ids=["referenced", "unknown", "unreferenced"]
)
def test_iter_chain_cases_includes_earlier_sibling(ctx, reference):
    # An earlier write that used the created resource may have changed what the failing step sees; a read did not.
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object"}, required=None),
                    "responses": {"201": {"description": "Created"}},
                },
            },
            "/users/{userId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                },
                "delete": {
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                    "responses": {"204": {"description": "No Content"}},
                },
            },
        }
    )
    post_operation = schema["/users"]["POST"]
    get_operation = schema["/users/{userId}"]["GET"]
    delete_operation = schema["/users/{userId}"]["DELETE"]

    parent = post_operation.Case(method="POST", body={}, media_type="application/json")
    other_root = post_operation.Case(method="POST", body={}, media_type="application/json")
    sibling_delete = delete_operation.Case(method="DELETE", path_parameters={"userId": 1})
    unlinked_delete = delete_operation.Case(method="DELETE", path_parameters={"userId": 2})
    probe = post_operation.Case(method="POST", body={}, media_type="application/json")
    sibling_get = get_operation.Case(method="GET", path_parameters={"userId": 1})
    current_get = get_operation.Case(method="GET", path_parameters={"userId": 1})
    later_delete = delete_operation.Case(method="DELETE", path_parameters={"userId": 1})

    recorder = ScenarioRecorder(label="chain-helper-test")
    recorder.record_case(case=parent)
    recorder.record_case(case=other_root)
    recorder.record_case(parent_id=parent.id, case=sibling_delete, is_transition_applied=True)
    recorder.record_case(parent_id=parent.id, case=unlinked_delete)
    recorder.record_case(parent_id=parent.id, case=probe, is_transition_applied=True, is_probe=True)
    recorder.record_case(parent_id=parent.id, case=sibling_get, is_transition_applied=True)
    recorder.record_case(parent_id=parent.id, case=current_get, is_transition_applied=True)
    recorder.record_case(parent_id=parent.id, case=later_delete, is_transition_applied=True)

    related_case_ids = {"sibling": (sibling_delete.id,), "other-scenario": (post_operation.Case().id,), None: ()}[
        reference
    ]
    chain = list(recorder.iter_chain_cases(case_id=current_get.id, related_case_ids=related_case_ids))
    assert [c.id for c in chain] == [parent.id, sibling_delete.id, current_get.id]

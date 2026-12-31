import sys
from collections import Counter
from urllib.parse import quote
from uuid import uuid4

import jsonschema_rs
import pytest
import requests
from fastapi import FastAPI, Header, HTTPException
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.control import current_build_context
from hypothesis.errors import InvalidDefinition
from hypothesis.internal.conjecture.data import Status
from pydantic import BaseModel

import schemathesis
from schemathesis.config import OperationConfig, SchemathesisConfig
from schemathesis.core import NOT_SET
from schemathesis.core.errors import NoLinksFound
from schemathesis.core.failures import FailureGroup
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import UNRESOLVABLE, deepclone
from schemathesis.core.transport import Response
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.hypothesis.reporting import UnsatisfiableSchema
from schemathesis.generation.meta import TestPhase
from schemathesis.generation.modes import GenerationMode
from schemathesis.generation.stateful.state_machine import DEFAULT_STATE_MACHINE_SETTINGS, StepOutput
from schemathesis.specs.openapi.stateful import collect_transitions, step_input_builder
from test.apps.catalog.openapi import users as openapi_users
from test.apps.catalog.openapi.modifiers.stateful import NoMergeBody, SingleUseBearerTokens
from test.utils import run_given, saved_example_keys

GENERATE_ONLY = settings(
    max_examples=10, deadline=None, database=None, suppress_health_check=list(HealthCheck), phases=[Phase.generate]
)


@pytest.mark.parametrize(
    ("linked", "unlinked", "status_code", "expected"),
    [
        (("2XX", "201"), (), 201, "POST /items -> 201"),
        (("201", "2XX"), (), 201, "POST /items -> 201"),
        (("default", "200"), (), 200, "POST /items -> 200"),
        (("200", "default"), (), 202, "POST /items -> default"),
        (("default", "20X"), (), 200, "POST /items -> 20X"),
        (("20X", "default"), (), 210, "POST /items -> default"),
        (("2XX",), ("201",), 201, None),
        (("200", "2XX"), (), 404, None),
    ],
    ids=[
        "range-first",
        "exact-first",
        "default-excludes-declared",
        "default-fallback",
        "default-excludes-range",
        "range-miss-default",
        "exact-without-links",
        "undeclared",
    ],
)
def test_response_bundle_for_status_code(ctx, case_factory, response_factory, linked, unlinked, status_code, expected):
    link = {"operationId": "getItem", "parameters": {"id": "$response.body#/id"}}
    responses = {code: {"description": "OK", "links": {"GetItem": link}} for code in linked}
    responses.update({code: {"description": "OK"} for code in unlinked})
    schema = ctx.openapi.load_schema(
        {
            "/items": {"post": {"responses": responses}},
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                }
            },
        }
    )
    case = case_factory(operation=schema["/items"]["POST"])
    output = StepOutput(response_factory.core(status_code=status_code), case)
    assert schema.as_state_machine()()._get_target_for_result(output) == expected


def test_custom_rule(ctx, testdir):
    api = ctx.openapi.apps.success()
    testdir.make_test(
        f"""
from hypothesis.stateful import initialize, rule

schema.config.update(base_url="{api.base_url}/api")

class APIWorkflow(schema.as_state_machine()):

    def validate_response(self, response, case):
        pass

    @rule(data=st.just("foo"))
    def some(self, data):
        assert 0

TestStateful = APIWorkflow.TestCase
""",
    )
    result = testdir.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.re_match_lines([r".*state.some\(data='foo'\)"])


# Updating a user with a non-string last name succeeds, but a later GET fails to build the full name.


def test_hidden_failure(ctx, testdir):
    api = ctx.openapi.apps.users_crud()
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}")
schema.config.generation.update(modes=[GenerationMode.POSITIVE])
TestStateful = schema.as_state_machine().TestCase
TestStateful.settings = settings(
    # The bug needs a specific call sequence, which takes many scenarios to reach.
    max_examples=2000,
    deadline=None,
    suppress_health_check=list(HealthCheck),
    phases=[Phase.generate],
    stateful_step_count=3  # There is no need for longer sequences to uncover the bug
)
""",
        schema=api.spec,
    )
    result = testdir.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.re_match_lines([rf".+curl -X GET '{api.base_url}/users/\w+.+"])


def removeprefix(value: str, prefix: str) -> str:
    if value.startswith(prefix):
        return value[len(prefix) :]
    return value


@pytest.mark.parametrize(
    ("transport", "factory"),
    [
        ("wsgi", openapi_users.crud),
        ("asgi", openapi_users.crud_asgi),
    ],
)
def test_hidden_failure_app(transport, factory):
    app = factory()

    if transport == "asgi":
        schema = schemathesis.openapi.from_asgi("/openapi.json", app=app.server)
        schema.raw_schema["paths"]["/users/"]["post"]["responses"]["201"]["links"] = {
            "GET /users/{user_id}": {
                "parameters": {
                    "path.user_id": "$response.body#/id",
                    "query.uid": "$response.body#/id",
                },
                "operationId": "get_user_users__user_id__get",
            },
            "PATCH /users/{user_id}": {
                "parameters": {"user_id": "$response.body#/id"},
                "operationId": "update_user_users__user_id__patch",
            },
        }
        schema.raw_schema["paths"]["/users/{user_id}"]["get"]["responses"]["404"] = {"description": "Not found"}
        schema.raw_schema["paths"]["/users/{user_id}"]["patch"]["responses"]["404"] = {"description": "Not found"}
        schema.raw_schema["paths"]["/users/{user_id}"]["get"]["responses"]["200"]["links"] = {
            "#/paths/~1users~1{user_id}/patch": {
                "parameters": {"user_id": "$response.body#/id"},
                "requestBody": {"first_name": "foo", "last_name": "bar"},
                "operationRef": "#/paths/~1users~1{user_id}/patch",
            }
        }
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", app=app.server)

    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    state_machine = schema.as_state_machine()

    with pytest.raises(TypeError, match="NoneType"):
        state_machine.run(
            settings=settings(
                # The bug needs a specific call sequence, which takes many scenarios to reach.
                max_examples=2000,
                deadline=None,
                suppress_health_check=list(HealthCheck),
                phases=[Phase.generate],
                stateful_step_count=3,
            )
        )


def test_step_override(ctx, testdir):
    # See GH-970
    api = ctx.openapi.apps.users_crud()
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}")

class APIWorkflow(schema.as_state_machine()):

    def step(self, case, previous=None):
        raise ValueError("ERROR FOUND!")

TestStateful = APIWorkflow.TestCase
TestStateful.settings = settings(
    max_examples=1,
    deadline=None,
    derandomize=True,
    suppress_health_check=list(HealthCheck),
)
""",
        schema=api.spec,
    )
    result = testdir.runpytest()
    result.assert_outcomes(failed=1)
    # The error comes from the overridden `step`.
    result.stdout.re_match_lines([r".+ValueError: ERROR FOUND!"])


def test_trimmed_output(ctx, testdir):
    api = ctx.openapi.apps.multiple_failures()
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}")

TestStateful = schema.as_state_machine().TestCase
""",
        schema=api.spec,
    )
    result = testdir.runpytest("--tb=short")
    result.assert_outcomes(failed=1)
    # No internal frames after the failing-example block.
    assert " in step" not in result.stdout.str()


def test_no_transitions_error(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_dict(api.spec)
    state_machine_cls = schema.as_state_machine()

    with pytest.raises(NoLinksFound):
        state_machine_cls()


def test_unsatisfiable_operation_error(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter("query", "q", {"type": "integer", "minimum": 5, "maximum": 1})
                    ],
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "GetUser": {"operationId": "getUser", "parameters": {"id": "$response.body#/id"}}
                            },
                        }
                    },
                }
            },
            "/users/{id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                }
            },
        }
    )
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])

    with pytest.raises(UnsatisfiableSchema, match="Cannot generate test data for query parameter 'q'"):
        schema.as_state_machine().run()


def test_settings_error(ctx):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_dict(api.spec)

    class Workflow(schema.as_state_machine()):
        settings = settings(max_examples=5)

    with pytest.raises(InvalidDefinition):
        Workflow()


@pytest.mark.parametrize("merge_body", [True, False])
def test_dynamic_body(merge_body, ctx):
    modifiers = () if merge_body else (NoMergeBody(),)
    api = ctx.openapi.apps.stateful_users(*modifiers)
    schema = schemathesis.openapi.from_wsgi("/openapi.json", app=api.wsgi_app)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    state_machine = schema.as_state_machine()

    state_machine.run(
        settings=settings(
            # The linked call that has the dynamic body is one step among many scenarios.
            max_examples=100,
            deadline=None,
            suppress_health_check=list(HealthCheck),
            phases=[Phase.generate],
            stateful_step_count=2,
        )
    )


def _linked_body_api(link_body, extension) -> FastAPI:
    link = {"operationId": "updateItem", "parameters": {"id": "$response.body#/id"}, "requestBody": link_body}
    if extension is not None:
        link["x-schemathesis"] = extension
    spec = {
        "openapi": "3.0.2",
        "info": {"title": "Items", "version": "1"},
        "paths": {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                            "links": {"UpdateItem": link},
                        }
                    },
                }
            },
            "/items/{id}": {
                "put": {
                    "operationId": "updateItem",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "requestBody": {"required": True, "content": {"application/json": {"schema": {}}}},
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    }
    app = FastAPI(openapi_url=None)

    @app.get("/openapi.json")
    def openapi():
        return spec

    @app.post("/items", status_code=201)
    def create_item():
        return {"id": "item-1"}

    @app.put("/items/{id}")
    def update_item(id: str):
        return {}

    return app


@pytest.mark.parametrize(
    ("link_body", "extension", "expected"),
    [
        ("$response.body#/id", {"merge_body": False}, "item-1"),
        ("$response.body#/id", None, "item-1"),
        (["$response.body#/id"], None, ["item-1"]),
    ],
    ids=["replace-scalar", "merge-scalar", "merge-list"],
)
def test_non_object_link_body_is_sent_as_is(link_body, extension, expected):
    schema = schemathesis.openapi.from_asgi("/openapi.json", app=_linked_body_api(link_body, extension))
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    bodies = []

    class Workflow(schema.as_state_machine()):
        def validate_response(self, response, case, additional_checks=None, **kwargs):
            if case.operation.label == "PUT /items/{id}":
                bodies.append(case.body)

    Workflow.run(settings=GENERATE_ONLY)
    assert expected in bodies


@pytest.mark.parametrize(
    ("link_values", "linked"),
    [
        ({}, {"owner_id": "owner-1"}),
        ({"requestBody": {"name": "$response.body#/name"}}, {"owner_id": "owner-1", "name": "Linked"}),
        ({"x-schemathesis": {"merge_body": False}}, {"owner_id": "owner-1"}),
    ],
    ids=["fields", "fields-and-request-body", "replace"],
)
def test_body_field_link_parameters_keep_generated_body(ctx, response_factory, link_values, linked):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "UpdateItem": {
                                    "operationId": "updateItem",
                                    "parameters": {
                                        "id": "$response.body#/id",
                                        "body.owner_id": "$response.body#/owner",
                                    },
                                    **link_values,
                                }
                            },
                        }
                    }
                }
            },
            "/items/{id}": {
                "put": {
                    "operationId": "updateItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "owner_id": {"type": "string"},
                                "name": {"type": "string"},
                                "quantity": {"type": "integer"},
                            },
                            "required": ["owner_id", "name", "quantity"],
                            "additionalProperties": False,
                        }
                    ),
                }
            },
        }
    )
    source = schema["/items"]["POST"]
    [link] = collect_transitions([source, schema["/items/{id}"]["PUT"]]).operations[source.label].outgoing
    content = b'{"id": "item-1", "owner": "owner-1", "name": "Linked"}'
    response = Response.from_requests(response_factory.requests(content=content, status_code=201), True)
    strategy = step_input_builder(target=link.target, link=link, modes=[GenerationMode.POSITIVE])(
        StepOutput(response=response, case=source.Case())
    )
    bodies = []

    @run_given(input=strategy, max_examples=10)
    def test(input):
        applied = {name for location, name in input.applied_parameters if location is ParameterLocation.BODY}
        bodies.append((applied, input.case.body))

    assert [
        body
        for applied, body in bodies
        if set(body) != {"owner_id", "name", "quantity"} or any(body[name] != linked[name] for name in applied)
    ] == []


def _bodies_from_link(ctx, response_factory, request_body, link_values, config=None, **kwargs):
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "OK",
                            "links": {"Invite": {"operationId": "inviteUsers", **link_values}},
                        }
                    }
                }
            },
            "/invites": {"post": {"operationId": "inviteUsers", "requestBody": request_body}},
        },
        config=config,
        **kwargs,
    )
    source, target = schema["/users"]["GET"], schema["/invites"]["POST"]
    response = Response.from_requests(response_factory.requests(content=b'{"users": [{"id": "1"}]}'), True)
    case = source.Case()
    [link] = collect_transitions([source, target]).operations[source.label].outgoing
    [candidate] = schema.iter_link_candidates(
        operation=source,
        case=case,
        response=response,
        operations_by_label={source.label: source, target.label: target},
        excluded_labels=set(),
    )
    step_inputs = step_input_builder(target=target, link=link, modes=[GenerationMode.POSITIVE])(
        StepOutput(response=response, case=case)
    )
    stateful_bodies = []
    fuzzing_bodies = []

    @run_given(step=step_inputs, fuzzed=target.as_strategy(**candidate.overrides), max_examples=25)
    def test(step, fuzzed):
        if step.applied_parameters:
            stateful_bodies.append(step.case.body)
        fuzzing_bodies.append(fuzzed.body)

    assert stateful_bodies
    assert fuzzing_bodies
    return stateful_bodies + fuzzing_bodies


_USER = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "enum": ["generated"]},
        "role": {"type": "string", "enum": ["generated"]},
    },
    "required": ["id", "role"],
    "additionalProperties": False,
}
_GENERATED_USER = {"id": "generated", "role": "generated"}


@pytest.mark.parametrize(
    ("link_values", "expected"),
    [
        ({"requestBody": {"users": "$response.body#/users"}}, [{"id": "1", "role": "generated"}]),
        ({"requestBody": "$response.body"}, [{"id": "1", "role": "generated"}]),
        ({"parameters": {"body.users": "$response.body#/users"}}, [{"id": "1", "role": "generated"}]),
        (
            {"requestBody": {"users": [{"id": "$response.body#/users/0/id"}]}},
            [{"id": "1", "role": "generated"}, _GENERATED_USER, _GENERATED_USER],
        ),
    ],
    ids=["body-field", "whole-body", "body-field-parameter", "items-written-in-link"],
)
def test_link_sends_only_items_of_response_array(ctx, response_factory, link_values, expected):
    users = {"type": "array", "items": _USER, "minItems": 3, "maxItems": 3}
    request_body = ctx.openapi.request_body(
        {"type": "object", "properties": {"users": users}, "required": ["users"], "additionalProperties": False}
    )
    bodies = _bodies_from_link(ctx, response_factory, request_body, link_values)
    assert [body for body in bodies if body != {"users": expected}] == []


_READ_ONLY_ID = {"type": "object", "properties": {"id": {"type": "string", "readOnly": True}}, "required": ["id"]}
_WRITABLE_ID = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}


@pytest.mark.parametrize(
    ("user", "is_inferred", "is_sent", "version"),
    [
        (_READ_ONLY_ID, True, False, "3.0.2"),
        ({"$ref": "#/components/schemas/User"}, True, False, "3.0.2"),
        ({"$ref": "#/components/schemas/Name", "properties": {"id": {"readOnly": True}}}, True, False, "3.1.0"),
        ({"allOf": [_READ_ONLY_ID, {"type": "object"}]}, True, False, "3.0.2"),
        ({"oneOf": [_READ_ONLY_ID, {"type": "integer"}]}, True, False, "3.0.2"),
        ({"anyOf": [_READ_ONLY_ID, _WRITABLE_ID]}, True, True, "3.0.2"),
        # A written link sends what its author chose.
        (_READ_ONLY_ID, False, True, "3.0.2"),
    ],
    ids=[
        "inline",
        "reference",
        "next-to-reference",
        "all-of",
        "one-of",
        "writable-in-another-branch",
        "written-link",
    ],
)
def test_inferred_link_leaves_out_read_only_fields_of_copied_objects(
    ctx, response_factory, user, is_inferred, is_sent, version
):
    users = {"type": "array", "items": user, "minItems": 1, "maxItems": 1}
    request_body = ctx.openapi.request_body({"type": "object", "properties": {"users": users}, "required": ["users"]})
    bodies = _bodies_from_link(
        ctx,
        response_factory,
        request_body,
        {"requestBody": {"users": "$response.body#/users"}, "x-schemathesis": {"is_inferred": is_inferred}},
        components={
            "schemas": {"User": _READ_ONLY_ID, "Name": {"type": "object", "properties": {"name": {"type": "string"}}}}
        },
        version=version,
    )
    assert {"id" in user for body in bodies for user in body["users"]} == {is_sent}


_MEMBER = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "role": {"type": "string"}},
    "required": ["id", "role"],
    "additionalProperties": False,
}
_MEMBERS = {"type": "array", "items": _MEMBER}
_LINKED_MEMBER = {"id": "$response.body#/users/0/id"}


# The generated body may lack the array items and objects whose fields the link sets.
@pytest.mark.parametrize(
    ("body_schema", "is_required", "link_values"),
    [
        (
            {"type": "object", "properties": {"members": _MEMBERS}},
            True,
            {"requestBody": {"members": [_LINKED_MEMBER]}},
        ),
        (
            {"type": "object", "properties": {"members": _MEMBERS}, "required": ["members"]},
            True,
            {"requestBody": {"members": [_LINKED_MEMBER, _LINKED_MEMBER]}},
        ),
        (_MEMBERS, True, {"requestBody": [_LINKED_MEMBER]}),
        ({"type": "object", "properties": {"member": _MEMBER}}, True, {"requestBody": {"member": _LINKED_MEMBER}}),
        (
            {"type": "object", "properties": {"member": _MEMBER}},
            True,
            {"parameters": {"body.member": _LINKED_MEMBER}},
        ),
        (
            {
                "type": "object",
                "properties": {"member": {"oneOf": [{"type": "integer"}, _MEMBER]}},
                "required": ["member"],
            },
            True,
            {"requestBody": {"member": _LINKED_MEMBER}},
        ),
        (
            {"type": "object", "properties": {"team": {"type": "object", "properties": {"members": _MEMBERS}}}},
            True,
            {"requestBody": {"team": {"members": [_LINKED_MEMBER]}}},
        ),
        (_MEMBER, False, {"requestBody": _LINKED_MEMBER}),
    ],
    ids=[
        "array-item",
        "several-array-items",
        "whole-array",
        "optional-object",
        "optional-object-parameter",
        "value-of-another-type",
        "array-in-optional-object",
        "optional-body",
    ],
)
def test_link_fields_come_with_required_ones(ctx, response_factory, body_schema, is_required, link_values):
    request_body = ctx.openapi.request_body(body_schema, required=is_required)
    bodies = _bodies_from_link(ctx, response_factory, request_body, link_values)
    validator = jsonschema_rs.validator_for(body_schema)
    assert [body for body in bodies if not validator.is_valid(body)] == []


@pytest.mark.parametrize(
    ("member_schema", "link_value", "expected"),
    [
        ({"type": "string"}, _LINKED_MEMBER, {"id": "1"}),
        (
            {"type": "object", "enum": [{}], "additionalProperties": False},
            {"unknown": _LINKED_MEMBER},
            {"unknown": {"id": "1"}},
        ),
        (
            {"type": "array", "items": _USER, "minItems": 1, "maxItems": 1},
            [_LINKED_MEMBER] * 2,
            [{"id": "1", "role": "generated"}, {"id": "1"}],
        ),
        ({"type": "array", "items": {"enum": ["a"]}, "maxItems": 0}, [_LINKED_MEMBER], [{"id": "1"}]),
        (
            {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"email": {"type": "string", "format": "email", "maxLength": 2}},
                    "required": ["email"],
                },
            },
            [_LINKED_MEMBER],
            [{"id": "1"}],
        ),
    ],
    ids=["object-for-string", "undeclared-field", "too-many-items", "item-in-empty-array", "impossible-item"],
)
def test_link_values_sent_when_schema_does_not_allow_them(ctx, response_factory, member_schema, link_value, expected):
    request_body = ctx.openapi.request_body(
        {
            "type": "object",
            "properties": {"member": member_schema},
            "required": ["member"],
            "additionalProperties": False,
        }
    )
    bodies = _bodies_from_link(ctx, response_factory, request_body, {"requestBody": {"member": link_value}})
    assert [body for body in bodies if body != {"member": expected}] == []


def test_link_values_sent_when_item_schema_is_invalid(ctx, response_factory):
    media_type = "application/x-members"
    schemathesis.openapi.media_type(media_type, st.just({"members": []}))
    request_body = ctx.openapi.request_body(
        {"type": "object", "properties": {"members": {"type": "array", "items": {"type": "unknown"}}}},
        media_type=media_type,
    )
    bodies = _bodies_from_link(ctx, response_factory, request_body, {"requestBody": {"members": [_LINKED_MEMBER]}})
    assert [body for body in bodies if body != {"members": [{"id": "1"}]}] == []


def test_link_fields_come_with_configured_values(ctx, response_factory):
    request_body = ctx.openapi.request_body(
        {
            "type": "object",
            "properties": {"members": _MEMBERS, "team": {"type": "string"}},
            "required": ["team"],
            "additionalProperties": False,
        }
    )
    bodies = _bodies_from_link(
        ctx,
        response_factory,
        request_body,
        {"requestBody": {"members": [_LINKED_MEMBER]}},
        config=SchemathesisConfig.from_dict({"parameters": {"body.members[*].role": "admin", "body.team": "core"}}),
    )
    assert {(body["team"], member.get("role")) for body in bodies for member in body["members"]} == {("core", "admin")}


def test_inferred_body_link_picks_from_every_listed_resource(ctx):
    project = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    spec = {
        "openapi": "3.0.2",
        "info": {"title": "Projects", "version": "1"},
        "paths": {
            "/projects": {
                "get": {
                    "operationId": "listProjects",
                    "responses": {
                        "200": ctx.openapi.response(
                            {"type": "array", "items": {"$ref": "#/components/schemas/Project"}}
                        )
                    },
                }
            },
            "/tasks": {
                "post": {
                    "operationId": "createTask",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"project_id": {"type": "string"}},
                            "required": ["project_id"],
                        }
                    ),
                    "responses": {"201": {"description": "Created"}},
                }
            },
        },
        "components": {"schemas": {"Project": project}},
    }
    app = FastAPI(openapi_url=None)

    @app.get("/openapi.json")
    def openapi():
        return spec

    @app.get("/projects")
    def list_projects():
        return [{"id": "first"}, {"id": "second"}]

    @app.post("/tasks", status_code=201)
    def create_task():
        return {}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app=app)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    project_ids = set()

    class Workflow(schema.as_state_machine()):
        def validate_response(self, response, case, additional_checks=None, **kwargs):
            if case.operation.label == "POST /tasks":
                project_ids.add(case.body["project_id"])

    Workflow.run(settings=GENERATE_ONLY)
    assert {"first", "second"} <= project_ids


_ITEM_BODIES = {
    "/item": {
        "type": "object",
        "required": ["data"],
        "additionalProperties": False,
        "properties": {"data": {"$ref": "#/components/schemas/Item"}},
    },
    "/items": {
        "type": "object",
        "required": ["data"],
        "additionalProperties": False,
        "properties": {"data": {"type": "array", "minItems": 1, "items": {"$ref": "#/components/schemas/Item"}}},
    },
    "/item-list": {"type": "array", "minItems": 1, "items": {"$ref": "#/components/schemas/Item"}},
}
_EXPLICIT_ITEM_LINKS = {
    "/item": {"data": {"groupId": "$response.body#/data/id"}},
    "/items": {"data": [{"groupId": "$response.body#/data/id"}]},
    "/item-list": [{"groupId": "$response.body#/data/id"}],
}


def _linked_items(body):
    data = body["data"] if isinstance(body, dict) else body
    return data if isinstance(data, list) else [data]


@pytest.mark.parametrize("explicit", [False, True], ids=["inferred", "explicit"])
def test_link_body_keeps_generated_fields_of_nested_objects_and_array_items(ctx, explicit):
    links = {
        f"Create{path}": {"operationRef": f"#/paths/~1{path[1:]}/post", "requestBody": _EXPLICIT_ITEM_LINKS[path]}
        for path in _ITEM_BODIES
    }
    group_response = ctx.openapi.response({"$ref": "#/components/schemas/GroupResponse"}, description="Created")
    if explicit:
        group_response["links"] = links
    paths = {"/groups": {"post": {"responses": {"201": group_response}}}}
    for path, body_schema in _ITEM_BODIES.items():
        paths[path] = {
            "post": {
                "requestBody": ctx.openapi.request_body(body_schema),
                "responses": {"201": {"description": "Created"}},
            }
        }
    spec = {
        "openapi": "3.0.2",
        "info": {"title": "Groups", "version": "1"},
        "paths": paths,
        "components": {
            "schemas": {
                "Group": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
                "GroupResponse": {
                    "type": "object",
                    "required": ["data"],
                    "properties": {"data": {"$ref": "#/components/schemas/Group"}},
                },
                "Item": {
                    "type": "object",
                    "required": ["name", "groupId"],
                    "additionalProperties": False,
                    "properties": {"name": {"type": "string", "minLength": 1}, "groupId": {"type": "string"}},
                },
            }
        },
    }
    app = FastAPI(openapi_url=None)

    @app.get("/openapi.json")
    def openapi():
        return spec

    @app.post("/groups", status_code=201)
    def create_group():
        return {"data": {"id": "G-REAL"}}

    @app.post("/item", status_code=201)
    @app.post("/items", status_code=201)
    @app.post("/item-list", status_code=201)
    def create_item():
        return {}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app=app)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    linked = {path: [] for path in _ITEM_BODIES}

    class Workflow(schema.as_state_machine()):
        def validate_response(self, response, case, additional_checks=None, **kwargs):
            items = _linked_items(case.body) if case.operation.path in linked else []
            if any(item.get("groupId") == "G-REAL" for item in items):
                linked[case.operation.path].append(case.body)

    Workflow.run(settings=GENERATE_ONLY)
    assert all(linked.values()), {path: len(bodies) for path, bodies in linked.items()}
    incomplete = [
        body for bodies in linked.values() for body in bodies if not all("name" in item for item in _linked_items(body))
    ]
    assert not incomplete, f"Linked bodies lost `name`: {incomplete[:3]!r}"


@pytest.mark.parametrize(
    ("key", "declared", "container", "name"),
    [
        ("query.filter.user.name", [("query", "filter.user.name")], "query", "filter.user.name"),
        ("path.item.id", [("path", "item.id")], "path_parameters", "item.id"),
        ("body.user.id", [("query", "body.user.id")], "query", "body.user.id"),
        (
            "query.filter.name",
            [("query", "filter.name"), ("query", "query.filter.name")],
            "query",
            "query.filter.name",
        ),
        ("query.id", [("query", "query.id")], "query", "id"),
    ],
    ids=[
        "query-many-dots",
        "path",
        "declared-name-starts-with-location",
        "declared-name-wins-over-qualified",
        "single-dot-is-always-qualified",
    ],
)
def test_link_parameter_names_with_dots(ctx, case_factory, response_factory, key, declared, container, name):
    path = "/items" + "".join(f"/{{{parameter}}}" for location, parameter in declared if location == "path")
    link = {"operationId": "getItem", "parameters": {key: "$response.body#/id"}}
    paths = {"/items": {"post": {"responses": {"201": {"description": "Created", "links": {"GetItem": link}}}}}}
    paths.setdefault(path, {})["get"] = {
        "operationId": "getItem",
        "parameters": [
            ctx.openapi.parameter(location, parameter, {"type": "string"}) for location, parameter in declared
        ],
    }
    schema = ctx.openapi.load_schema(paths)
    transitions = collect_transitions([result.ok() for result in schema.get_all_operations()])
    output = StepOutput(
        response_factory.core(status_code=201, content=b'{"id": "item-1"}'),
        case_factory(operation=schema["/items"]["POST"]),
    )

    parameters = transitions.operations["POST /items"].outgoing[0].extract_parameters(output)

    assert {
        container: {name: extracted.value.ok() for name, extracted in values.items()}
        for container, values in parameters.items()
    } == {container: {name: "item-1"}}


@pytest.mark.parametrize(
    ("mode", "only_through_links"),
    [(GenerationMode.POSITIVE, True), (GenerationMode.NEGATIVE, False)],
    ids=["generated-valid", "generated-invalid"],
)
def test_invalid_link_value_does_not_hide_generated_violation(ctx, mode, only_through_links):
    operation = ctx.openapi.load_operation(
        "GET /users", {"parameters": [ctx.openapi.parameter("query", "id", {"type": "integer"})]}
    )
    [case] = generate_many(operation.as_strategy(generation_mode=mode), 1)
    link_values = {"query": {"id": "invalid"}}
    case.query.update(link_values["query"])
    operation.schema.label_link_values(case, link_values)
    assert case.meta.is_negative_at(ParameterLocation.QUERY)
    assert case.meta.is_negative_only_through_links() is only_through_links


def test_link_sends_parameter_undeclared_on_target(ctx):
    spec = {
        "openapi": "3.0.2",
        "info": {"title": "Items", "version": "1"},
        "paths": {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "GetItem": {
                                    "operationId": "getItem",
                                    "parameters": {"id": "$response.body#/id", "query.trace": "$response.body#/id"},
                                }
                            },
                        }
                    },
                }
            },
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    }
    app = FastAPI(openapi_url=None)

    @app.get("/openapi.json")
    def openapi():
        return spec

    @app.post("/items", status_code=201)
    def create_item():
        return {"id": "item-1"}

    @app.get("/items/{id}")
    def get_item(id: str):
        return {}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app=app)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    queries = []

    class Workflow(schema.as_state_machine()):
        def validate_response(self, response, case, additional_checks=None, **kwargs):
            if case.operation.label == "GET /items/{id}":
                queries.append(case.query)

    Workflow.run(
        settings=settings(
            max_examples=10,
            deadline=None,
            database=None,
            suppress_health_check=list(HealthCheck),
            phases=[Phase.generate],
            stateful_step_count=3,
        )
    )
    assert {"trace": "item-1"} in queries


def test_custom_config_in_test_case(ctx):
    api = ctx.openapi.apps.stateful_users()
    schema = schemathesis.openapi.from_wsgi("/openapi.json", app=api.wsgi_app)
    settings = schema.as_state_machine().TestCase.settings
    for key, value in DEFAULT_STATE_MACHINE_SETTINGS.__dict__.items():
        assert getattr(settings, key) == value


def test_state_machine_is_public_api_state_machine(ctx):
    schema = ctx.openapi.load_schema({"/items": {"get": {}}})
    assert issubclass(schema.as_state_machine(), schemathesis.stateful.APIStateMachine)


# The server ignores the token, so the auth check re-sends requests without it and must keep the other options.
def test_passing_transport_kwargs(ctx):
    api = ctx.openapi.apps.users_crud()
    raw_schema = deepclone(api.spec)
    raw_schema["components"]["securitySchemes"] = {"token": {"type": "apiKey", "in": "query", "name": "token"}}
    raw_schema["security"] = [{"token": []}]
    schema = schemathesis.openapi.from_dict(raw_schema)
    schema.config.update(base_url=api.base_url)
    kwargs = {"params": {"token": "valid", "trace": "1"}}

    class APIWorkflow(schema.as_state_machine()):
        def before_call(self, case) -> None:
            case.body = {"first_name": "foo", "last_name": "bar"}
            case.query = {}

        def get_call_kwargs(self, case):
            return kwargs

    try:
        APIWorkflow.run()
    except FailureGroup:
        pass

    assert {tuple(request.query.items()) for request in api.requests if "token" not in request.query} == {
        (("trace", "1"),)
    }


# Each expired token draws one 401, after which the step re-authenticates and later steps use the new token.
def test_expired_token_is_refreshed(ctx):
    api = ctx.openapi.apps.stateful_users(SingleUseBearerTokens())
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])

    @schemathesis.auth()
    class TokenAuth:
        def get(self, case, context):
            return requests.post(f"{api.base_url}/auth/token").json()["token"]

        def set(self, case, data, context):
            case.headers = case.headers or {}
            case.headers["Authorization"] = f"Bearer {data}"

    schema.as_state_machine().run(
        settings=settings(
            max_examples=5,
            deadline=None,
            database=None,
            suppress_health_check=list(HealthCheck),
            phases=[Phase.generate],
        )
    )
    assert set(Counter(api.wsgi_app.config["expired_token_uses"]).values()) == {1}


@pytest.mark.parametrize(
    ("disabled_operation", "expected_rules"),
    [
        (
            "PATCH /users/{user_id}",
            [
                "PATCH_users_user_id___200_GetUserById__GET_users_user_id_",
                "POST_users___201_GetUserByUserId__GET_users_user_id_",
                "RANDOM__POST_users_",
            ],
        ),
        (
            "POST /users/",
            [
                "GET_users_user_id___200_UpdateUserById__PATCH_users_user_id_",
                "PATCH_users_user_id___200_GetUserById__GET_users_user_id_",
                "POST_users___201_GetUserByUserId__GET_users_user_id_",
                "POST_users___201_UpdateUserById__PATCH_users_user_id_",
            ],
        ),
    ],
    ids=["transition-target", "root"],
)
def test_stateful_disabled_for_operation_skips_rules(ctx, disabled_operation, expected_rules):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_dict(api.spec)
    schema.config.operations.operations.append(
        OperationConfig.from_dict({"include-name": disabled_operation, "phases": {"stateful": {"enabled": False}}})
    )

    # Rules never run the disabled operation; transitions out of it stay because their targets are enabled.
    state_machine = schema.as_state_machine()
    assert (
        sorted(name for name, value in state_machine.__dict__.items() if hasattr(value, "hypothesis_stateful_rule"))
        == expected_rules
    )


_ID_OBJECT = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}


def test_fk_consumer_with_producer_stays_root(ctx):
    # POST /photos consumes Album.id via `albumId`; Album has a producer, so POST /photos stays a reliable root.
    schema = ctx.openapi.load_schema(
        {
            "/albums": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"name": {"type": "string"}}}
                    ),
                    "responses": {"201": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
            "/photos": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "albumId": {"type": "integer"},
                                "title": {"type": "string"},
                            },
                            "required": ["albumId", "title"],
                        }
                    ),
                    "responses": {"201": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
            "/photos/{photoId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "photoId", {"type": "integer"})],
                    "responses": {"200": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
        }
    )

    state_machine = schema.as_state_machine()
    assert sorted(
        name for name, value in state_machine.__dict__.items() if hasattr(value, "hypothesis_stateful_rule")
    ) == [
        "POST_albums___201_PostAlbum__POST_photos",
        "POST_photos___201_GetPhoto__GET_photos_photoId_",
        "RANDOM__POST_albums",
        "RANDOM__POST_photos",
    ]


def test_unsatisfiable_fk_consumer_not_classified_as_root(ctx):
    # Nothing produces Album; the clean list endpoint keeps the fallback off, so the consumer's demotion shows.
    schema = ctx.openapi.load_schema(
        {
            "/photos": {
                "get": {
                    "responses": {
                        "200": {"content": {"application/json": {"schema": {"type": "array", "items": _ID_OBJECT}}}}
                    }
                },
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "albumId": {"type": "integer"},
                                "title": {"type": "string"},
                            },
                            "required": ["albumId", "title"],
                        }
                    ),
                    "responses": {"201": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                },
            },
            "/photos/{photoId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "photoId", {"type": "integer"})],
                    "responses": {"200": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
        }
    )

    state_machine = schema.as_state_machine()
    assert sorted(
        name for name, value in state_machine.__dict__.items() if hasattr(value, "hypothesis_stateful_rule")
    ) == [
        "GET_photos___200_GetPhoto__GET_photos_photoId_",
        "POST_photos___201_GetPhoto__GET_photos_photoId_",
        "RANDOM__GET_photos",
    ]


_GROUP_FILTER = {"name": "groupId", "in": "query", "schema": {"type": "integer"}}
_TEAM_ID = {"teamId": {"type": "integer"}}


def _json_body(schema):
    return {"requestBody": {"content": {"application/json": {"schema": schema}}}}


@pytest.mark.parametrize(
    ("list_parameters", "create", "is_root"),
    [
        (
            [],
            {"parameters": [{"name": "firstName", "in": "query", "required": False, "schema": {"type": "string"}}]},
            True,
        ),
        (
            [],
            {"parameters": [{"name": "groupId", "in": "query", "required": False, "schema": {"type": "integer"}}]},
            True,
        ),
        (
            [],
            {"parameters": [{"name": "groupId", "in": "query", "required": True, "schema": {"type": "integer"}}]},
            False,
        ),
        ([_GROUP_FILTER], _json_body({"type": "object", "properties": _TEAM_ID}), True),
        ([_GROUP_FILTER], _json_body({"type": "object", "properties": _TEAM_ID, "required": ["teamId"]}), False),
        ([_GROUP_FILTER], _json_body({"allOf": [{"$ref": "#/components/schemas/Membership"}]}), False),
        (
            [_GROUP_FILTER],
            _json_body(
                {
                    "type": "object",
                    "properties": {**_TEAM_ID, "membership": {"$ref": "#/components/schemas/Membership"}},
                }
            ),
            True,
        ),
        (
            [_GROUP_FILTER],
            _json_body(
                {
                    "type": "object",
                    "properties": {**_TEAM_ID, "membership": {"$ref": "#/components/schemas/Membership"}},
                    "required": ["membership"],
                }
            ),
            False,
        ),
        ([_GROUP_FILTER], {"parameters": [{"name": "X-Team-Id", "in": "header", "schema": {"type": "integer"}}]}, True),
        (
            [_GROUP_FILTER],
            {"parameters": [{"name": "teamId", "in": "cookie", "required": True, "schema": {"type": "integer"}}]},
            False,
        ),
    ],
    ids=[
        "optional-filter",
        "optional-foreign-key",
        "required-foreign-key",
        "optional-body-field",
        "required-body-field",
        "required-body-field-behind-reference",
        "optional-body-object",
        "required-body-object",
        "optional-header",
        "required-cookie",
    ],
)
def test_omittable_input_keeps_operation_as_root(ctx, list_parameters, create, is_root):
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "get": {
                    "parameters": list_parameters,
                    "responses": {
                        "200": {"content": {"application/json": {"schema": {"type": "array", "items": _ID_OBJECT}}}}
                    },
                },
                "post": {
                    **create,
                    "responses": {"201": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                },
            },
            "/users/{userId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                    "responses": {"200": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
        },
        components={
            "schemas": {"Membership": {"type": "object", "properties": _TEAM_ID, "required": ["teamId"]}},
        },
    )

    state_machine = schema.as_state_machine()
    assert sorted(
        name for name, value in state_machine.__dict__.items() if hasattr(value, "hypothesis_stateful_rule")
    ) == [
        "GET_users___200_GetUser__GET_users_userId_",
        "POST_users___201_GetUser__GET_users_userId_",
        "RANDOM__GET_users",
        *(["RANDOM__POST_users"] if is_root else []),
    ]


def test_path_foreign_key_without_required_flag_demotes_root(ctx):
    # Path parameters are always sent, whatever `required` says.
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "get": {
                    "parameters": [_GROUP_FILTER],
                    "responses": {
                        "200": {"content": {"application/json": {"schema": {"type": "array", "items": _ID_OBJECT}}}}
                    },
                }
            },
            "/teams/{teamId}/users": {
                "post": {
                    "parameters": [ctx.openapi.parameter("path", "teamId", {"type": "integer"}, required=None)],
                    "responses": {"201": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
            "/users/{userId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                    "responses": {"200": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
        }
    )

    state_machine = schema.as_state_machine()
    assert sorted(
        name for name, value in state_machine.__dict__.items() if hasattr(value, "hypothesis_stateful_rule")
    ) == [
        "GET_users___200_GetUser__GET_users_userId_",
        "POST_teams_teamId_users___201_GetUser__GET_users_userId_",
        "RANDOM__GET_users",
    ]


def test_self_referential_fk_creator_remains_root(ctx):
    person_request = {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
        "required": ["id", "name"],
    }
    schema = ctx.openapi.load_schema(
        {
            "/person": {
                "post": {
                    "requestBody": ctx.openapi.request_body(person_request),
                    "responses": {"201": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
            "/persons": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "array", "items": person_request}),
                    "responses": {"201": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
            "/person/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "responses": {"200": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
        }
    )
    state_machine = schema.as_state_machine()
    rule_names = sorted(
        name for name, value in state_machine.__dict__.items() if hasattr(value, "hypothesis_stateful_rule")
    )
    assert "RANDOM__POST_person" in rule_names, rule_names


def test_transitions_with_colliding_normalized_names_keep_separate_rules(ctx):
    # `/users` and `/users/` are distinct operations, but their transition labels collapse to one identifier.
    link = {"operationId": "getUser", "parameters": {"path.id": "$response.body#/id"}}
    list_operation = {
        "responses": {"200": {"content": {"application/json": {"schema": _ID_OBJECT}}, "links": {"GetUser": link}}}
    }
    schema = ctx.openapi.load_schema(
        {
            "/users": {"get": list_operation},
            "/users/": {"get": list_operation},
            "/users/{id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "responses": {"200": {"content": {"application/json": {"schema": _ID_OBJECT}}}},
                }
            },
        }
    )

    assert sorted(
        name for name, value in schema.as_state_machine().__dict__.items() if hasattr(value, "hypothesis_stateful_rule")
    ) == [
        "GET_users___200_GetUser__GET_users_id_",
        "GET_users___200_GetUser__GET_users_id__2",
        "RANDOM__GET_users",
        "RANDOM__GET_users_",
    ]


_ITEM_ID_PARAMETER = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}


@pytest.mark.parametrize(
    "broken",
    [
        {"parameters": [_ITEM_ID_PARAMETER, {"$ref": "#/components/parameters/Missing"}]},
        {
            "parameters": [
                _ITEM_ID_PARAMETER,
                {"name": "q", "in": "query", "required": True, "schema": {"$ref": "#/components/schemas/Missing"}},
            ]
        },
        {"parameters": [_ITEM_ID_PARAMETER], "requestBody": {"$ref": "#/components/requestBodies/Missing"}},
    ],
    ids=["parameter-ref", "parameter-schema-ref", "request-body-ref"],
)
def test_links_to_operations_with_unresolvable_references_are_skipped(ctx, broken):
    links = {
        "GetItem": {"operationId": "getItem", "parameters": {"id": "$response.body#/id"}},
        "AddChild": {"operationId": "addChild", "parameters": {"id": "$response.body#/id"}},
    }
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": {"content": {"application/json": {"schema": _ID_OBJECT}}, "links": links},
                    }
                }
            },
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [_ITEM_ID_PARAMETER],
                }
            },
            "/items/{id}/children": {
                "post": {"operationId": "addChild", "responses": {"201": {"description": "OK"}}, **broken}
            },
        }
    )

    assert [
        (link.source.label, link.target.label)
        for transitions in schema.as_state_machine()._transitions.operations.values()
        for link in transitions.outgoing
    ] == [("POST /items", "GET /items/{id}")]


def test_negative_step_with_link_provided_parameters_falls_back_to_positive(ctx):
    # The link fills the only parameter that could be negated; the step still has to run.
    operation = ctx.openapi.load_operation(
        "GET /users/{userId}",
        {
            "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
        },
    )
    strategy = operation.as_strategy(
        generation_mode=GenerationMode.NEGATIVE, phase=TestPhase.STATEFUL, path_parameters={"userId": 42}
    )
    modes = [case.meta.generation.mode for case in generate_many(strategy, 5)]
    assert set(modes) == {GenerationMode.POSITIVE}


def _users_api_with_optional_auth_header() -> FastAPI:
    app = FastAPI()
    users: dict[str, dict] = {}

    class NewUser(BaseModel):
        username: str
        email: str

    class User(NewUser):
        id: str

    @app.post("/users", response_model=User, status_code=201)
    def create_user(body: NewUser, authorization: str | None = Header(None)):
        user_id = str(uuid4())
        users[user_id] = {"id": user_id, **body.model_dump()}
        return users[user_id]

    @app.get("/users/{userId}", response_model=User, responses={404: {"description": "Not found"}})
    def get_user(userId: str, authorization: str | None = Header(None)):
        if userId not in users:
            raise HTTPException(404)
        return users[userId]

    @app.put("/users/{userId}", response_model=User, responses={404: {"description": "Not found"}})
    def update_user(userId: str, body: NewUser, authorization: str | None = Header(None)):
        if userId not in users:
            raise HTTPException(404)
        users[userId].update(body.model_dump())
        return users[userId]

    @app.delete("/users/{userId}", status_code=204, responses={404: {"description": "Not found"}})
    def delete_user(userId: str, authorization: str | None = Header(None)):
        if users.pop(userId, None) is None:
            raise HTTPException(404)

    return app


def test_long_scenarios_complete_requested_examples():
    schema = schemathesis.openapi.from_asgi("/openapi.json", app=_users_api_with_optional_auth_header())
    schema.config.generation.update(modes=list(GenerationMode))
    completed = []

    class Workflow(schema.as_state_machine()):
        def validate_response(self, response, case, additional_checks=None, **kwargs):
            pass

        def teardown(self):
            # A rejected scenario reaches teardown while its rejection is still propagating.
            if sys.exc_info()[1] is None:
                completed.append(True)

    Workflow.run(
        settings=settings(
            max_examples=20,
            stateful_step_count=20,
            deadline=None,
            database=None,
            suppress_health_check=list(HealthCheck),
            phases=[Phase.generate],
        )
    )
    assert len(completed) == 20


def test_positive_scenarios_are_never_rejected():
    # Rule sampling may disable every rule that is valid at a step; that must not discard the scenario.
    schema = schemathesis.openapi.from_asgi("/openapi.json", app=_users_api_with_optional_auth_header())
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    rejected = []

    class Workflow(schema.as_state_machine()):
        def validate_response(self, response, case, additional_checks=None, **kwargs):
            pass

        def teardown(self):
            # Running out of the data budget ends a scenario too, but it is not a rejection.
            error = sys.exc_info()[1]
            if error is not None and current_build_context().data.status is not Status.OVERRUN:
                rejected.append(error)

    Workflow.run(
        settings=settings(
            max_examples=20,
            stateful_step_count=10,
            deadline=None,
            database=None,
            suppress_health_check=list(HealthCheck),
            phases=[Phase.generate],
        )
    )
    assert rejected == []


def test_long_scenarios_follow_links_beyond_default_step_allowance():
    # How often one scenario follows links out of an operation scales with the configured scenario length.
    schema = schemathesis.openapi.from_asgi("/openapi.json", app=_users_api_with_optional_auth_header())
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    linked_calls = []

    class Workflow(schema.as_state_machine()):
        def setup(self):
            linked_calls.append(Counter())

        def step(self, input):
            if input.transition is not None:
                source = self.recorder.cases[input.transition.parent_id].value.operation.label
                linked_calls[-1][(source, input.case.operation.label)] += 1
            return super().step(input)

        def validate_response(self, response, case, additional_checks=None, **kwargs):
            pass

    Workflow.run(
        settings=settings(
            max_examples=10,
            stateful_step_count=20,
            deadline=None,
            database=None,
            suppress_health_check=list(HealthCheck),
            phases=[Phase.generate],
        )
    )
    assert max(max(calls.values(), default=0) for calls in linked_calls) > 2


def test_configured_headers_sent_on_every_step():
    schema = schemathesis.openapi.from_asgi(
        "/openapi.json",
        app=_users_api_with_optional_auth_header(),
        config=SchemathesisConfig.from_str(
            """
headers = { "X-Token" = "secret" }

[parameters]
"header.authorization" = "Bearer fixed"

[[operations]]
include-path = "/users/{userId}"
headers = { "X-User" = "known" }
"""
        ),
    )
    schema.config.generation.update(modes=list(GenerationMode))
    headers = set()

    class Workflow(schema.as_state_machine()):
        def validate_response(self, response, case, additional_checks=None, **kwargs):
            headers.add(
                (
                    case.operation.label,
                    case.headers.get("X-Token"),
                    case.headers.get("authorization"),
                    case.headers.get("X-User"),
                )
            )

    Workflow.run(
        settings=settings(
            max_examples=5,
            deadline=None,
            database=None,
            suppress_health_check=list(HealthCheck),
            phases=[Phase.generate],
        )
    )
    assert headers == {
        ("POST /users", "secret", "Bearer fixed", None),
        ("GET /users/{userId}", "secret", "Bearer fixed", "known"),
        ("PUT /users/{userId}", "secret", "Bearer fixed", "known"),
        ("DELETE /users/{userId}", "secret", "Bearer fixed", "known"),
    }


def test_linked_steps_keep_negative_share_of_scenario_starts(ctx, response_factory):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "GetItem": {"operationId": "getItem", "parameters": {"itemId": "$response.body#/id"}}
                            },
                        }
                    }
                }
            },
            "/items/{itemId}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [
                        ctx.openapi.parameter("path", "itemId", {"type": "integer"}),
                        ctx.openapi.parameter("query", "limit", {"type": "integer"}),
                    ],
                }
            },
        }
    )
    source = schema["/items"]["POST"]
    [link] = collect_transitions([source, schema["/items/{itemId}"]["GET"]]).operations[source.label].outgoing
    response = Response.from_requests(response_factory.requests(content=b'{"id": 42}', status_code=201), True)
    strategy = step_input_builder(target=link.target, link=link, modes=list(GenerationMode))(
        StepOutput(response=response, case=source.Case())
    )
    modes = Counter()

    # Enough draws to tell the 10% negative rate, skewed upwards by Hypothesis, from an even split between modes.
    @run_given(input=strategy, max_examples=200)
    def test(input):
        modes[input.case.meta.generation.mode] += 1

    assert 0 < modes[GenerationMode.NEGATIVE] / modes.total() < 0.45, modes


@pytest.mark.parametrize(
    ("target", "link_values", "id_location"),
    [
        (
            {
                "/owners/{owner}/items/{id}": {
                    "get": {
                        "operationId": "useItem",
                        "parameters": [
                            {"name": "owner", "in": "path", "required": True, "schema": {"type": "string"}},
                            {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}},
                        ],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
            {"parameters": {"owner": "$response.body#/items/*/owner", "id": "$response.body#/items/*/id"}},
            ParameterLocation.PATH,
        ),
        (
            {
                "/owners/{owner}/items": {
                    "put": {
                        "operationId": "useItem",
                        "parameters": [
                            {"name": "owner", "in": "path", "required": True, "schema": {"type": "string"}},
                        ],
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"id": {"type": "integer"}},
                                        "required": ["id"],
                                    }
                                }
                            },
                        },
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
            {
                "parameters": {"owner": "$response.body#/items/*/owner"},
                "requestBody": {"id": "$response.body#/items/*/id"},
            },
            ParameterLocation.BODY,
        ),
    ],
    ids=["parameters", "parameter-and-body"],
)
def test_wildcard_link_values_come_from_one_list_item(ctx, response_factory, target, link_values, id_location):
    schema = ctx.openapi.load_schema(
        {
            "/owners": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "UseItem": {
                                    "operationId": "useItem",
                                    **link_values,
                                    "x-schemathesis": {"is_inferred": True},
                                }
                            },
                        }
                    }
                }
            },
            **target,
        }
    )
    source = schema["/owners"]["POST"]
    [target_path] = target
    [method] = target[target_path]
    [link] = collect_transitions([source, schema[target_path][method]]).operations[source.label].outgoing
    content = b'{"items": [{"owner": "a", "id": 1}, {"owner": "b", "id": 2}, {"owner": "c", "id": 3}]}'
    response = Response.from_requests(response_factory.requests(content=content, status_code=201), True)
    strategy = step_input_builder(target=link.target, link=link, modes=[GenerationMode.POSITIVE])(
        StepOutput(response=response, case=source.Case())
    )
    pairs = []

    @run_given(input=strategy, max_examples=10)
    def test(input):
        if {(ParameterLocation.PATH, "owner"), (id_location, "id")} <= set(input.applied_parameters):
            ids = input.case.path_parameters if id_location is ParameterLocation.PATH else input.case.body
            pairs.append((input.case.path_parameters["owner"], ids["id"]))

    assert pairs
    assert [pair for pair in pairs if pair not in {("a", 1), ("b", 2), ("c", 3)}] == []


@pytest.mark.parametrize(
    ("link_values", "content"),
    [
        ({"parameters": {"userId": "$response.body#/id"}}, b'{"id": 2.0}'),
        (
            {"parameters": {"userId": "$response.body#/items/*/id"}, "x-schemathesis": {"is_inferred": True}},
            b'{"items": [{"id": 2.0}, {"id": 3.0}]}',
        ),
    ],
    ids=["single", "wildcard"],
)
def test_linked_whole_float_sent_as_integer(ctx, response_factory, link_values, content):
    # A JSON `2.0` is the integer `2`, but as text it reads "2.0", which servers may reject.
    user = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "requestBody": ctx.openapi.request_body(user),
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {"GetUser": {"operationId": "getUser", **link_values}},
                        }
                    },
                }
            },
            "/users/{userId}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                }
            },
        }
    )
    source = schema["/users"]["POST"]
    [link] = collect_transitions([source, schema["/users/{userId}"]["GET"]]).operations[source.label].outgoing
    response = Response.from_requests(response_factory.requests(content=content, status_code=201), True)
    strategy = step_input_builder(target=link.target, link=link, modes=[GenerationMode.POSITIVE])(
        StepOutput(response=response, case=source.Case())
    )
    values = []

    @run_given(input=strategy, max_examples=10)
    def test(input):
        if (ParameterLocation.PATH, "userId") in input.applied_parameters:
            values.append(input.case.path_parameters["userId"])

    assert {type(value) for value in values} == {int}


@pytest.mark.parametrize(
    ("target_items", "expected"),
    [({}, GenerationMode.POSITIVE), ({"maxLength": 2, "maximum": 2}, GenerationMode.NEGATIVE)],
    ids=["valid", "invalid"],
)
@pytest.mark.parametrize(
    "items", [{"enum": ["a b", "c/d"]}, {"type": "integer", "minimum": 100}], ids=["text", "integer"]
)
@pytest.mark.parametrize(
    ("location", "style"),
    [
        ("path", {}),
        ("path", {"style": "label", "explode": True}),
        ("query", {"explode": False}),
        ("query", {"explode": True}),
        ("query", {"style": "pipeDelimited", "explode": False}),
        ("header", {}),
    ],
    ids=["path", "path-label", "query", "query-exploded", "query-pipes", "header"],
)
def test_linked_array_is_validated_by_its_items(ctx, response_factory, location, style, items, target_items, expected):
    def ids(items):
        schema = {"type": "array", "minItems": 2, "maxItems": 3, "items": items}
        return {"name": "ids", "in": location, "required": True, "schema": schema, **style}

    suffix = "/{ids}" if location == "path" else ""
    schema = ctx.openapi.load_schema(
        {
            f"/users{suffix}": {
                "get": {
                    "parameters": [ids(items)],
                    "responses": {
                        "200": {
                            "description": "OK",
                            "links": {
                                "GetOrders": {
                                    "operationId": "getOrders",
                                    "parameters": {"ids": f"$request.{location}.ids"},
                                }
                            },
                        }
                    },
                }
            },
            f"/orders{suffix}": {
                "get": {
                    "operationId": "getOrders",
                    "parameters": [ids({"type": items.get("type", "string"), **target_items})],
                }
            },
        }
    )
    source = schema[f"/users{suffix}"]["GET"]
    [link] = collect_transitions([source, schema[f"/orders{suffix}"]["GET"]]).operations[source.label].outgoing
    response = Response.from_requests(response_factory.requests(content=b"{}", status_code=200), True)
    modes = set()

    @run_given(case=source.as_strategy(), data=st.data(), max_examples=10)
    def test(case, data):
        output = StepOutput(response=response, case=case)
        step = data.draw(step_input_builder(target=link.target, link=link, modes=[GenerationMode.POSITIVE])(output))
        if step.applied_parameters:
            modes.add(step.case.meta.generation.mode)

    assert modes == {expected}


@pytest.mark.parametrize(
    ("link_values", "expected"),
    [
        ({"parameters": {"userId": "$response.body#/id"}}, "a%2541b"),
        (
            {"parameters": {"userId": "$response.body#/items/*/id"}, "x-schemathesis": {"is_inferred": True}},
            "a%2541b",
        ),
        ({"parameters": {"userId": "x-{$response.body#/id}"}}, "x-a%2541b"),
        ({"parameters": {"userId": "$response.header.X-Id"}}, "a%2541b"),
        ({"parameters": {"userId": "$request.query.id"}}, "a%2541b"),
        ({"parameters": {"userId": "$request.path.teamId"}}, "a%2541b"),
        ({"parameters": {"userId": "$response.header.Location#regex:/users/(.+)"}}, "a%2541b"),
        ({"parameters": {"userId": "a%2541b"}}, "a%2541b"),
    ],
    ids=["body", "wildcard", "embedded", "header", "request-query", "request-path", "part-of-url", "constant"],
)
def test_linked_path_value_keeps_percent_escapes(ctx, response_factory, link_values, expected):
    # The server must read `a%41b`; recorded path parameters, URLs and constants are percent-encoded already.
    schema = ctx.openapi.load_schema(
        {
            "/teams/{teamId}/users": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter("path", "teamId", {"type": "string"}),
                        ctx.openapi.parameter("query", "id", {"type": "string"}),
                    ],
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {"GetUser": {"operationId": "getUser", **link_values}},
                        }
                    },
                }
            },
            "/users/{userId}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "string", "pattern": "a%41b$"})],
                }
            },
        }
    )
    source = schema["/teams/{teamId}/users"]["POST"]
    [link] = collect_transitions([source, schema["/users/{userId}"]["GET"]]).operations[source.label].outgoing
    response = Response.from_requests(
        response_factory.requests(
            content=b'{"id": "a%41b", "items": [{"id": "a%41b"}, {"id": "a%41b"}]}',
            headers={"X-Id": "a%41b", "Location": "/users/a%2541b"},
            status_code=201,
        ),
        True,
    )
    case = source.Case(path_parameters={"teamId": "a%2541b"}, query={"id": "a%41b"})
    strategy = step_input_builder(target=link.target, link=link, modes=[GenerationMode.POSITIVE])(
        StepOutput(response=response, case=case)
    )
    linked = set()

    @run_given(input=strategy, max_examples=10)
    def test(input):
        if (ParameterLocation.PATH, "userId") in input.applied_parameters:
            linked.add((input.case.path_parameters["userId"], input.case.meta.generation.mode))

    assert linked == {(expected, GenerationMode.POSITIVE)}


@pytest.mark.parametrize("path_id", ["a b", "a%41b", "x/y", "1,2"])
@pytest.mark.parametrize("is_inferred", [False, True], ids=["declared", "inferred"])
def test_link_sends_request_path_value_decoded(ctx, response_factory, is_inferred, path_id):
    # Cases store path parameters percent-encoded; only another path parameter takes them as stored.
    link = {
        "operationId": "copyFolder",
        "parameters": {
            "path.target": "$request.path.id",
            "query.folder": "$request.path.id",
            "header.X-Folder": "id-{$request.path.id}",
            "cookie.folder": "$request.path.id#regex:(.+)",
        },
        "requestBody": {"folder": {"id": "$request.path.id", "part": "$request.path.id#regex:(.+)"}},
        "x-schemathesis": {"is_inferred": is_inferred},
    }
    schema = ctx.openapi.load_schema(
        {
            "/folders/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"description": "OK", "links": {"Copy": link}}},
                }
            },
            "/copies/{target}": {
                "post": {
                    "operationId": "copyFolder",
                    "parameters": [
                        ctx.openapi.parameter("path", "target", {"type": "string"}),
                        ctx.openapi.parameter("query", "folder", {"type": "string"}),
                        ctx.openapi.parameter("header", "X-Folder", {"type": "string"}),
                        ctx.openapi.parameter("cookie", "folder", {"type": "string"}),
                    ],
                    "requestBody": ctx.openapi.request_body({"type": "object"}),
                }
            },
        }
    )
    source = schema["/folders/{id}"]["GET"]
    [transition] = collect_transitions([source, schema["/copies/{target}"]["POST"]]).operations[source.label].outgoing
    stored = quote(path_id, safe="")
    response = Response.from_requests(response_factory.requests(content=b"{}", status_code=200), True)

    extracted = transition.extract(StepOutput(response=response, case=source.Case(path_parameters={"id": stored})))

    assert (
        {
            container: {name: parameter.value.ok() for name, parameter in parameters.items()}
            for container, parameters in extracted.parameters.items()
        },
        extracted.request_body.value.ok(),
    ) == (
        {
            "path_parameters": {"target": stored},
            "query": {"folder": path_id},
            "headers": {"X-Folder": f"id-{path_id}"},
            "cookies": {"folder": path_id},
        },
        {"folder": {"id": path_id, "part": path_id}},
    )


@pytest.mark.parametrize("is_inferred", [False, True], ids=["declared", "inferred"])
@pytest.mark.parametrize(
    ("location", "style", "item_type", "array"),
    [
        ("path", {}, "string", ["b,c", "d e"]),
        ("path", {}, "integer", [1, 20]),
        ("path", {"style": "label"}, "string", ["b,c", "d e"]),
        ("path", {"style": "label", "explode": True}, "string", ["b,c", "d e"]),
        ("path", {"style": "matrix"}, "string", ["b,c", "d e"]),
        ("path", {"style": "matrix", "explode": True}, "string", ["b,c", "d e"]),
        ("query", {"explode": False}, "string", ["b,c", "d e"]),
        ("query", {"explode": False}, "integer", [1, 20]),
        ("query", {"explode": False}, "string", [""]),
        ("query", {"explode": True}, "integer", [1, 20]),
        ("query", {"explode": True, "allowReserved": True}, "string", ["b,c", "d/e"]),
        ("query", {"style": "pipeDelimited", "explode": False}, "string", ["b|c", "d e"]),
        ("query", {"style": "spaceDelimited", "explode": False}, "string", ["b,c", "d"]),
        ("header", {}, "string", ["b", "d e"]),
        ("header", {}, "integer", [1, 20]),
        (
            "header",
            {"schema": {"type": "array", "items": [{"type": "integer"}, {"type": "string"}], "enum": [[1, "2"]]}},
            None,
            [1, "2"],
        ),
        (
            "header",
            {"schema": {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}], "enum": [[1, "2"]]}},
            None,
            [1, "2"],
        ),
    ],
)
def test_link_sends_array_parameter_as_array_in_body(
    ctx, response_factory, location, style, item_type, array, is_inferred
):
    expression = f"$request.{location}.ids"
    body = {"ids": expression, "nested": [{"ids": expression}]}
    link = {
        "operationId": "createOrder",
        "parameters": {"body.direct": expression},
        "requestBody": body,
        "x-schemathesis": {"is_inferred": is_inferred},
    }
    ids = {"type": "array", "items": {"type": item_type}, "enum": [array]}
    path = "/users/{ids}" if location == "path" else "/users"
    schema = ctx.openapi.load_schema(
        {
            path: {
                "get": {
                    "parameters": [{"name": "ids", "in": location, "required": True, "schema": ids, **style}],
                    "responses": {"200": {"description": "OK", "links": {"CreateOrder": link}}},
                }
            },
            "/orders": {
                "post": {"operationId": "createOrder", "requestBody": ctx.openapi.request_body({"type": "object"})}
            },
        },
        version="3.1.0" if "prefixItems" in style.get("schema", {}) else "3.0.2",
    )
    source = schema[path]["GET"]
    [transition] = collect_transitions([source, schema["/orders"]["POST"]]).operations[source.label].outgoing
    response = Response.from_requests(response_factory.requests(content=b"{}", status_code=200), True)

    @run_given(case=source.as_strategy(), max_examples=1)
    def test(case):
        output = StepOutput(response=response, case=case)
        extracted = transition.extract(output)
        replayed = schema.resolve_link_value(ParameterLocation.BODY, body, output, NOT_SET)

        expected = {"ids": array, "nested": [{"ids": array}]}
        assert (
            extracted.parameters["body"]["direct"].value.ok(),
            extracted.request_body.value.ok(),
            replayed,
        ) == (array, expected, expected)
        omitted = StepOutput(response=response, case=source.Case())
        assert schema.resolve_link_value(ParameterLocation.BODY, body, omitted, NOT_SET) is UNRESOLVABLE


def test_test_case_runs_in_process(ctx):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    test_case = schema.as_state_machine().TestCase

    class QuickTestCase(test_case):
        settings = settings(test_case.settings, max_examples=2, stateful_step_count=2, database=None)

    QuickTestCase().runTest()
    assert {request.method for request in api.requests} >= {"POST"}


# Replaying one API's saved scenarios into another API's state machine changes which failures it finds.
def test_saved_scenarios_are_kept_per_schema(ctx):
    users_crud = ctx.openapi.apps.users_crud().schema_url
    keys = saved_example_keys(schemathesis.openapi.from_url(users_crud).as_state_machine())
    assert keys == saved_example_keys(schemathesis.openapi.from_url(users_crud).as_state_machine())
    linked_users = ctx.openapi.apps.linked_users().schema_url
    assert keys.isdisjoint(saved_example_keys(schemathesis.openapi.from_url(linked_users).as_state_machine()))


def test_rule_names_stay_unique_when_operation_labels_normalize_alike(ctx):
    links = {"Next": {"operationId": "next", "parameters": {}}}
    schema = ctx.openapi.load_schema(
        {
            path: {"get": {"responses": {"200": {"description": "OK", "links": links}}}}
            for path in ("/users", "/users/", "/users-", "/users_")
        }
        | {"/next": {"get": {"operationId": "next", "responses": {"200": {"description": "OK"}}}}}
    )
    state_machine = schema.as_state_machine()
    assert sorted(name for name in vars(state_machine) if name.startswith("RANDOM__GET_users")) == [
        "RANDOM__GET_users",
        "RANDOM__GET_users_",
        "RANDOM__GET_users__2",
        "RANDOM__GET_users__3",
    ]

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import threading

import pytest
from flask import jsonify, request
from hypothesis import strategies as st
from hypothesis.vendor.pretty import pretty

import schemathesis
from schemathesis.config import GenerationConfig
from schemathesis.core import deserialization
from schemathesis.core.error_feedback.store import ErrorFeedbackStore, Observation, ObservationKind, SizeBoundPayload
from schemathesis.core.parameters import ParameterLocation
from schemathesis.engine import events
from schemathesis.engine.run import PhaseName
from schemathesis.generation.feedback import FeedbackSources
from schemathesis.generation.hypothesis import examples
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.meta import TestPhase
from schemathesis.generation.modes import GenerationMode
from schemathesis.generation.value import GeneratedValue
from schemathesis.resources import PoolPick, record_delete_if_successful
from schemathesis.resources.descriptors import Cardinality, ResourceDescriptor
from schemathesis.resources.repository import (
    MAX_CONTEXTS_PER_TYPE,
    PER_CONTEXT_CAPACITY,
    ResourceRepository,
)
from schemathesis.specs.openapi._hypothesis import openapi_cases
from schemathesis.specs.openapi.examples import get_strategies_from_examples
from schemathesis.specs.openapi.extra_data_source import OpenApiExtraDataSource, ParameterRequirement
from schemathesis.specs.openapi.semantic_pool import SemanticValueIndex
from schemathesis.specs.openapi.stateful.dependencies.models import InputSlot, ResourceDefinition
from test.apps.catalog.openapi import basic
from test.utils import EventStream, objects_at, run_given

USER_RESOURCE = "User"
POST_USERS = "POST /users"
CREATED = 201
SCHEMA_WITH_ID = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
RESPONSE_WITH_ID = {"content": {"application/json": {"schema": SCHEMA_WITH_ID}}}
ERROR_RESPONSE = {
    "description": "Error",
    "content": {"application/json": {"schema": {"type": "object", "properties": {"message": {"type": "string"}}}}},
}


@pytest.fixture
def user_schema_builder(ctx):
    def build(*, status_code="201", response_schema=None, extra_endpoints=None):
        if response_schema is None:
            response_schema = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}

        paths = {
            "/users": {
                "post": {"responses": {status_code: {"content": {"application/json": {"schema": response_schema}}}}}
            },
            # A consumer of `User.id` keeps the descriptor past the orphan-resource filter.
            "/users/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        }
        if extra_endpoints:
            paths.update(extra_endpoints)

        return ctx.openapi.load_schema(paths)

    return build


def _named_user_schema(ctx, user_schema_builder):
    user = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
        "required": ["id", "name"],
    }
    get_endpoint = {
        "/users/{user_id}": {
            "get": {
                "operationId": "getUser",
                "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "string"})],
                "responses": {"200": ctx.openapi.response(user)},
            }
        }
    }
    return user_schema_builder(response_schema=user, extra_endpoints=get_endpoint)


@pytest.fixture
def user_schema(user_schema_builder):
    return user_schema_builder()


@pytest.fixture
def user_data_source(user_schema):
    return user_schema.create_extra_data_source()


def test_repr_survives_concurrent_semantic_pool_writes(user_data_source):
    # Hypothesis prints strategy args on rejected inputs; that render must not walk the live pool other workers mutate.
    index = SemanticValueIndex()
    for i in range(200):
        index.add(
            type_token="string",
            format_token=f"fmt-{i}",
            pattern_hash=None,
            normalized_name=None,
            value=f"v{i}",
            source_operation=POST_USERS,
        )
    user_data_source.semantic_index = index

    errors: list[Exception] = []
    stop = threading.Event()

    def record() -> None:
        i = 200
        while not stop.is_set():
            index.add(
                type_token="string",
                format_token=f"fmt-{i}",
                pattern_hash=None,
                normalized_name=None,
                value=f"v{i}",
                source_operation=POST_USERS,
            )
            i += 1

    worker = threading.Thread(target=record)
    worker.start()
    try:
        for _ in range(500):
            try:
                pretty(user_data_source)
            except Exception as exc:
                errors.append(exc)
                break
    finally:
        stop.set()
        worker.join()

    assert not errors, errors[0]


def test_iter_instances_survives_concurrent_writes():
    # One worker draws from the pool while another records responses into it.
    repository = ResourceRepository(
        [
            ResourceDescriptor(
                resource_name="Item",
                operation="GET /items",
                status_code="200",
                pointer="",
                cardinality=Cardinality.ONE,
            )
        ]
    )

    errors: list[Exception] = []
    stop = threading.Event()

    def record() -> None:
        i = 0
        while not stop.is_set():
            repository.record_response(
                operation="GET /items",
                status_code=200,
                payload={"id": str(i)},
                context={"parent": i % (MAX_CONTEXTS_PER_TYPE * 2)},
            )
            i += 1

    worker = threading.Thread(target=record)
    worker.start()
    try:
        for _ in range(100000):
            try:
                repository.iter_instances("Item")
            except Exception as exc:
                errors.append(exc)
                break
    finally:
        stop.set()
        worker.join()

    assert not errors, errors[0]


def test_store_single_resource(user_data_source):
    user_data_source.repository.record_response(
        operation=POST_USERS, status_code=CREATED, payload={"id": "123", "name": "Jane"}
    )
    resources = list(user_data_source.repository.iter_instances(USER_RESOURCE))
    assert len(resources) == 1
    assert resources[0].data["id"] == "123"


def test_ignore_non_matching_status_code(user_data_source):
    # Non-2xx responses should be ignored even though the schema expects 2xx
    user_data_source.repository.record_response(operation=POST_USERS, status_code=404, payload={"id": "1"})
    assert list(user_data_source.repository.iter_instances(USER_RESOURCE)) == []


@pytest.mark.parametrize(
    ("responses", "status_code"),
    [
        ({"201": RESPONSE_WITH_ID}, 200),
        ({"201": RESPONSE_WITH_ID, "default": ERROR_RESPONSE}, 200),
        ({"200": RESPONSE_WITH_ID, "201": {"description": "Created"}}, 201),
        (
            {
                "200": RESPONSE_WITH_ID,
                "201": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/UserCreated"}}}},
            },
            201,
        ),
    ],
    ids=["no-default", "default", "bodyless-201", "unconsumed-201"],
)
def test_lenient_2xx_matching(ctx, case_factory, response_factory, responses, status_code):
    # A 2xx status documenting no body, or a body nothing reads, still records under the documented 2xx resource.
    schema = ctx.openapi.load_schema(
        {
            "/users": {"post": {"responses": responses}},
            "/users/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                }
            },
        },
        components={"schemas": {"UserCreated": SCHEMA_WITH_ID}},
    )
    operation = schema["/users"]["POST"]
    data_source = schema.create_extra_data_source()

    data_source.record_response(
        operation=operation,
        response=response_factory.core(status_code=status_code, content=b'{"id": "1"}'),
        case=case_factory(operation=operation),
    )

    assert [instance.data for instance in data_source.repository.iter_instances(USER_RESOURCE)] == [{"id": "1"}]


def test_many_cardinality_extracts_each_item(user_schema_builder):
    array_schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            }
        },
    }
    schema = user_schema_builder(response_schema=array_schema)
    data_source = schema.create_extra_data_source()

    payload = {"items": [{"id": "a"}, {"id": "b"}]}
    data_source.repository.record_response(operation=POST_USERS, status_code=CREATED, payload=payload)

    resources = list(data_source.repository.iter_instances(USER_RESOURCE))
    assert {instance.data["id"] for instance in resources} == {"a", "b"}


def test_wildcard_pointer_unresolvable_before_wildcard_yields_no_entries():
    # The payload lacks the wildcard pointer's literal prefix, so extraction yields nothing.
    repository = ResourceRepository(
        [
            ResourceDescriptor(
                resource_name="Item",
                operation="GET /items",
                status_code="200",
                pointer="/missing/*/id",
                cardinality=Cardinality.MANY,
            )
        ]
    )
    repository.record_response(operation="GET /items", status_code=200, payload={"data": [{"id": "a"}]})
    assert repository.iter_instances("Item") == ()


def test_wildcard_many_pointer_keeps_single_objects_and_drops_primitives():
    repository = ResourceRepository(
        [
            ResourceDescriptor(
                resource_name="Member",
                operation="GET /groups",
                status_code="200",
                pointer="/groups/*/members",
                cardinality=Cardinality.MANY,
            )
        ]
    )
    repository.record_response(
        operation="GET /groups",
        status_code=200,
        payload={"groups": [{"members": [{"id": "a"}]}, {"members": {"id": "b"}}, {"members": "c"}]},
    )
    assert [instance.data for instance in repository.iter_instances("Member")] == [{"id": "a"}, {"id": "b"}]


def test_seed_input_values_skips_empty_buckets():
    repository = ResourceRepository([])
    repository.seed_input_values({"User": {}, "Pet": {"id": "1"}}, source="config")
    assert repository.iter_instances("User") == ()
    assert [(i.data, i.source_operation, i.status_code) for i in repository.iter_instances("Pet")] == [
        ({"id": "1"}, "config", 200)
    ]


def test_record_request_ignores_unusable_slots(ctx):
    operation = ctx.openapi.load_operation(
        "POST /users/{user_id}",
        {
            "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "string"})],
            "requestBody": ctx.openapi.request_body({}, required=None),
        },
    )
    user = ResourceDefinition.inferred_from_parameter("User", "id")
    slots = [
        InputSlot(
            resource=user, resource_field=None, parameter_name="user_id", parameter_location=ParameterLocation.PATH
        ),
        InputSlot(resource=user, resource_field="id", parameter_name=0, parameter_location=ParameterLocation.BODY),
        InputSlot(
            resource=user, resource_field="id", parameter_name="owner_id", parameter_location=ParameterLocation.BODY
        ),
    ]
    repository = ResourceRepository([])
    repository.record_request(
        operation=operation.label,
        inputs=slots,
        case=operation.Case(path_parameters={"user_id": "u1"}, body=["x"]),
        status_code=200,
    )
    assert repository.iter_instances("User") == ()


@pytest.mark.parametrize(
    ("paths", "components", "payload", "operation_label", "resource_name", "id_field", "expected_ids"),
    [
        pytest.param(
            {
                "/volumes": {
                    "get": {
                        "operationId": "listVolumes",
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "Volumes": {
                                                    "type": "array",
                                                    "items": {
                                                        "type": "object",
                                                        "properties": {
                                                            "Name": {"type": "string"},
                                                            "Driver": {"type": "string"},
                                                        },
                                                        "required": ["Name", "Driver"],
                                                    },
                                                },
                                                "Warnings": {"type": "array", "items": {"type": "string"}},
                                            },
                                            "required": ["Volumes"],
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/volumes/{Name}": {
                    "get": {
                        "operationId": "getVolume",
                        "parameters": [{"name": "Name", "in": "path", "required": True, "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                    }
                },
            },
            {},
            {"Volumes": [{"Name": "v1", "Driver": "local"}, {"Name": "v2", "Driver": "local"}], "Warnings": []},
            "GET /volumes",
            "Volume",
            "Name",
            {"v1", "v2"},
            id="multi-array-root-docker-volumes",
        ),
        pytest.param(
            {
                "/sources/{sourceId}/fields": {
                    "get": {
                        "operationId": "listFields",
                        "parameters": [
                            {"name": "sourceId", "in": "path", "required": True, "schema": {"type": "string"}}
                        ],
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "source_fields": {
                                                    "type": "array",
                                                    "items": {
                                                        "type": "object",
                                                        "properties": {
                                                            "id": {"type": "string"},
                                                            "label": {"type": "string"},
                                                        },
                                                        "required": ["id"],
                                                    },
                                                },
                                                "total": {"type": "integer"},
                                            },
                                            "required": ["source_fields"],
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/sources/{sourceId}/fields/{id}": {
                    "get": {
                        "operationId": "getField",
                        "parameters": [
                            {"name": "sourceId", "in": "path", "required": True, "schema": {"type": "string"}},
                            {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                        ],
                        "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                    }
                },
            },
            {},
            {"source_fields": [{"id": "f1", "label": "L1"}, {"id": "f2", "label": "L2"}], "total": 2},
            "GET /sources/{sourceId}/fields",
            "Field",
            "id",
            {"f1", "f2"},
            id="snake-case-wrapper-with-total-sibling",
        ),
        pytest.param(
            {
                "/services/{serviceId}/compliance": {
                    "get": {
                        "operationId": "listCompliance",
                        "parameters": [
                            {"name": "serviceId", "in": "path", "required": True, "schema": {"type": "string"}}
                        ],
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "compliance": {
                                                    "type": "array",
                                                    "items": {
                                                        "type": "object",
                                                        "properties": {
                                                            "id": {"type": "string"},
                                                            "status": {"type": "string"},
                                                        },
                                                        "required": ["id"],
                                                    },
                                                },
                                                "count": {"type": "integer"},
                                            },
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/services/{serviceId}/compliance/{id}": {
                    "get": {
                        "operationId": "getCompliance",
                        "parameters": [
                            {"name": "serviceId", "in": "path", "required": True, "schema": {"type": "string"}},
                            {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                        ],
                        "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                    }
                },
            },
            {},
            {"compliance": [{"id": "C1", "status": "ok"}, {"id": "C2", "status": "ok"}], "count": 2},
            "GET /services/{serviceId}/compliance",
            "Compliance",
            "id",
            {"C1", "C2"},
            id="singular-wrapper-noun-array",
        ),
        pytest.param(
            {
                "/products": {
                    "get": {
                        "operationId": "listProducts",
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "records": {
                                                    "type": "array",
                                                    "items": {
                                                        "type": "object",
                                                        "properties": {
                                                            "id": {"type": "string"},
                                                            "name": {"type": "string"},
                                                        },
                                                        "required": ["id"],
                                                    },
                                                },
                                                "totalSize": {"type": "integer"},
                                                "done": {"type": "boolean"},
                                            },
                                            "required": ["records", "totalSize", "done"],
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/products/{id}": {
                    "get": {
                        "operationId": "getProduct",
                        "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                    }
                },
            },
            {},
            {"records": [{"id": "p1", "name": "n1"}, {"id": "p2", "name": "n2"}], "totalSize": 2, "done": True},
            "GET /products",
            "Product",
            "id",
            {"p1", "p2"},
            id="generic-wrapper-word-salesforce",
        ),
        pytest.param(
            {
                "/teams/statuses": {
                    "get": {
                        "operationId": "listTeamStatuses",
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "additionalProperties": {
                                                "type": "object",
                                                "properties": {"qual_average": {"type": "number"}},
                                            },
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/teams/{teamId}": {
                    "get": {
                        "operationId": "getTeam",
                        "parameters": [
                            {"name": "teamId", "in": "path", "required": True, "schema": {"type": "string"}}
                        ],
                        "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                    }
                },
            },
            {},
            {"frc1": {"qual_average": 95.0}, "frc2": {"qual_average": 87.0}},
            "GET /teams/statuses",
            "Team",
            "teamId",
            {"frc1", "frc2"},
            id="map-by-id-keys-are-identifiers",
        ),
        pytest.param(
            {
                "/widgets": {
                    "get": {
                        "operationId": "listWidgetMap",
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "additionalProperties": {
                                                "type": "object",
                                                "properties": {"label": {"type": "string"}},
                                            },
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/widgets/{widgetId}": {
                    "get": {
                        "operationId": "getWidget",
                        "parameters": [
                            {"name": "widgetId", "in": "path", "required": True, "schema": {"type": "string"}}
                        ],
                        "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                    }
                },
            },
            {},
            {"w1": {"label": "L1"}, "w2": {"label": "L2"}},
            "GET /widgets",
            "Widget",
            "widgetId",
            {"w1", "w2"},
            id="map-by-id-single-segment-path",
        ),
        pytest.param(
            {
                "/flights": {
                    "get": {
                        "operationId": "listFlights",
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "#/components/schemas/CustomResponseFlightPage"}
                                    }
                                }
                            }
                        },
                    }
                },
                "/flights/{id}": {
                    "get": {
                        "operationId": "getFlight",
                        "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                    }
                },
            },
            {
                "schemas": {
                    "Flight": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                        "required": ["id"],
                    },
                    "FlightPage": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "array", "items": {"$ref": "#/components/schemas/Flight"}},
                            "pageNumber": {"type": "integer"},
                            "pageSize": {"type": "integer"},
                        },
                    },
                    "CustomResponseFlightPage": {
                        "type": "object",
                        "properties": {
                            "response": {"$ref": "#/components/schemas/FlightPage"},
                            "status": {"type": "string"},
                            "time": {"type": "string"},
                        },
                    },
                }
            },
            {
                "response": {
                    "content": [{"id": "f1", "name": "n1"}, {"id": "f2", "name": "n2"}],
                    "pageNumber": 0,
                    "pageSize": 20,
                },
                "status": "200 OK",
                "time": "2026-04-30T00:00:00Z",
            },
            "GET /flights",
            "Flight",
            "id",
            {"f1", "f2"},
            id="spring-nested-envelope",
        ),
    ],
)
def test_pool_captures_individuals_from_get_list_envelope(
    ctx, paths, components, payload, operation_label, resource_name, id_field, expected_ids
):
    schema = ctx.openapi.load_schema(paths, components=components)
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation=operation_label, status_code=200, payload=payload)
    resources = list(data_source.repository.iter_instances(resource_name))
    assert {instance.data.get(id_field) for instance in resources} == expected_ids


def test_pool_map_by_id_unrecoverable_path_emits_no_descriptor(ctx):
    # A path of only parameter segments names no resource.
    schema = ctx.openapi.load_schema(
        {
            "/{slug}": {
                "get": {
                    "operationId": "rootMap",
                    "parameters": [ctx.openapi.parameter("path", "slug", {"type": "string"})],
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "additionalProperties": {
                                            "type": "object",
                                            "properties": {"value": {"type": "string"}},
                                        },
                                    }
                                }
                            }
                        }
                    },
                }
            }
        }
    )
    descriptors = [d for d in schema.analysis.resource_descriptors if d.operation == "GET /{slug}"]
    assert descriptors == []


def test_orphan_resource_descriptors_are_filtered(ctx):
    # Nothing consumes Widget, so a descriptor would fill a bucket nothing reads.
    schema = ctx.openapi.load_schema(
        {
            "/widgets": {
                "post": {
                    "operationId": "createWidget",
                    "responses": {"201": RESPONSE_WITH_ID},
                }
            }
        }
    )
    assert [d.resource_name for d in schema.analysis.resource_descriptors] == []


def test_descriptor_kept_when_consumer_exists(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/widgets": {
                "post": {
                    "operationId": "createWidget",
                    "responses": {"201": RESPONSE_WITH_ID},
                }
            },
            "/widgets/{id}": {
                "get": {
                    "operationId": "getWidget",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                }
            },
        }
    )
    assert [d.resource_name for d in schema.analysis.resource_descriptors] == ["Widget"]


def test_captured_variants_filter_values_invalid_for_destination(ctx):
    # Producer accepts `id: 0` but consumer's path requires `minimum: 1`; pool injection must filter.
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"id": {"type": "integer"}},
                                    }
                                }
                            }
                        }
                    },
                }
            },
            "/items/{itemId}/sync": {
                "post": {
                    "operationId": "syncItem",
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "integer", "minimum": 1})],
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": 0})
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": 5})

    sync_operation = schema["/items/{itemId}/sync"]["POST"]
    # A schema for the same location can change between cases, e.g. once the API reports a constraint.
    variants = data_source.get_captured_variants(
        operation=sync_operation,
        location=ParameterLocation.PATH,
        schema={"type": "object", "properties": {"itemId": {"type": "integer"}}},
    )
    assert [v.overlay for v in variants] == [{"itemId": 0}, {"itemId": 5}]

    variants = data_source.get_captured_variants(
        operation=sync_operation, location=ParameterLocation.PATH, schema=sync_operation.path_parameters.schema
    )

    assert [v.overlay for v in variants] == [{"itemId": 5}]
    assert variants[0].draws[0].source_operation == "POST /items"
    assert variants[0].draws[0].parameter_name == "itemId"


@pytest.mark.parametrize("phase", [TestPhase.EXAMPLES, TestPhase.FUZZING], ids=["examples", "fuzzing"])
@pytest.mark.parametrize(
    "note", [{"type": "string"}, {"$ref": "#/components/schemas/Note"}], ids=["flat", "nested-ref"]
)
def test_captured_values_reach_body_behind_ref(ctx, note, phase):
    item = {"type": "object", "properties": {"id": {"type": "integer"}}}
    schema = ctx.openapi.load_schema(
        {
            "/items": {"post": {"responses": {"201": ctx.openapi.response(item)}}},
            "/items/{itemId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "integer"})],
                    "responses": {"200": ctx.openapi.response(item)},
                }
            },
            "/orders": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Order"}),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        },
        components={
            "schemas": {
                "Note": {"type": "string"},
                "Order": {
                    "type": "object",
                    "required": ["itemId"],
                    "properties": {"itemId": {"type": "integer"}, "note": note},
                },
            }
        },
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": 987654})
    operation = schema["/orders"]["POST"]
    feedback = FeedbackSources(extra_data_source=data_source)

    if phase == TestPhase.EXAMPLES:
        strategies = get_strategies_from_examples(operation, feedback=feedback, fill_missing=True)
        assert [examples.generate_one(strategy).body for strategy in strategies] == [{"itemId": 987654}]
    else:
        cases = generate_many(operation.as_strategy(feedback=feedback), 30)
        assert any(isinstance(case.body, dict) and case.body.get("itemId") == 987654 for case in cases)


@pytest.mark.parametrize("phase", [TestPhase.EXAMPLES, TestPhase.FUZZING], ids=["examples", "fuzzing"])
def test_captured_whole_float_reused_as_integer(ctx, phase):
    # A JSON `2.0` is the integer `2`, but as text it reads "2.0", which servers may reject.
    item = {"type": "object", "properties": {"id": {"type": "integer"}}}
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {"responses": {"201": ctx.openapi.response(item)}},
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "itemId", {"type": "integer"}, required=None)],
                },
            },
        },
        version="3.1.0",
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": 2.0})
    operation = schema["/items"]["GET"]
    feedback = FeedbackSources(extra_data_source=data_source)

    if phase == TestPhase.EXAMPLES:
        strategies = get_strategies_from_examples(operation, feedback=feedback, fill_missing=True)
        cases = [examples.generate_one(strategy) for strategy in strategies]
    else:
        cases = generate_many(operation.as_strategy(feedback=feedback), 30)
    assert {json.dumps(case.query["itemId"]) for case in cases if case.query.get("itemId") == 2} == {"2"}


def test_top_level_body_requirement_takes_precedence_over_nested_requirement(ctx):
    repository = ResourceRepository(
        [
            ResourceDescriptor(
                resource_name="Item",
                operation="POST /sources",
                status_code="201",
                pointer="",
                cardinality=Cardinality.ONE,
            )
        ]
    )
    repository.record_response(
        operation="POST /sources",
        status_code=201,
        payload={"groupId": {"ownerId": "top"}, "ownerId": "nested"},
    )
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "groupId": {
                            "type": "object",
                            "properties": {"ownerId": {"type": "string"}},
                        }
                    },
                },
                required=None,
            ),
            "responses": {"201": {"description": "OK"}},
        },
    )
    data_source = OpenApiExtraDataSource(
        repository=repository,
        requirements={
            (operation.label, ParameterLocation.BODY, "groupId"): ParameterRequirement("Item", "groupId"),
            (operation.label, ParameterLocation.BODY, "groupId/ownerId"): ParameterRequirement("Item", "ownerId"),
        },
    )

    variants = data_source.get_captured_variants(
        operation=operation,
        location=ParameterLocation.BODY,
        schema=operation.body[0].optimized_schema,
    )

    assert [variant.overlay for variant in variants] == [{"groupId": {"ownerId": "top"}}]


def test_unresolved_nested_body_requirement_is_ignored(ctx):
    repository = ResourceRepository(
        [
            ResourceDescriptor(
                resource_name="Item",
                operation="POST /sources",
                status_code="201",
                pointer="",
                cardinality=Cardinality.ONE,
            )
        ]
    )
    repository.record_response(operation="POST /sources", status_code=201, payload={"id": "captured"})
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "nested": {
                            "type": "object",
                            "properties": {"present": {"type": "string"}},
                        }
                    },
                },
                required=None,
            ),
            "responses": {"201": {"description": "OK"}},
        },
    )
    data_source = OpenApiExtraDataSource(
        repository=repository,
        requirements={(operation.label, ParameterLocation.BODY, "nested/missing"): ParameterRequirement("Item", "id")},
    )

    assert (
        data_source.get_captured_variants(
            operation=operation,
            location=ParameterLocation.BODY,
            schema=operation.body[0].optimized_schema,
        )
        is None
    )


def test_data_source_provides_captured_variants(ctx, user_schema_builder):
    schema = _named_user_schema(ctx, user_schema_builder)
    data_source = schema.create_extra_data_source()

    data_source.repository.record_response(
        operation=POST_USERS, status_code=CREATED, payload={"id": "1", "name": "Alice"}
    )
    data_source.repository.record_response(
        operation=POST_USERS, status_code=CREATED, payload={"id": "2", "name": "Bob"}
    )

    get_operation = schema["/users/{user_id}"]["GET"]
    path_params_schema = get_operation.path_parameters.schema

    variants = data_source.get_captured_variants(
        operation=get_operation, location=ParameterLocation.PATH, schema=path_params_schema
    )

    assert variants is not None
    assert len(variants) == 2
    overlays = [v.overlay for v in variants]
    assert {"user_id": "1"} in overlays
    assert {"user_id": "2"} in overlays


def test_captured_value_reaches_every_operation(ctx):
    item_id = ctx.openapi.parameter("path", "itemId", {"type": "string"})
    responses = {"200": {"description": "OK"}, "404": {"description": "Not found"}}
    schema = ctx.openapi.load_schema(
        {
            "/items": {"post": {"operationId": "createItem", "responses": {"201": RESPONSE_WITH_ID}}},
            "/items/{itemId}": {"get": {"parameters": [item_id], "responses": responses}},
            "/items/{itemId}/history": {"get": {"parameters": [item_id], "responses": responses}},
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "item-123"})
    feedback = FeedbackSources(extra_data_source=data_source)

    for path in ("/items/{itemId}", "/items/{itemId}/history"):
        cases = generate_many(schema[path]["GET"].as_strategy(feedback=feedback), 30)
        assert "item-123" in [case.path_parameters["itemId"] for case in cases], path


def test_pick_correlated_values_spreads_resources_across_operations(ctx):
    # One operation may delete its resource while another still uses its own.
    item_id = ctx.openapi.parameter("path", "itemId", {"type": "string"})
    schema = ctx.openapi.load_schema(
        {
            "/items": {"post": {"operationId": "createItem", "responses": {"201": RESPONSE_WITH_ID}}},
            "/items/{itemId}": {
                "get": {"parameters": [item_id], "responses": {"200": {"description": "OK"}}},
                "delete": {"parameters": [item_id], "responses": {"204": {"description": "Deleted"}}},
            },
        }
    )
    data_source = schema.create_extra_data_source()
    for value in ("first", "second"):
        data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": value})

    picked = {
        data_source.pick_correlated_values(operation=schema["/items/{itemId}"][method]).values[
            (ParameterLocation.PATH, "itemId")
        ]
        for method in ("GET", "DELETE")
    }
    assert picked == {"first", "second"}


def test_record_successful_delete_evicts_pool_entry_and_filters_subsequent_draws(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {"201": RESPONSE_WITH_ID},
                }
            },
            "/items/{itemId}": {
                "delete": {
                    "operationId": "deleteItem",
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "string"})],
                    "responses": {"204": {"description": "Deleted"}, "404": {"description": "Not found"}},
                },
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                },
            },
        }
    )
    data_source = schema.create_extra_data_source()

    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "alive"})
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "doomed"})

    delete_operation = schema["/items/{itemId}"]["DELETE"]
    case = delete_operation.Case(path_parameters={"itemId": "doomed"})
    data_source.record_successful_delete(operation=delete_operation, case=case)

    remaining = {inst.data.get("id") for inst in data_source.repository.iter_instances("Item")}
    assert remaining == {"alive"}, "deleted id should be evicted from the pool"

    get_operation = schema["/items/{itemId}"]["GET"]
    drawn = {
        data_source.pick_correlated_values(operation=get_operation).values.get((ParameterLocation.PATH, "itemId"))
        for _ in range(10)
    }
    assert drawn == {"alive"}, "tombstoned id must not be drawn even when it is the highest-weighted candidate"


def test_children_of_deleted_parent_are_not_reused(ctx):
    parameters = [
        ctx.openapi.parameter("path", "userId", {"type": "string"}),
        ctx.openapi.parameter("path", "postId", {"type": "string"}),
    ]
    schema = ctx.openapi.load_schema(
        {
            "/users": {"post": {"responses": {"201": RESPONSE_WITH_ID}}},
            "/users/{userId}": {"delete": {"parameters": parameters[:1], "responses": {"204": {"description": "OK"}}}},
            "/users/{userId}/posts": {"post": {"parameters": parameters[:1], "responses": {"201": RESPONSE_WITH_ID}}},
            "/users/{userId}/posts/{postId}": {
                "get": {"parameters": parameters, "responses": {"200": RESPONSE_WITH_ID}}
            },
        }
    )
    data_source = schema.create_extra_data_source()
    for user_id, post_id in (("alice", "first"), ("bob", "second")):
        data_source.repository.record_response(
            operation="POST /users/{userId}/posts",
            status_code=201,
            payload={"id": post_id},
            context={"userId": user_id},
        )
    get_operation = schema["/users/{userId}/posts/{postId}"]["GET"]

    def captured():
        variants = data_source.get_captured_variants(
            operation=get_operation, location=ParameterLocation.PATH, schema=get_operation.path_parameters.schema
        )
        return [variant.overlay for variant in variants]

    assert captured() == [{"userId": "alice", "postId": "first"}, {"userId": "bob", "postId": "second"}]

    delete_operation = schema["/users/{userId}"]["DELETE"]
    data_source.record_successful_delete(
        operation=delete_operation, case=delete_operation.Case(path_parameters={"userId": "alice"})
    )
    assert captured() == [{"userId": "bob", "postId": "second"}]


def test_editing_a_case_does_not_change_captured_values(ctx):
    order = {
        "type": "object",
        "properties": {
            "details": {
                "type": "object",
                "properties": {"itemId": {"type": "string"}},
                "required": ["itemId"],
                "additionalProperties": False,
            }
        },
        "additionalProperties": False,
    }
    schema = ctx.openapi.load_schema(
        {
            "/items": {"post": {"responses": {"201": RESPONSE_WITH_ID}}},
            "/items/{itemId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "string"})],
                    "responses": {"200": RESPONSE_WITH_ID},
                }
            },
            "/orders": {
                "post": {"requestBody": ctx.openapi.request_body(order), "responses": {"201": {"description": "OK"}}}
            },
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "captured-item"})
    feedback = FeedbackSources(extra_data_source=data_source)

    item_ids = []

    def edit(case):
        if case.body.get("details"):
            item_ids.append(case.body["details"]["itemId"])
            case.body["details"]["itemId"] = "edited-by-hook"
        return case

    generate_many(schema["/orders"]["POST"].as_strategy(feedback=feedback).map(edit), 30)

    assert "captured-item" in item_ids
    assert "edited-by-hook" not in item_ids


ORG_ID = {"name": "org_id", "in": "path", "required": True, "schema": {"type": "integer"}}
USER_ID = {"name": "user_id", "in": "path", "required": True, "schema": {"type": "integer"}}
ORG_RESPONSE = {"description": "OK", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Org"}}}}
USER_RESPONSE = {
    "description": "OK",
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/User"}}},
}
ORGS_AND_USERS = {
    "/orgs": {"post": {"responses": {"201": ORG_RESPONSE}}},
    "/orgs/{org_id}": {"get": {"parameters": [ORG_ID], "responses": {"200": ORG_RESPONSE}}},
    "/orgs/{org_id}/users": {"post": {"parameters": [ORG_ID], "responses": {"201": USER_RESPONSE}}},
    "/orgs/{org_id}/users/{user_id}": {
        "get": {"parameters": [ORG_ID, USER_ID], "responses": {"200": USER_RESPONSE}},
        "delete": {"parameters": [ORG_ID, USER_ID], "responses": {"204": {"description": "Deleted"}}},
    },
    "/orgs/{org_id}/users/{user_id}.json": {
        "delete": {"parameters": [ORG_ID, USER_ID], "responses": {"204": {"description": "Deleted"}}}
    },
    "/orgs/{org_id}/users/{user_id}#roles": {
        "delete": {"parameters": [ORG_ID, USER_ID], "responses": {"204": {"description": "Deleted"}}}
    },
    "/orgs/{org_id}/logo": {"delete": {"parameters": [ORG_ID], "responses": {"204": {"description": "Deleted"}}}},
}
ORGS_AND_USERS_COMPONENTS = {
    "schemas": {
        "Org": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
        "User": {
            "type": "object",
            "properties": {"id": {"type": "integer"}, "active": {"type": "boolean"}, "logins": {"type": "integer"}},
            "required": ["id"],
        },
    }
}


@pytest.mark.parametrize(
    ("path", "path_parameters", "status_code", "expected"),
    [
        ("/orgs/{org_id}/users/{user_id}", {"org_id": 1, "user_id": 7}, 204, {"Org": [{"id": 1}], "User": []}),
        ("/orgs/{org_id}/users/{user_id}", {"org_id": 1, "user_id": 7}, 404, {"Org": [{"id": 1}], "User": [{"id": 7}]}),
        ("/orgs/{org_id}/users/{user_id}.json", {"org_id": 1, "user_id": 7}, 204, {"Org": [{"id": 1}], "User": []}),
        (
            "/orgs/{org_id}/users/{user_id}#roles",
            {"org_id": 1, "user_id": 7},
            204,
            {"Org": [{"id": 1}], "User": [{"id": 7}]},
        ),
        ("/orgs/{org_id}/logo", {"org_id": 1}, 204, {"Org": [{"id": 1}], "User": [{"id": 7}]}),
    ],
    ids=["deleted", "not-found", "format-suffix", "fragment-suffix", "sub-resource"],
)
def test_delete_attempt_evicts_only_the_deleted_resource(ctx, path, path_parameters, status_code, expected):
    schema = ctx.openapi.load_schema(ORGS_AND_USERS, components=ORGS_AND_USERS_COMPONENTS)
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /orgs", status_code=201, payload={"id": 1})
    data_source.repository.record_response(
        operation="POST /orgs/{org_id}/users", status_code=201, payload={"id": 7}, context={"org_id": 1}
    )
    delete = schema[path]["DELETE"]
    record_delete_if_successful(data_source, delete.Case(path_parameters=path_parameters), status_code)
    assert {
        name: [instance.data for instance in data_source.repository.iter_instances(name)] for name in ("Org", "User")
    } == expected
    get_org = schema["/orgs/{org_id}"]["GET"]
    assert data_source.pick_correlated_values(operation=get_org).values == {(ParameterLocation.PATH, "org_id"): 1}


def test_successful_delete_keeps_instances_whose_other_fields_equal_the_deleted_id(ctx):
    schema = ctx.openapi.load_schema(ORGS_AND_USERS, components=ORGS_AND_USERS_COMPONENTS)
    data_source = schema.create_extra_data_source()
    for payload in ({"id": 1}, {"id": 2, "active": True}, {"id": 3, "logins": 1}, {"id": 4, "active": False}):
        data_source.repository.record_response(
            operation="POST /orgs/{org_id}/users", status_code=201, payload=payload, context={"org_id": 1}
        )
    delete = schema["/orgs/{org_id}/users/{user_id}"]["DELETE"]
    record_delete_if_successful(data_source, delete.Case(path_parameters={"org_id": 1, "user_id": 1}), 204)
    assert [instance.data for instance in data_source.repository.iter_instances("User")] == [
        {"id": 2, "active": True},
        {"id": 3, "logins": 1},
        {"id": 4, "active": False},
    ]


_ITEMS_PATHS = {
    "/items": {
        "post": {
            "operationId": "createItem",
            "responses": {
                "201": {
                    "description": "OK",
                    "content": {
                        "application/json": {
                            "schema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
                        }
                    },
                }
            },
        }
    },
    "/items/{itemId}": {
        "delete": {
            "operationId": "deleteItem",
            "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"204": {"description": "Deleted"}},
        },
        "get": {
            "operationId": "getItem",
            "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"description": "OK"}},
        },
    },
}


def test_record_successful_delete_with_list_path_value_keeps_pool(ctx):
    schema = ctx.openapi.load_schema(_ITEMS_PATHS)
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "alive"})
    operation = schema["/items/{itemId}"]["DELETE"]
    data_source.record_successful_delete(
        operation=operation, case=operation.Case(path_parameters={"itemId": ["alive"]})
    )
    assert [instance.data for instance in data_source.repository.iter_instances("Item")] == [{"id": "alive"}]


def test_record_request_captures_path_value_only_for_bound_operations(ctx):
    schema = ctx.openapi.load_schema(_ITEMS_PATHS)
    data_source = schema.create_extra_data_source()
    create = schema["/items"]["POST"]
    data_source.record_request(operation=create, case=create.Case(), status_code=201)
    read = schema["/items/{itemId}"]["GET"]
    data_source.record_request(
        operation=read, case=read.Case(path_parameters={"itemId": "from-request"}), status_code=200
    )
    assert [instance.data for instance in data_source.repository.iter_instances("Item")] == [{"id": "from-request"}]


def test_record_request_captures_path_value_as_the_server_reads_it(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": _ITEMS_PATHS["/items"],
            "/items/{itemId}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"enum": ["6\U00016e08 x"]})],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    read = schema["/items/{itemId}"]["GET"]
    (case,) = generate_many(read.as_strategy(), 1)
    data_source.record_request(operation=read, case=case, status_code=200)
    assert [instance.data for instance in data_source.repository.iter_instances("Item")] == [{"id": "6\U00016e08 x"}]


BOOK = {"type": "object", "properties": {"book_title": {"type": "string"}, "owner": {"type": "string"}}}
MESSAGE_RESPONSE = {
    "200": {
        "description": "OK",
        "content": {"application/json": {"schema": {"type": "object", "properties": {"message": {"type": "string"}}}}},
    }
}
CLIENT_KEYED_BOOKS = {
    "/books": {
        "get": {
            "responses": {
                "200": {
                    "description": "OK",
                    "content": {
                        "application/json": {
                            "schema": {"type": "object", "properties": {"Books": {"type": "array", "items": BOOK}}}
                        }
                    },
                }
            }
        },
        "post": {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"book_title": {"type": "string"}, "secret": {"type": "string"}},
                        }
                    }
                }
            },
            "responses": MESSAGE_RESPONSE,
        },
    },
    "/books/{book_title}": {
        "get": {
            "parameters": [{"name": "book_title", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": BOOK}}}},
        }
    },
}


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [(200, [({"book_title": "mine"}, "POST /books", "alice")]), (400, [])],
    ids=["created", "rejected"],
)
def test_record_request_captures_client_chosen_key_of_create(ctx, status_code, expected):
    schema = ctx.openapi.load_schema(CLIENT_KEYED_BOOKS)
    data_source = schema.create_extra_data_source()
    create = schema["/books"]["POST"]
    case = create.Case(body={"book_title": "mine", "secret": "s"})
    case._auth_identity = "alice"
    if data_source.should_record_request(operation=create.label):
        data_source.record_request(operation=create, case=case, status_code=status_code)
    assert [
        (instance.data, instance.source_operation, instance.identity)
        for instance in data_source.repository.iter_instances("Book")
    ] == expected


def test_record_request_captures_required_create_key_once(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/sessions": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "required": ["sessionId"],
                            "properties": {"sessionId": {"type": "string"}},
                        },
                        required=None,
                    ),
                    "responses": {"201": {"description": "Created"}},
                }
            },
            "/sessions/{sessionId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "sessionId", {"type": "string"})],
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    create = schema["/sessions"]["POST"]
    data_source.record_request(operation=create, case=create.Case(body={"sessionId": "s1"}), status_code=201)
    assert [instance.data for instance in data_source.repository.iter_instances("Session")] == [{"sessionId": "s1"}]


def test_create_never_draws_existing_keys(ctx):
    schema = ctx.openapi.load_schema(CLIENT_KEYED_BOOKS)
    data_source = schema.create_extra_data_source()
    create = schema["/books"]["POST"]
    data_source.record_request(operation=create, case=create.Case(body={"book_title": "mine"}), status_code=200)
    assert data_source.pick_correlated_values(operation=create).values == {}


def test_tombstoned_value_falls_through_when_pool_is_otherwise_empty(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {"201": RESPONSE_WITH_ID},
                }
            },
            "/items/{itemId}": {
                "delete": {
                    "operationId": "deleteItem",
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "string"})],
                    "responses": {"204": {"description": "Deleted"}},
                },
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                },
            },
        }
    )
    data_source = schema.create_extra_data_source()

    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "doomed"})
    assert [inst.data for inst in data_source.repository.iter_instances("Item")] == [{"id": "doomed"}]

    delete_operation = schema["/items/{itemId}"]["DELETE"]
    case = delete_operation.Case(path_parameters={"itemId": "doomed"})
    data_source.record_successful_delete(operation=delete_operation, case=case)

    # Eviction: the deleted entry is gone from the repository, not just deprioritized.
    assert list(data_source.repository.iter_instances("Item")) == []

    # Tombstone: even if the entry were to slip back in, the value is filtered at draw time.
    get_operation = schema["/items/{itemId}"]["GET"]
    assert (
        data_source.pick_correlated_values(operation=get_operation).values.get((ParameterLocation.PATH, "itemId"))
        is None
    )


def test_record_successful_delete_uses_only_resource_linked_params(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "string"}}}
                                }
                            },
                            "links": {
                                "DeleteItem": {
                                    "operationId": "deleteItem",
                                    "parameters": {"itemId": "$response.body#/id"},
                                }
                            },
                        }
                    },
                }
            },
            # Only `itemId` links to a resource; `version` does not.
            "/items/{itemId}/history/{version}": {
                "delete": {
                    "operationId": "deleteItem",
                    "parameters": [
                        ctx.openapi.parameter("path", "itemId", {"type": "string"}),
                        ctx.openapi.parameter("path", "version", {"type": "string"}),
                    ],
                    "responses": {"204": {"description": "Deleted"}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "item-123"})

    delete_operation = schema["/items/{itemId}/history/{version}"]["DELETE"]
    case = delete_operation.Case(path_parameters={"itemId": "item-123", "version": "v1"})

    data_source.record_successful_delete(operation=delete_operation, case=case)

    assert len(data_source.operation_usage_tracker(delete_operation)._successful_deletes) == 1
    for key in data_source.operation_usage_tracker(delete_operation)._successful_deletes:
        assert "itemId" in key
        assert "version" not in key
        assert "v1" not in key


def test_wildcard_status_code_matching(user_schema_builder):
    schema = user_schema_builder(status_code="2XX")
    data_source = schema.create_extra_data_source()

    data_source.repository.record_response(operation=POST_USERS, status_code=201, payload={"id": "1"})
    data_source.repository.record_response(operation=POST_USERS, status_code=404, payload={"id": "2"})

    resources = list(data_source.repository.iter_instances(USER_RESOURCE))
    assert len(resources) == 1
    assert resources[0].data["id"] == "1"


@pytest.mark.parametrize(
    ("payloads", "expected"),
    [
        pytest.param(
            [{"id": "valid", "other": ["list", "of", "values"]}],
            ["valid"],
            id="filters-lists",
        ),
        pytest.param(
            [{"id": "valid", "other": {"nested": "dict"}}],
            ["valid"],
            id="filters-dicts",
        ),
        pytest.param(
            [{"id": "valid", "other": None}],
            ["valid"],
            id="filters-none",
        ),
        pytest.param(
            [{"id": "same"}] * 5,
            ["same"],
            id="deduplicates",
        ),
        pytest.param(
            [{"id": str(i)} for i in range(PER_CONTEXT_CAPACITY + 100)],
            PER_CONTEXT_CAPACITY,  # Same empty context, so per-context capacity applies
            id="respects-capacity-limit",
        ),
    ],
)
def test_collect_values(user_data_source, payloads, expected):
    for payload in payloads:
        user_data_source.repository.record_response(operation=POST_USERS, status_code=CREATED, payload=payload)

    requirement = ParameterRequirement(USER_RESOURCE, "id")
    instances = user_data_source.repository.iter_instances(USER_RESOURCE)
    values = [v for v, _ in user_data_source._collect_values(requirement, instances)]

    if isinstance(expected, int):
        assert len(values) == expected
    else:
        assert values == expected


@pytest.mark.parametrize(
    ("field", "payloads", "expected_values"),
    [
        pytest.param(
            "tags",
            [{"tags": ["python", "api"]}, {"tags": ["python", "testing"]}, {"tags": ["python", "api"]}],
            [["python", "api"], ["python", "testing"]],
            id="list-deduplication",
        ),
        pytest.param(
            "metadata",
            [
                {"metadata": {"role": "admin", "level": 5}},
                {"metadata": {"level": 5, "role": "admin"}},
                {"metadata": {"role": "user", "level": 1}},
            ],
            [{"role": "admin", "level": 5}, {"role": "user", "level": 1}],
            id="dict-deduplication",
        ),
        pytest.param(
            "id",
            [{"id": "123"}, {"id": 123}, {"id": 123.0}],
            ["123", 123],
            id="type-aware-deduplication",
        ),
    ],
)
def test_collect_complex_values(user_data_source, field, payloads, expected_values):
    for payload in payloads:
        user_data_source.repository.record_response(operation=POST_USERS, status_code=CREATED, payload=payload)

    requirement = ParameterRequirement(USER_RESOURCE, field)
    instances = user_data_source.repository.iter_instances(USER_RESOURCE)
    values = [v for v, _ in user_data_source._collect_values(requirement, instances)]

    assert len(values) == len(expected_values)
    for expected in expected_values:
        assert expected in values


def test_unresolvable_pointer(user_schema_builder):
    array_schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            }
        },
    }
    schema = user_schema_builder(response_schema=array_schema)
    data_source = schema.create_extra_data_source()

    payload = {"data": [{"id": "a"}]}
    data_source.repository.record_response(operation=POST_USERS, status_code=CREATED, payload=payload)

    resources = list(data_source.repository.iter_instances(USER_RESOURCE))
    assert resources == []


def test_custom_deserializer(ctx, response_factory):
    @deserialization.deserializer("text/x-keyvalue")
    def deserialize_keyvalue(ctx, response):
        data = {}
        for line in response.content.decode("utf-8").strip().split("\n"):
            if "=" in line:
                key, value = line.split("=", 1)
                data[key.strip()] = value.strip()
        return data

    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "responses": {
                        "201": {
                            "content": {
                                "text/x-keyvalue": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"id": {"type": "string"}},
                                        "required": ["id"],
                                    }
                                }
                            },
                            "links": {
                                "GetUserById": {
                                    "operationId": "getUser",
                                    "parameters": {"user_id": "$response.body#/id"},
                                }
                            },
                        }
                    }
                }
            },
            "/users/{user_id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "string"})],
                    "responses": {"200": {"description": "Success"}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    operation = schema["/users"]["POST"]
    case = operation.Case()

    response = response_factory.core(
        status_code=201,
        content=b"id=user123\nname=Alice",
        content_type="text/x-keyvalue",
        method="POST",
        url="http://test.example/users",
        verify=True,
    )

    data_source.record_response(operation=operation, response=response, case=case)

    resources = list(data_source.repository.iter_instances(USER_RESOURCE))
    assert len(resources) == 1
    assert resources[0].data["id"] == "user123"
    assert resources[0].data["name"] == "Alice"


def test_deeper_pointer(user_schema_builder):
    nested_schema = {
        "type": "object",
        "properties": {
            "data": {
                "type": "object",
                "properties": {
                    "users": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}},
                            "required": ["id"],
                        },
                    }
                },
            }
        },
    }
    schema = user_schema_builder(response_schema=nested_schema)
    data_source = schema.create_extra_data_source()

    payload = {"data": {"users": [{"id": "nested1"}, {"id": "nested2"}]}}
    data_source.repository.record_response(operation=POST_USERS, status_code=CREATED, payload=payload)

    resources = list(data_source.repository.iter_instances(USER_RESOURCE))
    assert {instance.data["id"] for instance in resources} == {"nested1", "nested2"}


def test_prepopulate_from_response_examples(ctx):
    user_schema = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": user_schema,
                                    "example": {"id": "example-user-123", "name": "Example User"},
                                }
                            }
                        }
                    }
                }
            },
            "/users/{user_id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "string"})],
                    "responses": {"200": ctx.openapi.response(user_schema, description="Success")},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    # The pool holds the example before any response is recorded.
    resources = list(data_source.repository.iter_instances(USER_RESOURCE))
    assert len(resources) == 1
    assert resources[0].data["id"] == "example-user-123"

    get_operation = schema["/users/{user_id}"]["GET"]
    path_schema = get_operation.path_parameters.schema
    variants = data_source.get_captured_variants(
        operation=get_operation, location=ParameterLocation.PATH, schema=path_schema
    )
    assert [v.overlay for v in variants] == [{"user_id": "example-user-123"}]


@pytest.mark.parametrize(
    ("examples", "expected"),
    [
        (
            {"201": ("Order", "order-1"), "202": ("Job", "job-1")},
            {"Order": [{"id": "order-1"}], "Job": [{"id": "job-1"}]},
        ),
        (
            {"200": ("Order", "order-1"), "201": ("OrderCreated", "order-2")},
            {"Order": [{"id": "order-1"}, {"id": "order-2"}], "Job": []},
        ),
    ],
    ids=["other-resource", "unconsumed-schema"],
)
def test_response_examples_seed_the_resource_of_their_status(ctx, examples, expected):
    def documented(name, example):
        return {
            "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{name}"}, "example": example}}
        }

    def lookup(parameter):
        return {
            "get": {
                "parameters": [ctx.openapi.parameter("path", parameter, {"type": "string"})],
                "responses": {"200": {"description": "OK"}},
            }
        }

    resource = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    schema = ctx.openapi.load_schema(
        {
            "/orders": {
                "post": {
                    "responses": {status: documented(name, {"id": value}) for status, (name, value) in examples.items()}
                }
            },
            "/orders/{order_id}": lookup("order_id"),
            "/jobs/{job_id}": lookup("job_id"),
        },
        components={"schemas": {"Order": resource, "OrderCreated": resource, "Job": resource}},
    )
    repository = schema.create_extra_data_source().repository

    assert {
        name: [instance.data for instance in repository.iter_instances(name)] for name in ("Order", "Job")
    } == expected


def test_object_level_augmentation_preserves_relationships(ctx):
    user_schema = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    post_schema = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "userId": {"type": "string"}},
        "required": ["id", "userId"],
    }
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "responses": {"201": {"content": {"application/json": {"schema": user_schema}}}},
                }
            },
            "/users/{userId}/posts": {
                "post": {
                    "operationId": "createPost",
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "string"})],
                    "responses": {"201": {"content": {"application/json": {"schema": post_schema}}}},
                }
            },
            "/users/{userId}/posts/{postId}": {
                "get": {
                    "operationId": "getPost",
                    "parameters": [
                        ctx.openapi.parameter("path", "userId", {"type": "string"}),
                        ctx.openapi.parameter("path", "postId", {"type": "string"}),
                    ],
                    "responses": {"200": {"content": {"application/json": {"schema": post_schema}}}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    # The same post twice, the second time with a field that is not a parameter.
    for extra in ({}, {"title": "Hello"}):
        data_source.repository.record_response(
            operation="POST /users/{userId}/posts",
            status_code=201,
            payload={"id": "post-123", "userId": "user-456", **extra},
            context={"userId": "user-456"},
        )

    get_operation = schema["/users/{userId}/posts/{postId}"]["GET"]
    path_schema = get_operation.path_parameters.schema

    variants = data_source.get_captured_variants(
        operation=get_operation, location=ParameterLocation.PATH, schema=path_schema
    )
    assert variants is not None
    assert len(variants) == 1

    variant = variants[0].overlay
    assert variant["userId"] == "user-456"
    assert variant["postId"] == "post-123"
    assert {(draw.parameter_name, draw.resource_name, draw.source_operation) for draw in variants[0].draws} == {
        ("userId", "User", "POST /users/{userId}/posts"),
        ("postId", "Post", "POST /users/{userId}/posts"),
    }


def test_context_aware_eviction_maintains_diversity(ctx):
    pet_schema = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
    schema = ctx.openapi.load_schema(
        {
            "/owners/{ownerId}/pets": {
                "post": {
                    "operationId": "createPet",
                    "parameters": [ctx.openapi.parameter("path", "ownerId", {"type": "integer"})],
                    "responses": {"201": {"content": {"application/json": {"schema": pet_schema}}}},
                }
            },
            "/owners/{ownerId}/pets/{id}": {
                "get": {
                    "operationId": "getPet",
                    "parameters": [
                        ctx.openapi.parameter("path", "ownerId", {"type": "integer"}),
                        ctx.openapi.parameter("path", "id", {"type": "integer"}),
                    ],
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    # More pets than one context bucket holds
    for owner_id in range(1, 6):
        for pet_id in range(1, 100):
            data_source.repository.record_response(
                operation="POST /owners/{ownerId}/pets",
                status_code=201,
                payload={"id": pet_id + owner_id * 100},
                context={"ownerId": owner_id},
            )

    instances = data_source.repository.iter_instances("Pet")

    owner_ids = {inst.context.get("ownerId") for inst in instances}
    assert len(owner_ids) == 5

    for owner_id in range(1, 6):
        owner_pets = [inst for inst in instances if inst.context.get("ownerId") == owner_id]
        assert len(owner_pets) <= PER_CONTEXT_CAPACITY

    assert len(instances) <= MAX_CONTEXTS_PER_TYPE * PER_CONTEXT_CAPACITY


def test_negative_aware_strategy_with_captured_values(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"description": "Success"}},
                }
            },
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "string"}}}
                                }
                            },
                            "links": {
                                "GetItem": {"operationId": "getItem", "parameters": {"id": "$response.body#/id"}}
                            },
                        }
                    },
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    for i in range(5):
        data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": f"item-{i}"})

    operation = schema["/items/{id}"]["GET"]
    config = GenerationConfig()

    strategy = operation.path_parameters.get_strategy(
        operation, config, GenerationMode.NEGATIVE, feedback=FeedbackSources(extra_data_source=data_source)
    )

    results = generate_many(strategy, 20)

    assert [r for r in results if not isinstance(r, GeneratedValue) or not isinstance(r.value, dict)] == []


@pytest.mark.parametrize("mode", [GenerationMode.POSITIVE, GenerationMode.NEGATIVE], ids=["positive", "negative"])
def test_consumer_strategies_use_values_captured_after_previous_builds(ctx, mode):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "string"}}}
                                }
                            },
                            "links": {
                                "UpdateItem": {
                                    "operationId": "updateItem",
                                    "parameters": {"id": "$response.body#/id", "itemId": "$response.body#/id"},
                                }
                            },
                        }
                    },
                }
            },
            "/items/{id}": {
                "put": {
                    "operationId": "updateItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"itemId": {"type": "string"}},
                            "required": ["itemId"],
                            "additionalProperties": False,
                        }
                    ),
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    operation = schema["/items/{id}"]["PUT"]
    body = operation.body[0]
    config = GenerationConfig()

    def draw(strategy: st.SearchStrategy) -> list[object]:
        return [value.value if isinstance(value, GeneratedValue) else value for value in generate_many(strategy, 30)]

    def draw_values() -> tuple[list[object], list[object]]:
        path = draw(
            operation.path_parameters.get_strategy(
                operation, config, mode, feedback=FeedbackSources(extra_data_source=data_source)
            )
        )
        bodies = draw(
            body.get_strategy(operation, config, mode, feedback=FeedbackSources(extra_data_source=data_source))
        )
        return path, bodies

    # Negative path strings without captured values are unsatisfiable, so only the body is drawn before capturing.
    draw(body.get_strategy(operation, config, mode, feedback=FeedbackSources(extra_data_source=data_source)))
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "first-item"})
    path, bodies = draw_values()
    assert {"id": "first-item"} in path
    assert {"itemId": "first-item"} in bodies

    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "second-item"})
    path, bodies = draw_values()
    assert {"id": "second-item"} in path
    assert {"itemId": "second-item"} in bodies


def test_consumer_strategies_follow_constraints_learned_after_previous_builds(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": ctx.openapi.response({"type": "object", "properties": {"id": {"type": "string"}}})
                    }
                }
            },
            "/items/{id}": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("path", "id", {"type": "string"}),
                        ctx.openapi.parameter("query", "note", {"type": "string"}, required=True),
                    ]
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /items", status_code=201, payload={"id": "first-item"})
    operation = schema["/items/{id}"]["GET"]
    store = ErrorFeedbackStore()
    feedback = FeedbackSources(extra_data_source=data_source, error_feedback=store)

    def draw_notes() -> list[str]:
        strategy = operation.query.get_strategy(
            operation, GenerationConfig(), GenerationMode.POSITIVE, feedback=feedback
        )
        return [
            (value.value if isinstance(value, GeneratedValue) else value)["note"]
            for value in generate_many(strategy, 30)
        ]

    assert any(len(note) < 5 for note in draw_notes())
    store.record(
        Observation(
            operation_label=operation.label,
            location=ParameterLocation.QUERY,
            parameter_path=("note",),
            kind=ObservationKind.SIZE_BOUND,
            raw_message="size must be at least 5",
            payload=SizeBoundPayload(min=5, max=None),
        )
    )
    store.checkpoint()
    assert all(len(note) >= 5 for note in draw_notes())


def test_pool_overlay_keeps_required_fields_for_body_without_type_object(ctx):
    # Without `type: object` the body may be a non-dict, which the overlay must not coerce into an incomplete `{}`.
    schema = ctx.openapi.load_schema(
        {
            "/clients": {
                "post": {
                    "operationId": "createClient",
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"clientId": {"type": "string"}},
                                    }
                                }
                            },
                            "links": {
                                "CreateTask": {
                                    "operationId": "createTask",
                                    "parameters": {"clientId": "$response.body#/clientId"},
                                }
                            },
                        }
                    },
                }
            },
            "/tasks": {
                "post": {
                    "operationId": "createTask",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "properties": {
                                "clientId": {"type": "string"},
                                "clientSecret": {"type": "string"},
                            },
                            "required": ["clientId", "clientSecret"],
                        }
                    ),
                    "responses": {"201": {"description": "Created"}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    for i in range(5):
        data_source.repository.record_response(
            operation="POST /clients", status_code=201, payload={"clientId": f"client-{i}"}
        )

    operation = schema["/tasks"]["POST"]
    body = operation.body[0]
    config = GenerationConfig()

    strategy = body.get_strategy(
        operation, config, GenerationMode.POSITIVE, feedback=FeedbackSources(extra_data_source=data_source)
    )

    @run_given(strategy, max_examples=200)
    def t(value):
        if isinstance(value, dict):
            for required in ("clientId", "clientSecret"):
                assert required in value, f"required field {required!r} missing from POSITIVE body: {value!r}"


_SHIPPING = {
    "type": "object",
    "properties": {"location_id": {"type": "integer"}, "note": {"type": "string"}},
    # Generation always includes `note`, so a merge that replaces the whole object drops it.
    "required": ["note"],
}
_SHIPPING_REF = {"$ref": "#/components/schemas/Shipping"}
_COMPOSED_SHIPPING = {
    "allOf": [
        {"$ref": "#/components/schemas/Note"},
        {"type": "object", "properties": {"location_id": {"type": "integer"}}},
    ]
}
_PICKUP = {
    "type": "object",
    "properties": {"code": {"type": "integer"}},
    "required": ["code"],
    "additionalProperties": False,
}
_SHIPPING_OR_PICKUP = {"oneOf": [_SHIPPING_REF, _PICKUP]}


def _with_shipping(shipping):
    return {
        "type": "object",
        "properties": {"name": {"type": "string"}, "shipping": shipping},
        "required": ["shipping"],
    }


@pytest.mark.parametrize(
    ("body", "path"),
    [
        (_with_shipping(_SHIPPING), ("shipping",)),
        (_with_shipping(_SHIPPING_REF), ("shipping",)),
        (_with_shipping({"type": "array", "minItems": 1, "items": _SHIPPING}), ("shipping", "*")),
        (_with_shipping({"type": "array", "minItems": 1, "items": _SHIPPING_REF}), ("shipping", "*")),
        (_with_shipping({"$ref": "#/components/schemas/Shipments"}), ("shipping", "*")),
        (
            _with_shipping(
                {
                    "type": "object",
                    "required": ["parts"],
                    "properties": {"parts": {"type": "array", "minItems": 1, "items": _SHIPPING_REF}},
                }
            ),
            ("shipping", "parts", "*"),
        ),
        ({"type": "array", "minItems": 1, "items": _SHIPPING}, ("*",)),
        ({"type": "array", "minItems": 1, "items": _SHIPPING_REF}, ("*",)),
        ({"$ref": "#/components/schemas/Shipments"}, ("*",)),
        (_with_shipping(_COMPOSED_SHIPPING), ("shipping",)),
        (_with_shipping({"$ref": "#/components/schemas/ComposedShipping"}), ("shipping",)),
        (_with_shipping({"anyOf": [_SHIPPING]}), ("shipping",)),
        (_with_shipping(_SHIPPING_OR_PICKUP), ("shipping",)),
        (_with_shipping({"type": "array", "minItems": 1, "items": _COMPOSED_SHIPPING}), ("shipping", "*")),
        (_with_shipping({"type": "array", "minItems": 1, "items": _SHIPPING_OR_PICKUP}), ("shipping", "*")),
        ({"type": "object", "properties": {"2024": _SHIPPING}, "required": ["2024"]}, ("2024",)),
    ],
    ids=[
        "inline-object",
        "ref-object",
        "array",
        "array-of-refs",
        "ref-to-array",
        "array-in-object",
        "top-level-array",
        "top-level-array-of-refs",
        "top-level-ref-to-array",
        "all-of",
        "ref-to-all-of",
        "any-of",
        "one-of",
        "array-of-all-of",
        "array-of-one-of",
        "digit-named-property",
    ],
)
def test_nested_body_pool_overlay_lands_pool_values(ctx, body, path):
    schema = ctx.openapi.load_schema(
        {
            "/locations": {
                "post": {
                    "operationId": "createLocation",
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"id": {"type": "integer"}},
                                        "required": ["id"],
                                    }
                                }
                            }
                        }
                    },
                }
            },
            "/departments": {
                "post": {
                    "operationId": "createDepartment",
                    "requestBody": ctx.openapi.request_body(body),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        },
        components={
            "schemas": {
                "Shipping": _SHIPPING,
                "Shipments": {"type": "array", "minItems": 1, "items": _SHIPPING_REF},
                "Note": {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]},
                "ComposedShipping": _COMPOSED_SHIPPING,
            }
        },
    )
    data_source = schema.create_extra_data_source()

    pooled_ids = {7340001, 7340002, 7340003}
    for i in pooled_ids:
        data_source.repository.record_response(operation="POST /locations", status_code=201, payload={"id": i})

    operation = schema["/departments"]["POST"]
    body = operation.body[0]
    strategy = body.get_strategy(
        operation, GenerationConfig(), GenerationMode.POSITIVE, feedback=FeedbackSources(extra_data_source=data_source)
    )

    pool_hits = []
    partial_hits = []
    invalid = []

    # The violating draw is rare, so fewer examples would let a regression pass.
    @run_given(strategy, max_examples=100)
    def collect(value):
        if isinstance(value, GeneratedValue):
            value = value.value
        objects = objects_at(value, path)
        landed = [isinstance(item, dict) and item.get("location_id") in pooled_ids for item in objects]
        if landed and all(landed):
            pool_hits.append(objects)
        elif any(landed):
            partial_hits.append(objects)
        if landed and not body.is_valid(value):
            invalid.append(value)

    assert pool_hits, "Pool's Location.id values never landed in the body"
    assert not invalid, f"Overlay made POSITIVE bodies invalid: {invalid[:3]!r}"
    assert not partial_hits, f"Pool value reached only some array items: {partial_hits[:3]!r}"
    dropped = [objects for objects in pool_hits if not all("note" in item for item in objects)]
    assert not dropped, f"Overlay dropped the generated `note` sibling: {dropped[:3]!r}"


def test_top_level_array_body_variant_combines_item_fields(ctx):
    owner = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    schema = ctx.openapi.load_schema(
        {
            "/groups": {"post": {"responses": {"201": {"content": {"application/json": {"schema": owner}}}}}},
            "/owners": {"post": {"responses": {"201": {"content": {"application/json": {"schema": owner}}}}}},
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "groupId": {"type": "string"},
                                    "ownerId": {"type": "string"},
                                },
                            },
                        }
                    ),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /groups", status_code=201, payload={"id": "G-1"})
    data_source.repository.record_response(operation="POST /owners", status_code=201, payload={"id": "O-1"})

    operation = schema["/items"]["POST"]
    variants = data_source.get_captured_variants(
        operation=operation, location=ParameterLocation.BODY, schema=operation.body[0].optimized_schema
    )
    assert [variant.overlay for variant in variants] == [[{"groupId": "G-1", "ownerId": "O-1"}]]


def test_body_with_thousands_of_nested_identifiers_keeps_related_values(ctx):
    created = {"201": RESPONSE_WITH_ID}
    line = {"type": "object", "properties": {name: {"type": "string"} for name in ("userId", "projectId", "taskId")}}
    lines = {f"line{index}": line for index in range(40_000)}
    schema = ctx.openapi.load_schema(
        {
            "/projects": {"post": {"responses": created}},
            "/projects/{projectId}/tasks": {
                "post": {
                    "parameters": [ctx.openapi.parameter("path", "projectId", {"type": "string"})],
                    "responses": created,
                }
            },
            "/users": {"post": {"responses": created}},
            "/reports": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object", "properties": lines}),
                    "responses": {"201": {"description": "Created"}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    repository = data_source.repository
    repository.record_response(operation="POST /projects", status_code=201, payload={"id": "P-1"})
    for task_id, project_id in (("T-2", "P-2"), ("T-1", "P-1")):
        repository.record_response(
            operation="POST /projects/{projectId}/tasks",
            status_code=201,
            payload={"id": task_id},
            context={"projectId": project_id},
        )
    repository.record_response(operation="POST /users", status_code=201, payload={"id": "U-1"})

    operation = schema["/reports"]["POST"]
    variants = data_source.get_captured_variants(
        operation=operation, location=ParameterLocation.BODY, schema=operation.body[0].optimized_schema
    )
    assert [variant.overlay for variant in variants] == [
        dict.fromkeys(lines, {"userId": "U-1", "projectId": "P-1", "taskId": "T-1"})
    ]


def test_positive_form_urlencoded_body_pool_overlay_survives_form_prep(ctx):
    # Pool-captured form-urlencoded body values must reach the wire, not be filtered out before send.
    consumer_body_schema = {
        "type": "object",
        "properties": {"user_id": {"type": "string"}, "scope": {"type": "string"}},
        "required": ["user_id"],
    }
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "responses": {"201": RESPONSE_WITH_ID},
                }
            },
            "/sessions": {
                "post": {
                    "operationId": "createSession",
                    "requestBody": {
                        "required": True,
                        # The JSON body lets inference link `user_id` to `User.id`; the form body is under test.
                        "content": {
                            "application/json": {"schema": consumer_body_schema},
                            "application/x-www-form-urlencoded": {"schema": consumer_body_schema},
                        },
                    },
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    assert data_source is not None
    pooled_ids = {"u-1", "u-2", "u-3"}
    for value in pooled_ids:
        data_source.repository.record_response(operation="POST /users", status_code=201, payload={"id": value})

    operation = schema["/sessions"]["POST"]
    cases_strategy = openapi_cases(
        operation=operation, phase=TestPhase.FUZZING, feedback=FeedbackSources(extra_data_source=data_source)
    )

    # Count only form-urlencoded draws, the ones form preparation rewrites.
    form_pool_hits = 0

    @run_given(cases_strategy, max_examples=200)
    def collect(case):
        nonlocal form_pool_hits
        if case.media_type != "application/x-www-form-urlencoded":
            return
        if isinstance(case.body, dict) and case.body.get("user_id") in pooled_ids:
            form_pool_hits += 1

    assert form_pool_hits > 0, "pool-derived user_id never survived the form-urlencoded prep step"


def test_negative_aware_strategy_with_captured_values_body(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/projects": {
                "post": {
                    "operationId": "createProject",
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "string"}}}
                                }
                            },
                            "links": {
                                "CreateTask": {
                                    "operationId": "createTask",
                                    "parameters": {"project_id": "$response.body#/id"},
                                }
                            },
                        }
                    },
                }
            },
            "/tasks": {
                "post": {
                    "operationId": "createTask",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"project_id": {"type": "string"}, "title": {"type": "string"}},
                            "required": ["project_id"],
                        }
                    ),
                    "responses": {"201": {"description": "Created"}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    for i in range(5):
        data_source.repository.record_response(
            operation="POST /projects", status_code=201, payload={"id": f"project-{i}"}
        )

    operation = schema["/tasks"]["POST"]
    config = GenerationConfig()
    body = operation.body[0]

    strategy = body.get_strategy(
        operation, config, GenerationMode.NEGATIVE, feedback=FeedbackSources(extra_data_source=data_source)
    )

    results = generate_many(strategy, 20)

    assert all(isinstance(r, GeneratedValue) for r in results)


def test_primitive_identifier_extraction(ctx):
    recipe_schema = {
        "type": "object",
        "properties": {"slug": {"type": "string"}, "name": {"type": "string"}},
        "required": ["slug"],
    }
    schema = ctx.openapi.load_schema(
        {
            "/recipes": {
                "post": {
                    "operationId": "createRecipe",
                    "responses": {"201": {"content": {"application/json": {"schema": {"type": "string"}}}}},
                }
            },
            "/recipes/{slug}": {
                "get": {
                    "operationId": "getRecipe",
                    "parameters": [ctx.openapi.parameter("path", "slug", {"type": "string"})],
                    "responses": {"200": {"content": {"application/json": {"schema": recipe_schema}}}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    data_source.repository.record_response(operation="POST /recipes", status_code=201, payload="my-recipe-slug")

    resources = list(data_source.repository.iter_instances("Recipe"))
    assert len(resources) == 1
    assert resources[0].data == {"slug": "my-recipe-slug"}

    get_operation = schema["/recipes/{slug}"]["GET"]
    path_schema = get_operation.path_parameters.schema
    variants = data_source.get_captured_variants(
        operation=get_operation, location=ParameterLocation.PATH, schema=path_schema
    )
    assert [v.overlay for v in variants] == [{"slug": "my-recipe-slug"}]


def test_primitive_identifier_adds_field_to_empty_resource(ctx):
    # GET with empty object schema creates Item with no fields, POST adds "id"
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "get": {"responses": {"200": {"content": {"application/json": {"schema": {"type": "object"}}}}}},
                "post": {"responses": {"201": {"content": {"application/json": {"schema": {"type": "string"}}}}}},
            },
            "/items/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"content": {"application/json": {"schema": {"type": "object"}}}}},
                }
            },
        }
    )

    graph = schema.analysis.dependency_graph
    assert "id" in graph.resources["Item"].fields

    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /items", status_code=201, payload="item-123")

    resources = list(data_source.repository.iter_instances("Item"))
    assert len(resources) == 1
    assert resources[0].data == {"id": "item-123"}


def test_primitive_response_ignored_for_root_path(ctx):
    # POST at `/` names no resource, so it has no outputs.
    schema = ctx.openapi.load_schema(
        {"/": {"post": {"responses": {"201": {"content": {"application/json": {"schema": {"type": "string"}}}}}}}}
    )

    graph = schema.analysis.dependency_graph
    operation = graph.operations.get("POST /")
    assert operation is None or operation.outputs == []


@pytest.mark.parametrize(
    ("paths", "operation_label", "payload", "resource_name", "expected"),
    [
        pytest.param(
            {
                "/recipes": {
                    "post": {"responses": {"201": {"content": {"application/json": {"schema": {"type": "string"}}}}}}
                },
                "/admin/recipes/{slug}": {
                    "get": {
                        "parameters": [{"name": "slug", "in": "path", "required": True, "schema": {"type": "string"}}],
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {"type": "object", "properties": {"slug": {"type": "string"}}}
                                    }
                                }
                            }
                        },
                    }
                },
            },
            "POST /recipes",
            "my-recipe",
            "Recipe",
            {"slug": "my-recipe"},
            id="field-from-consumer-at-different-base-path",
        ),
        pytest.param(
            {
                "/users": {
                    "post": {"responses": {"201": {"content": {"application/json": {"schema": {"type": "integer"}}}}}}
                },
                "/users/{id}": {
                    "get": {
                        "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {"type": "object", "properties": {"id": {"type": "integer"}}}
                                    }
                                }
                            }
                        },
                    }
                },
            },
            "POST /users",
            12345,
            "User",
            {"id": 12345},
            id="integer",
        ),
    ],
)
def test_primitive_identifier_response(ctx, paths, operation_label, payload, resource_name, expected):
    data_source = ctx.openapi.load_schema(paths).create_extra_data_source()
    data_source.repository.record_response(operation=operation_label, status_code=201, payload=payload)
    assert [instance.data for instance in data_source.repository.iter_instances(resource_name)] == [expected]


def test_pick_correlated_values_returns_none_for_empty_pool(ctx, user_schema_builder):
    schema = _named_user_schema(ctx, user_schema_builder)
    data_source = schema.create_extra_data_source()

    get_operation = schema["/users/{user_id}"]["GET"]
    result = data_source.pick_correlated_values(operation=get_operation).values.get((ParameterLocation.PATH, "user_id"))
    assert result is None


def test_pick_correlated_values_rotate_across_consecutive_picks(ctx, user_schema_builder):
    schema = _named_user_schema(ctx, user_schema_builder)
    data_source = schema.create_extra_data_source()

    for value in ("a", "b", "c", "d"):
        data_source.repository.record_response(
            operation=POST_USERS, status_code=CREATED, payload={"id": value, "name": "x"}
        )

    get_operation = schema["/users/{user_id}"]["GET"]
    picks = [
        data_source.pick_correlated_values(operation=get_operation).values.get((ParameterLocation.PATH, "user_id"))
        for _ in range(4)
    ]
    # Each draw deprioritizes its pick, so the first four picks cover all four values.
    assert set(picks) == {"a", "b", "c", "d"}


def test_pick_correlated_values_empty_for_unbound_operation(user_schema_builder):
    schema = user_schema_builder()
    data_source = schema.create_extra_data_source()
    operation = schema["/users"]["POST"]
    assert data_source.pick_correlated_values(operation=operation) == PoolPick()


def test_pick_correlated_values_single_family_correlated_pair(ctx, user_schema_builder):
    schema = _named_user_schema(ctx, user_schema_builder)
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(
        operation=POST_USERS, status_code=CREATED, payload={"id": "1", "name": "Alice"}
    )
    operation = schema["/users/{user_id}"]["GET"]
    result = data_source.pick_correlated_values(operation=operation)
    assert result.values == {(ParameterLocation.PATH, "user_id"): "1"}
    assert len(result.draws) == 1
    draw = result.draws[0]
    assert draw.location == ParameterLocation.PATH.value
    assert draw.parameter_name == "user_id"
    assert draw.source_operation == "POST /users"
    assert draw.source_status == 201


def test_correlated_and_per_slot_share_rotation_state(ctx, user_schema_builder):
    # Correlated and per-slot picks must deprioritize the same instance for cross-phase rotation.
    schema = _named_user_schema(ctx, user_schema_builder)
    data_source = schema.create_extra_data_source()
    for value in ("a", "b"):
        data_source.repository.record_response(
            operation=POST_USERS, status_code=CREATED, payload={"id": value, "name": "x"}
        )
    operation = schema["/users/{user_id}"]["GET"]
    correlated = data_source.pick_correlated_values(operation=operation)
    drawn_id = correlated.values[(ParameterLocation.PATH, "user_id")]
    next_pick = data_source.pick_correlated_values(operation=operation).values.get((ParameterLocation.PATH, "user_id"))
    assert next_pick != drawn_id


@pytest.mark.parametrize("mode", [GenerationMode.POSITIVE, GenerationMode.NEGATIVE], ids=["positive", "negative"])
def test_pool_overlay_respects_max_properties(ctx, mode):
    # Injecting a captured value adds a key, and the body it lands in may already be at capacity.
    schema = ctx.openapi.load_schema(
        {
            "/categories": {
                "post": {
                    "operationId": "createCategory",
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"categoryId": {"type": "string"}}}
                                }
                            },
                            "links": {
                                "CreatePost": {
                                    "operationId": "createPost",
                                    "parameters": {"categoryId": "$response.body#/categoryId"},
                                }
                            },
                        }
                    },
                }
            },
            "/posts": {
                "post": {
                    "operationId": "createPost",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "maxProperties": 2,
                            "properties": {
                                "categoryId": {"type": "string"},
                                "title": {"type": "string"},
                                "tags": {"type": "string"},
                            },
                        }
                    ),
                    "responses": {"201": {"description": "Created"}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()

    pooled_ids = [f"category-{index}" for index in range(5)]
    for value in pooled_ids:
        data_source.repository.record_response(
            operation="POST /categories", status_code=201, payload={"categoryId": value}
        )

    operation = schema["/posts"]["POST"]
    config = GenerationConfig()
    strategy = operation.body[0].get_strategy(
        operation, config, mode, feedback=FeedbackSources(extra_data_source=data_source)
    )

    pool_hits = 0
    oversized = []

    # The violating draw is rare, so fewer examples would let a regression pass.
    @run_given(strategy, max_examples=200)
    def collect(value):
        nonlocal pool_hits
        if isinstance(value, GeneratedValue):
            # A mutated draw is a negative case, where exceeding `maxProperties` is allowed.
            if value.meta is not None:
                return
            value = value.value
        if not isinstance(value, dict):
            return
        if value.get("categoryId") in pooled_ids:
            pool_hits += 1
        if len(value) > 2:
            oversized.append(value)

    assert pool_hits > 0, "Pool's Category.categoryId values never landed in the body"
    assert not oversized, f"`maxProperties` exceeded: {oversized[0]!r}"


def test_pool_draw_names_the_identity_that_produced_the_resource(ctx, user_schema_builder, response_factory):
    schema = _named_user_schema(ctx, user_schema_builder)
    data_source = schema.create_extra_data_source()
    operation = schema["/users"]["POST"]
    case = operation.Case()
    case._auth_identity = "alice"
    response = response_factory.core(
        status_code=CREATED,
        content=b'{"id": "1", "name": "Alice"}',
        method="POST",
        url="http://test.example/users",
        verify=True,
    )
    data_source.record_response(operation=operation, response=response, case=case)

    picked = data_source.pick_correlated_values(operation=schema["/users/{user_id}"]["GET"])

    assert [draw.source_identity for draw in picked.draws] == ["alice"]


CORRELATED_PICKS_SCRIPT = """
import json, sys
import schemathesis
schema = schemathesis.openapi.from_dict(json.load(sys.stdin))
data_source = schema.create_extra_data_source()
post = schema["/accounts/{accountId}/templates/{templateId}"]["POST"]
get = schema["/accounts/{accountId}/templates/{templateId}"]["GET"]
for account, template in [("a1", "t1"), ("a1", "t2"), ("a2", "t1")]:
    case = post.Case(path_parameters={"accountId": account, "templateId": template})
    data_source.record_request(operation=post, case=case, status_code=201)
print(json.dumps([list(data_source.pick_correlated_values(operation=get).values.values()) for _ in range(4)]))
"""


def test_correlated_picks_identical_across_hash_seeds(ctx):
    parameters = [ctx.openapi.parameter("path", name, {"type": "string"}) for name in ("accountId", "templateId")]
    raw_schema = ctx.openapi.build_schema(
        {
            "/accounts/{accountId}/templates/{templateId}": {
                "post": {"parameters": parameters, "responses": {"201": {"description": "Created"}}},
                "get": {"parameters": parameters},
            }
        }
    )
    outputs = {
        subprocess.run(
            [sys.executable, "-c", CORRELATED_PICKS_SCRIPT],
            input=json.dumps(raw_schema),
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
        ).stdout
        for seed in range(8)
    }
    assert [json.loads(output) for output in outputs] == [[["a1", "t1"], ["a2", "t1"], ["a1", "t1"], ["a1", "t2"]]]


def test_negative_aware_strategy_keeps_schema_examples_intact(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/projects": {
                "post": {
                    "operationId": "createProject",
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "string"}}}
                                }
                            },
                            "links": {
                                "CreateTask": {
                                    "operationId": "createTask",
                                    "parameters": {"project_id": "$response.body#/id"},
                                }
                            },
                        }
                    },
                }
            },
            "/tasks": {
                "post": {
                    "operationId": "createTask",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"project_id": {"type": "string"}},
                                    "required": ["project_id"],
                                },
                                "example": {"project_id": "declared"},
                            }
                        },
                        "required": True,
                    },
                    "responses": {"201": {"description": "Created"}},
                }
            },
        }
    )
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation="POST /projects", status_code=201, payload={"id": "captured"})
    operation = schema["/tasks"]["POST"]
    config = GenerationConfig()
    body = operation.body[0]

    generate_many(
        body.get_strategy(
            operation, config, GenerationMode.NEGATIVE, feedback=FeedbackSources(extra_data_source=data_source)
        ),
        100,
    )

    positive = generate_many(body.get_strategy(operation, config, GenerationMode.POSITIVE), 100)
    assert {"project_id": "captured"} not in positive


_ID = {"type": "integer", "minimum": 1}
_CHILD = {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}
_PARENT_PK = {"name": "parent_pk", "in": "path", "required": True, "schema": _ID}
_NAME = {"type": "object", "properties": {"name": {"type": "string"}}}
_NESTED_CHILDREN = {
    "/parents/{id}/": {
        "get": {
            "parameters": [{"name": "id", "in": "path", "required": True, "schema": _ID}],
            "responses": {
                "200": {
                    "description": "Parent",
                    "content": {
                        "application/json": {"schema": {"type": "object", "properties": {"id": {"type": "integer"}}}}
                    },
                }
            },
        }
    },
    "/parents/{parent_pk}/children/": {
        "post": {
            "parameters": [_PARENT_PK],
            "requestBody": {"required": True, "content": {"application/json": {"schema": _NAME}}},
            "responses": {"201": {"description": "Created", "content": {"application/json": {"schema": _CHILD}}}},
        }
    },
    "/parents/{parent_pk}/children/{id}/": {
        "patch": {
            "parameters": [_PARENT_PK, {"name": "id", "in": "path", "required": True, "schema": _ID}],
            "requestBody": {"required": True, "content": {"application/json": {"schema": _NAME}}},
            "responses": {"200": {"description": "Updated", "content": {"application/json": {"schema": _CHILD}}}},
        }
    },
}


def _child_created_under(schema, data_source, response_factory, parent_pk):
    create = schema["/parents/{parent_pk}/children/"]["POST"]
    response = response_factory.core(
        status_code=201,
        content=b'{"id": 4, "name": "x"}',
        method="POST",
        url=f"http://test.example/parents/{parent_pk}/children/",
        verify=True,
    )
    data_source.record_response(
        operation=create, response=response, case=create.Case(path_parameters={"parent_pk": parent_pk})
    )


# The coverage phase sends path parameters as text; the fuzzing phase keeps their declared type.
@pytest.mark.parametrize("parent_pk", ["2", 2], ids=["as-sent-by-coverage", "typed"])
def test_captured_child_is_paired_with_its_parent_in_the_declared_type(ctx, response_factory, parent_pk):
    schema = ctx.openapi.load_schema(_NESTED_CHILDREN)
    data_source = schema.create_extra_data_source()
    _child_created_under(schema, data_source, response_factory, parent_pk)

    picked = data_source.pick_correlated_values(operation=schema["/parents/{parent_pk}/children/{id}/"]["PATCH"])

    assert picked.values == {(ParameterLocation.PATH, "parent_pk"): 2, (ParameterLocation.PATH, "id"): 4}


def test_path_values_captured_from_a_request_keep_their_declared_type(ctx):
    schema = ctx.openapi.load_schema(_NESTED_CHILDREN)
    data_source = schema.create_extra_data_source()
    update = schema["/parents/{parent_pk}/children/{id}/"]["PATCH"]

    data_source.record_request(
        operation=update, case=update.Case(path_parameters={"parent_pk": "2", "id": "4"}), status_code=200
    )

    captured = [(instance.data, instance.context) for instance in data_source.repository.iter_instances("Child")]
    assert captured == [({"id": 4}, {"parent_pk": 2, "id": 4})]


def test_coverage_sends_a_captured_child_under_the_parent_it_was_created_under(ctx, response_factory):
    schema = ctx.openapi.load_schema(_NESTED_CHILDREN)
    data_source = schema.create_extra_data_source()
    _child_created_under(schema, data_source, response_factory, "2")
    update = schema["/parents/{parent_pk}/children/{id}/"]["PATCH"]

    cases = list(
        schema.iter_coverage_cases(
            update,
            generation_modes=[GenerationMode.POSITIVE],
            generation_config=schema.config.generation,
            pool_pick=data_source.pick_correlated_values(operation=update),
        )
    )
    # The base cases hold the captured pair; only a boundary mutation of `parent_pk` moves away from it.
    base = [case.path_parameters for case in cases if case._meta.phase.data.scenario.value.endswith("object")]
    assert base, "the coverage phase produced no base case"
    assert all(path == {"parent_pk": "2", "id": "4"} for path in base), base


def _pool_share(ctx, paths, producer, consumer, get_strategy):
    schema = ctx.openapi.load_schema(paths)
    data_source = schema.create_extra_data_source()
    data_source.repository.record_response(operation=producer, status_code=201, payload={"id": "known-1"})
    method, path = consumer
    results = generate_many(get_strategy(schema[path][method], data_source), 50)
    return sum(isinstance(r, GeneratedValue) and bool(r.pool_draws) for r in results) / len(results)


def _create_operation_with_link(link_name, operation_id, parameter):
    return {
        "post": {
            "responses": {
                "201": {
                    "content": {
                        "application/json": {"schema": {"type": "object", "properties": {"id": {"type": "string"}}}}
                    },
                    "links": {
                        link_name: {"operationId": operation_id, "parameters": {parameter: "$response.body#/id"}}
                    },
                }
            },
        }
    }


# Other inputs of the case are still generated, so reusing the only known resource does not repeat the case.
def test_single_captured_value_reused_alongside_generated_body_fields(ctx):
    paths = {
        "/projects": _create_operation_with_link("CreateTask", "createTask", "project_id"),
        "/tasks": {
            "post": {
                "operationId": "createTask",
                "requestBody": ctx.openapi.request_body(
                    {
                        "type": "object",
                        "properties": {"project_id": {"type": "string"}, "title": {"type": "string"}},
                        "required": ["project_id", "title"],
                    }
                ),
                "responses": {"201": {"description": "Created"}},
            }
        },
    }
    share = _pool_share(
        ctx,
        paths,
        "POST /projects",
        ("POST", "/tasks"),
        lambda operation, data_source: operation.body[0].get_strategy(
            operation,
            GenerationConfig(),
            GenerationMode.POSITIVE,
            feedback=FeedbackSources(extra_data_source=data_source),
        ),
    )
    assert share >= 0.5


def test_single_captured_value_reused_alongside_generated_path_parameters(ctx):
    paths = {
        "/sessions": _create_operation_with_link("GetSession", "getSession", "id"),
        "/sessions/{source}/{id}": {
            "get": {
                "operationId": "getSession",
                "parameters": [
                    ctx.openapi.parameter("path", "source", {"type": "string"}),
                    ctx.openapi.parameter("path", "id", {"type": "string"}),
                ],
                "responses": {"200": {"description": "Success"}},
            }
        },
    }
    share = _pool_share(
        ctx,
        paths,
        "POST /sessions",
        ("GET", "/sessions/{source}/{id}"),
        lambda operation, data_source: operation.path_parameters.get_strategy(
            operation,
            GenerationConfig(),
            GenerationMode.POSITIVE,
            feedback=FeedbackSources(extra_data_source=data_source),
        ),
    )
    assert share >= 0.5


def _fuzzing_cases(stream):
    return [
        case.value
        for scenario in stream.find_all(events.ScenarioFinished)
        if scenario.phase == PhaseName.FUZZING
        for case in scenario.recorder.cases.values()
    ]


def _run_examples_and_fuzzing(api, mode):
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.generation.update(modes=[mode])
    stream = EventStream(
        schema,
        phases=[PhaseName.EXAMPLES, PhaseName.FUZZING],
        seed=1,
        max_examples=10,
        deterministic=True,
        checks=(),
    ).execute()
    stream.assert_no_errors()
    return stream


# Credentials do not vary the resource lookup, so a security header is not another varying input.
@pytest.mark.parametrize("secured", [False, True], ids=["public", "secured"])
def test_single_captured_resource_does_not_dominate_fuzzing(ctx, secured):
    api = ctx.openapi.apps.resource_pool(secured=secured)

    stream = _run_examples_and_fuzzing(api, GenerationMode.POSITIVE)

    fuzzing_ids = [case.path_parameters["itemId"] for case in _fuzzing_cases(stream)]
    assert len(api.calls_under("/api/items/", method="GET")) >= 11
    assert len(fuzzing_ids) == 10
    assert fuzzing_ids.count(12) <= len(fuzzing_ids) / 2, fuzzing_ids
    assert len(set(fuzzing_ids)) >= len(fuzzing_ids) / 2, fuzzing_ids


def test_multiple_captured_resources_are_reused(ctx):
    api = ctx.openapi.apps.resource_pool(existing_ids=frozenset({1, 2, 12, 2999, 3000}))

    stream = _run_examples_and_fuzzing(api, GenerationMode.POSITIVE)

    fuzzing_cases = _fuzzing_cases(stream)
    assert len(fuzzing_cases) == 10
    assert sum(bool(case.meta.pool_draws) for case in fuzzing_cases) >= len(fuzzing_cases) / 2


# At most three items exist at once, so deleting them shrinks the pool to nothing between test cases.
@pytest.mark.parametrize(
    "other_parameters",
    [[], [("query", "force", {"type": "boolean"})]],
    ids=["id_only", "with_another_parameter"],
)
def test_deleting_captured_resources_does_not_end_fuzzing_early(ctx, other_parameters):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"slot": {"type": "integer", "minimum": 0, "maximum": 2}},
                            "required": ["slot"],
                            "additionalProperties": False,
                        }
                    ),
                    "responses": {
                        "201": ctx.openapi.response(
                            {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
                        ),
                        "409": {"description": "Slot taken"},
                    },
                }
            },
            "/items/{id}": {
                "delete": {
                    "operationId": "deleteItem",
                    "parameters": [
                        ctx.openapi.parameter("path", "id", {"type": "integer"}),
                        *(ctx.openapi.parameter(*parameter) for parameter in other_parameters),
                    ],
                    "responses": {"204": {"description": "Deleted"}, "404": {"description": "Not found"}},
                }
            },
        }
    )
    slots: dict[int, int] = {}
    next_id = itertools.count(100)

    @app.route("/items", methods=["POST"])
    def create_item():
        slot = request.json["slot"]
        if slot in slots.values():
            return jsonify({"detail": "Slot taken"}), 409
        item_id = next(next_id)
        slots[item_id] = slot
        return jsonify({"id": item_id}), 201

    @app.route("/items/<int:item_id>", methods=["DELETE"])
    def delete_item(item_id):
        if slots.pop(item_id, None) is None:
            return jsonify({"detail": "Not found"}), 404
        return "", 204

    api = ctx.openapi.serve(app)
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])

    stream = EventStream(schema, phases=[PhaseName.FUZZING], seed=1, max_examples=25, checks=()).execute()

    stream.assert_no_errors()
    deletes = [case for case in _fuzzing_cases(stream) if case.operation.label == "DELETE /items/{id}"]
    assert len(deletes) == 25


# A valid id with an invalid body reaches the update logic instead of stopping at 404.
def test_captured_resource_is_reused_when_other_inputs_vary(ctx):
    api = ctx.openapi.serve(basic.resource_update())

    stream = _run_examples_and_fuzzing(api, GenerationMode.NEGATIVE)

    item_ids = [
        case.path_parameters["itemId"]
        for case in _fuzzing_cases(stream)
        if case.method.upper() == "PATCH"
        and case.meta.components["path"].mode == GenerationMode.POSITIVE
        and case.meta.components["body"].mode == GenerationMode.NEGATIVE
    ]
    assert item_ids
    assert item_ids.count(12) >= len(item_ids) / 2, item_ids

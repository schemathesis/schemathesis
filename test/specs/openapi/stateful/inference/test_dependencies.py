from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from urllib.parse import quote, unquote

import pytest
from flask import jsonify, request
from hypothesis import HealthCheck, Phase, settings
from syrupy.extensions.json import JSONSnapshotExtension

import schemathesis
from schemathesis.generation.modes import GenerationMode
from schemathesis.specs.openapi.stateful import dependencies
from schemathesis.specs.openapi.stateful.dependencies import analyze, naming
from schemathesis.specs.openapi.stateful.dependencies.models import infer_fk_target
from test.utils import inferred_links

KNOWN_INCORRECT_FIELD_MAPPINGS = {
    "merge-empty-schema-then-detailed": frozenset(
        [
            "Directory",
        ]
    ),
    "id-no-match": frozenset(
        [
            "Brand",
        ]
    ),
}


def make_user_paths(content, include_operation_id=True, post_status: str = "201"):
    post = {
        "responses": {post_status: {"content": content}},
    }
    if include_operation_id:
        post["operationId"] = "createUser"

    get = {
        "parameters": [
            {
                "name": "id",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            }
        ],
    }
    if include_operation_id:
        get["operationId"] = "getUser"

    return {
        "/users": {"post": post},
        "/users/{id}": {"get": get},
    }


def response(status: str, schema=None, content_type: str = "application/json"):
    container = {"responses": {status: {"description": "Text"}}}
    if schema is not None:
        container["responses"][status]["content"] = {content_type: {"schema": schema}}
    return container


INTEGER = {"type": "integer"}


def path_param(name: str, param_type: str = "string", required: bool = True):
    return {"name": name, "in": "path", "required": required, "schema": {"type": param_type}}


def operation(method: str, path: str, response_status: str, response_schema=None, parameters=None, operation_id=None):
    operation = response(response_status, response_schema)
    if parameters:
        operation["parameters"] = parameters
    if operation_id:
        operation["operationId"] = operation_id
    return {path: {method: operation}}


def ref(ref_path: str):
    return {"$ref": ref_path}


def component_ref(schema_name: str):
    return ref(f"#/components/schemas/{schema_name}")


def json_response(status: str, schema):
    return response(status, schema, "application/json")


def operation_with_body(
    method: str,
    path: str,
    response_status: str,
    request_body_schema,
    response_schema=None,
    parameters=None,
    operation_id=None,
):
    operation = response(response_status, response_schema)
    operation["requestBody"] = {"content": {"application/json": {"schema": request_body_schema}}, "required": True}
    if parameters:
        operation["parameters"] = parameters
    if operation_id:
        operation["operationId"] = operation_id
    return {path: {method: operation}}


def analyze_dependencies(ctx, paths, **kwargs):
    schema = ctx.openapi.load_schema(paths, **kwargs)
    return schema, analyze(schema)


ORDER_REQUEST_WITH_CUSTOMER = {
    "type": "object",
    "properties": {"customer_id": {"type": "string"}, "total": {"type": "number"}},
    "required": ["customer_id"],
}

ORDER_RESPONSE = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "customer_id": {"type": "string"}, "total": {"type": "number"}},
    "required": ["id"],
}

PRODUCT_REQUEST = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
    "required": ["name"],
}

PRODUCT_RESPONSE = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "price": {"type": "number"}},
    "required": ["id"],
}


USER_SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "string"}},
    "required": ["id"],
}
SCHEMA_WITH_ID = {
    "type": "object",
    "properties": {"id": {"type": "string"}},
    "required": ["id"],
}
RECIPIENT_WITH_KEY = {
    "type": "object",
    "properties": {"id": component_ref("RecipientKey")},
    "required": ["id"],
}
RECIPIENT_DEVICE_COMPONENTS = {
    "schemas": {
        "Recipient": RECIPIENT_WITH_KEY,
        "RecipientKey": {"type": "string"},
        "DeviceDetails": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "recipient_id": component_ref("RecipientKey")},
            "required": ["name", "recipient_id"],
        },
        "Device": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "recipient_id": {"type": "string"}},
            "required": ["id"],
        },
    }
}
ORDER_WITH_NESTED_WAREHOUSE = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "shipping": {"type": "object", "properties": {"warehouse_id": {"type": "string"}}},
    },
    "required": ["id"],
}
PRODUCT_WITH_PRICE = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "price": {"type": "number"}},
    "required": ["id", "name", "price"],
}


@pytest.fixture
def snapshot_json(snapshot):
    return snapshot.with_defaults(extension_class=JSONSnapshotExtension)


@pytest.mark.parametrize(
    ["paths", "components"],
    [
        pytest.param(
            make_user_paths(
                {
                    "application/json": {
                        "schema": USER_SCHEMA,
                    }
                }
            ),
            None,
            id="normal-schema",
        ),
        pytest.param(
            operation("post", "/users", "201", USER_SCHEMA),
            None,
            id="only-producer",
        ),
        pytest.param(
            {
                **operation("post", "/users", "201", component_ref("User")),
                **operation("post", "/users-2", "201", component_ref("User")),
            },
            {
                "schemas": {
                    "User": USER_SCHEMA,
                }
            },
            id="normal-schema-two-producers",
        ),
        pytest.param(
            {
                **operation("get", "/users/{id}", "200", component_ref("User"), [path_param("id")]),
                **operation("get", "/users/{userId}/messages", "200", component_ref("User"), [path_param("userId")]),
            },
            {
                "schemas": {
                    "User": USER_SCHEMA,
                }
            },
            id="different-names-for-same-resource-two-consumers",
        ),
        pytest.param(
            {
                **operation("delete", "/spaces/{id}", "200"),
                **operation("post", "/spaces/{spaceId}/topic", "201"),
            },
            None,
            id="different-names-for-same-resource",
        ),
        pytest.param(
            operation("get", "/users/{id}", "200", component_ref("User")),
            {
                "schemas": {
                    "User": USER_SCHEMA,
                }
            },
            id="only-consumer",
        ),
        pytest.param(
            make_user_paths(
                {
                    "application/json": {
                        "schema": USER_SCHEMA,
                    }
                },
                post_status="200",
            ),
            None,
            id="producer-non-201",
        ),
        pytest.param(
            make_user_paths({"application/json": {}}),
            None,
            id="missing-schema",
        ),
        pytest.param(
            make_user_paths(
                {
                    "application/json": {
                        "schema": True,
                    }
                }
            ),
            None,
            id="schema-true",
        ),
        pytest.param(
            make_user_paths({"application/json": {"schema": {}}}),
            None,
            id="schema-without-fields",
        ),
        pytest.param(
            make_user_paths(
                {
                    "application/json": {
                        "schema": component_ref("User"),
                    }
                },
            ),
            {"schemas": {"User": USER_SCHEMA}},
            id="ref-to-component",
        ),
        pytest.param(
            make_user_paths({"application/json": {"schema": USER_SCHEMA}}, include_operation_id=False),
            None,
            id="infer-from-path",
        ),
        pytest.param(
            operation("post", "/items", "400"),
            None,
            id="producer-response-no-match",
        ),
        pytest.param(
            operation("get", "/items", "400"),
            None,
            id="consumer-response-no-match",
        ),
        pytest.param(
            operation("get", "/items", "202"),
            None,
            id="consumer-response-non-200",
        ),
        pytest.param(
            operation("post", "/", "201", USER_SCHEMA),
            None,
            id="empty-path-producer",
        ),
        pytest.param(
            operation("get", "/", "200", USER_SCHEMA),
            None,
            id="empty-path-consumer",
        ),
        pytest.param(
            operation("post", "/", "201", True),
            None,
            id="empty-path-boolean",
        ),
        pytest.param(
            make_user_paths(
                {
                    "application/json": {
                        "schema": {
                            "$ref": "#/unknown",
                        }
                    }
                }
            ),
            None,
            id="unresolvable-ref",
        ),
        pytest.param(
            {"/path": {"get": {"responses": []}}},
            None,
            id="malformed_operation",
        ),
        pytest.param(
            {
                **operation(
                    "get",
                    "/users/{userId}/posts",
                    "200",
                    SCHEMA_WITH_ID,
                    [
                        path_param("userId"),
                        {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer"}},
                    ],
                ),
                **operation("post", "/users", "201", SCHEMA_WITH_ID),
            },
            None,
            id="path-and-query-params",
        ),
        pytest.param(
            {
                **operation("post", "/users", "201", USER_SCHEMA),
                **operation(
                    "post",
                    "/users/{userId}/posts",
                    "201",
                    SCHEMA_WITH_ID,
                    [path_param("userId")],
                ),
                **operation(
                    "get",
                    "/users/{userId}/posts/{postId}",
                    "200",
                    parameters=[
                        path_param("userId"),
                        path_param("postId"),
                    ],
                ),
            },
            None,
            id="nested-resources",
        ),
        pytest.param(
            {
                **operation("post", "/channels", "201", SCHEMA_WITH_ID),
                **operation(
                    "get",
                    "/channels/{channel_id}/messages",
                    "200",
                    {
                        "type": "array",
                        "items": component_ref("Message"),
                    },
                    [
                        path_param("channel_id"),
                    ],
                ),
            },
            {
                "schemas": {
                    "Message": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
                        "required": ["id", "text"],
                    }
                }
            },
            id="array-response-at-root",
        ),
        pytest.param(
            {
                **operation("get", "/channels/", "200", {"type": "array", "items": True}),
            },
            None,
            id="array-response-with-true",
        ),
        pytest.param(
            {
                "/search": {
                    "get": {
                        "parameters": [
                            {
                                "name": "user_guid",
                                "in": "query",
                                "schema": {"type": "string"},
                            },
                        ]
                    }
                },
                "/profile": {
                    "get": {
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "$ref": "#/components/schemas/User",
                                        }
                                    }
                                }
                            }
                        }
                    }
                },
            },
            {"schemas": {"User": {"properties": {"guid": {"type": "string"}}}}},
            id="field-name-suffix",
        ),
        pytest.param(
            {
                "/something": {
                    "post": {
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "$ref": "#/components/schemas/Category",
                                        }
                                    }
                                }
                            }
                        }
                    }
                },
                "/categories/{id}.json": {
                    "delete": {
                        "responses": {
                            "200": {
                                "description": "Ok",
                            }
                        }
                    }
                },
            },
            {
                "schemas": {
                    "Category": {
                        "properties": {
                            "category": component_ref("CategoryFields"),
                        }
                    },
                    "CategoryFields": {
                        "properties": {
                            "id": {"type": "integer"},
                        },
                        "type": "object",
                    },
                }
            },
            id="field-as-resource-name",
        ),
        pytest.param(
            {
                **operation("post", "/blog/posts", "201", component_ref("Blog post public")),
                **operation("get", "/blog/posts/{postId}", "200", component_ref("Blog post"), [path_param("postId")]),
            },
            {
                "schemas": {
                    "Blog post public": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "body": {"type": "string"}},
                        "required": ["id", "body"],
                    },
                    "Blog post": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "checksum": {"type": "string"},
                            "body": {"type": "string"},
                        },
                        "required": ["id", "body"],
                    },
                }
            },
            id="schema-names-mismatch",
        ),
        pytest.param(
            {
                **operation("get", "/books/", "200", component_ref("Books")),
                **operation("get", "/books/{id}/notes", "200", component_ref("Note")),
            },
            {
                "schemas": {
                    "Books": {"type": "array", "items": component_ref("Book")},
                    "Book": SCHEMA_WITH_ID,
                    "Note": SCHEMA_WITH_ID,
                }
            },
            id="link-from-listing-to-details",
        ),
        pytest.param(
            {
                **operation(
                    "get",
                    "/channels/{channel_id}/messages",
                    "200",
                    {
                        "type": "object",
                        "properties": {
                            "data": {
                                "type": "array",
                                "items": component_ref("Message"),
                            },
                            "total": {"type": "integer"},
                            "page": {"type": "integer"},
                        },
                    },
                    [path_param("channel_id")],
                ),
                **operation("post", "/channels", "201", SCHEMA_WITH_ID),
            },
            {
                "schemas": {
                    "Message": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
                        "required": ["id", "text"],
                    }
                }
            },
            id="pagination-django-style",
        ),
        pytest.param(
            {
                **operation(
                    "get",
                    "/groups",
                    "200",
                    {
                        "properties": {
                            "nextLink": {"type": "string"},
                            "value": {"items": {"properties": {"id": {"type": "string"}}}, "type": "array"},
                        }
                    },
                ),
                **operation(
                    "get",
                    "/groups/{groupId}/users",
                    "200",
                    {
                        "properties": {
                            "nextLink": {"type": "string"},
                            "value": {"items": {"properties": {"id": {"type": "string"}}}, "type": "array"},
                        }
                    },
                ),
            },
            None,
            id="pagination-azure-style",
        ),
        pytest.param(
            {
                **operation(
                    "get",
                    "/groups",
                    "200",
                    {
                        "properties": {
                            "nextLink": {"type": "string"},
                            "random-field-with_items": {
                                "items": {"properties": {"id": {"type": "string"}}},
                                "type": "array",
                            },
                        }
                    },
                ),
            },
            None,
            id="pagination-unknown-style",
        ),
        pytest.param(
            {
                **operation(
                    "get",
                    "/channels/{channel_id}/messages",
                    "200",
                    component_ref("MessageList"),
                    [path_param("channel_id")],
                ),
                **operation("post", "/channels", "201", SCHEMA_WITH_ID),
            },
            {
                "schemas": {
                    "MessageList": {
                        "type": "object",
                        "properties": {
                            "data": {"type": "array", "items": component_ref("Message")},
                            "total": {"type": "integer"},
                            "page": {"type": "integer"},
                        },
                    },
                    "Message": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
                        "required": ["id", "text"],
                    },
                }
            },
            id="pagination-django-style-behind-ref",
        ),
        pytest.param(
            operation(
                "get",
                "/users",
                "200",
                {
                    "type": "object",
                    "properties": {
                        "_embedded": {
                            "type": "object",
                            "properties": {
                                "another": True,
                                "users": {
                                    "type": "array",
                                    "items": SCHEMA_WITH_ID,
                                },
                            },
                        },
                        "page": {
                            "type": "object",
                            "properties": {
                                "size": {"type": "integer"},
                                "totalElements": {"type": "integer"},
                            },
                        },
                    },
                },
            ),
            None,
            id="pagination-hal-embedded",
        ),
        pytest.param(
            {
                **operation(
                    "get",
                    "/items/runner-groups",
                    "200",
                    {
                        "properties": {
                            "runner_groups": {
                                "type": "array",
                                "items": SCHEMA_WITH_ID,
                            },
                            "total_count": {"type": "integer"},
                        }
                    },
                ),
                **operation(
                    "delete",
                    "/items/{runner_group_id}",
                    "200",
                ),
            },
            None,
            id="pagination-github-style",
        ),
        pytest.param(
            operation(
                "get",
                "/users",
                "200",
                {
                    "type": "object",
                    "properties": {
                        "_embedded": {
                            "type": "object",
                        },
                        "page": {
                            "type": "object",
                            "properties": {
                                "size": {"type": "integer"},
                                "totalElements": {"type": "integer"},
                            },
                        },
                    },
                },
            ),
            None,
            id="pagination-hal-embedded-broken",
        ),
        pytest.param(
            {
                **operation("post", "/users", "201", component_ref("User")),
                **operation("get", "/users/{userId}", "200", component_ref("User"), [path_param("userId")]),
            },
            {
                "schemas": {
                    "BaseEntity": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "createdAt": {"type": "string", "format": "date-time"},
                            "updatedAt": {"type": "string", "format": "date-time"},
                        },
                        "required": ["id"],
                    },
                    "User": {
                        "allOf": [
                            component_ref("BaseEntity"),
                            {
                                "type": "object",
                                "properties": {"email": {"type": "string"}, "name": {"type": "string"}},
                                "required": ["email"],
                            },
                        ]
                    },
                }
            },
            id="allOf-composition",
        ),
        pytest.param(
            operation(
                "post",
                "/users",
                "201",
                {
                    "allOf": [
                        {
                            "$ref": component_ref("product-example-1/value/data/pas"),
                        }
                    ]
                },
            ),
            {
                "schemas": {
                    "product-example-1": {
                        "value": {
                            "data": {
                                "pas": None,
                            }
                        }
                    }
                }
            },
            id="bundling-error",
        ),
        pytest.param(
            {
                "/users": {
                    "get": json_response("200", component_ref("PagedUsers")),
                    "post": json_response("201", component_ref("User")),
                },
            },
            {
                "schemas": {
                    "User": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "email": {"type": "string"},
                            "name": {"type": "string"},
                        },
                        "required": ["id", "email"],
                    },
                    "PaginationMeta": {
                        "type": "object",
                        "properties": {
                            "page": {"type": "integer"},
                            "pageSize": {"type": "integer"},
                            "total": {"type": "integer"},
                        },
                    },
                    "PagedUsers": {
                        "allOf": [
                            component_ref("PaginationMeta"),
                            {
                                "type": "object",
                                "properties": {"data": {"type": "array", "items": component_ref("User")}},
                            },
                        ]
                    },
                }
            },
            id="pagination-with-allof-mixin",
        ),
        pytest.param(
            operation("get", "/merchants", "200", component_ref("MerchantsResponse")),
            {
                "schemas": {
                    "Merchant": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "category": {"type": "string"},
                        },
                        "required": ["id"],
                    },
                    "Merchants": {"type": "array", "items": component_ref("Merchant")},
                    "MerchantsResponse": {
                        "type": "object",
                        "properties": {"Merchants": component_ref("Merchants")},
                    },
                }
            },
            id="externally-tagged-many",
        ),
        pytest.param(
            operation("get", "/merchants", "200", component_ref("MerchantsResponse")),
            {
                "schemas": {
                    "MerchantsResponse": {
                        "type": "object",
                        "properties": {"Merchants": {"type": "string"}},
                    },
                }
            },
            id="externally-tagged-primitive-types",
        ),
        pytest.param(
            operation("get", "/merchants", "200", component_ref("MerchantsResponse")),
            {
                "schemas": {
                    "Base": {"type": "object"},
                    "Foo": {"type": "object"},
                    "Merchant": {"allOf": [component_ref("Base"), component_ref("Foo")]},
                    "MerchantsResponse": {
                        "type": "object",
                        "properties": {"Merchants": component_ref("Merchant")},
                    },
                }
            },
            id="externally-tagged-all-of-multiple-inner-refs",
        ),
        pytest.param(
            operation("get", "/geo/adminDivisions", "200", component_ref("PopulatedPlacesResponse")),
            {
                "schemas": {
                    "BaseCollectionResponse": {
                        "type": "object",
                        "properties": {
                            "links": {"type": "array", "items": {"type": "object"}},
                            "metadata": {"type": "object", "properties": {"totalCount": {"type": "integer"}}},
                        },
                    },
                    "PopulatedPlaceSummary": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "name": {"type": "string"},
                            "country": {"type": "string"},
                            "latitude": {"type": "number"},
                            "longitude": {"type": "number"},
                        },
                        "required": ["id", "name"],
                    },
                    "PopulatedPlacesResponse": {
                        "allOf": [
                            component_ref("BaseCollectionResponse"),
                            {
                                "type": "object",
                                "properties": {
                                    "data": {
                                        "type": "array",
                                        "items": component_ref("PopulatedPlaceSummary"),
                                    }
                                },
                            },
                        ]
                    },
                }
            },
            id="allof-pagination-with-data",
        ),
        pytest.param(
            operation(
                "get",
                "/channels",
                "200",
                {
                    "oneOf": [
                        {
                            "type": "array",
                            "items": component_ref("ChannelDetails"),
                        },
                        {"type": "array", "items": {"type": "string"}},
                    ]
                },
            ),
            {
                "schemas": {
                    "ChannelDetails": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "memberCount": {"type": "integer"},
                        },
                        "required": ["id"],
                    }
                }
            },
            id="oneof-structured-vs-primitive-array",
        ),
        pytest.param(
            operation(
                "get",
                "/status",
                "200",
                {
                    "oneOf": [
                        component_ref("DetailedStatus"),
                        {"type": "string"},
                    ]
                },
            ),
            {
                "schemas": {
                    "DetailedStatus": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "state": {"type": "string"},
                            "message": {"type": "string"},
                        },
                    }
                }
            },
            id="oneof-object-vs-primitive",
        ),
        pytest.param(
            operation(
                "get",
                "/items",
                "200",
                {
                    "oneOf": [
                        component_ref("Product"),
                        component_ref("Service"),
                    ]
                },
            ),
            {
                "schemas": {
                    "Product": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "price": {"type": "number"}},
                    },
                    "Service": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "duration": {"type": "integer"}},
                    },
                }
            },
            id="oneof-multiple-structured-objects",
        ),
        pytest.param(
            operation(
                "get",
                "/data",
                "200",
                {
                    "anyOf": [
                        component_ref("DataRecord"),
                        {"type": "null"},
                    ]
                },
            ),
            {
                "schemas": {
                    "DataRecord": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "value": {"type": "string"}},
                    }
                }
            },
            id="anyof-object-vs-null",
        ),
        pytest.param(
            operation(
                "get",
                "/data",
                "200",
                {
                    "anyOf": [
                        {"type": "null"},
                        {"type": "string"},
                    ]
                },
            ),
            None,
            id="anyof-primitive-types",
        ),
        pytest.param(
            operation(
                "get",
                "/data",
                "200",
                {
                    "anyOf": [
                        {"items": True, "type": "array"},
                        {"allOf": [True]},
                    ]
                },
            ),
            None,
            id="anyof-nested-complex-types",
        ),
        pytest.param(
            operation("get", "/data", "200", {"anyOf": 42}),
            None,
            id="anyof-invalid",
        ),
        pytest.param(
            {
                **operation("get", "/directories/{id}", "200", {}, [path_param("id")]),
                **operation("get", "/files/{id}", "200", {}, [path_param("id")]),
                **operation(
                    "get",
                    "/oauth2/1/files/{id}",
                    "200",
                    {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "details": {"type": "object"},
                            "metadata": {"type": "string"},
                        },
                    },
                    [path_param("id")],
                ),
            },
            None,
            id="merge-empty-schema-then-detailed",
        ),
        pytest.param(
            operation(
                "get",
                "/tags/{resourceArn}",
                "200",
                component_ref("ListTagsForResourceOutput"),
                [path_param("resourceArn")],
            ),
            {
                "schemas": {
                    "ListTagsForResourceOutput": {
                        "type": "object",
                        "required": ["tags"],
                        "properties": {
                            "tags": {
                                "allOf": [
                                    component_ref("TagMap"),
                                    {},
                                ]
                            },
                        },
                    },
                    "TagMap": {
                        "type": "object",
                        "minProperties": 0,
                        "maxProperties": 200,
                        "properties": {"id": {"type": "string"}},
                    },
                }
            },
            id="allOf-inside-tagged-union",
        ),
        pytest.param(
            operation(
                "get",
                "/tags/{resourceArn}",
                "200",
                component_ref("ListTagsForResourceOutput"),
                [path_param("resourceArn")],
            ),
            {
                "schemas": {
                    "ListTagsForResourceOutput": {
                        "type": "object",
                        "required": ["tags"],
                        "properties": {
                            "tag": True,
                            "tags": {
                                "allOf": [
                                    True,
                                    component_ref("TagList"),
                                    {},
                                ]
                            },
                        },
                    },
                    "TagList": {
                        "items": component_ref("Tag"),
                    },
                    "Tag": {
                        "properties": {"id": {"type": "string"}},
                    },
                }
            },
            id="allOf-inside-tagged-union-with-items",
        ),
        pytest.param(
            {
                **operation("get", "/brands/{brandId}", "200", component_ref("Brand"), [path_param("brandId")]),
                **operation("post", "/brands", "201", component_ref("Brand")),
            },
            {
                "schemas": {
                    "Brand": {
                        "type": "object",
                        "required": ["BrandId"],
                        "properties": {
                            "BrandId": {"type": "string"},
                        },
                    },
                }
            },
            id="id-match-to-pascal-case",
        ),
        pytest.param(
            {
                **operation("get", "/brands/{id}", "200", component_ref("Brand"), [path_param("id")]),
                **operation("post", "/brands", "201", component_ref("Brand")),
            },
            {
                "schemas": {
                    "Brand": {
                        "type": "object",
                        "required": ["brandId"],
                        "properties": {
                            "brandId": {"type": "string"},
                        },
                    },
                }
            },
            id="id-match-id-to-prefixed",
        ),
        pytest.param(
            {
                **operation("get", "/brands/{id}", "200", component_ref("Brand"), [path_param("id")]),
                **operation("post", "/brands", "201", component_ref("Brand")),
            },
            {
                "schemas": {
                    "Brand": {
                        "type": "object",
                        "required": ["name"],
                        "properties": {
                            "name": {"type": "string"},
                        },
                    },
                }
            },
            id="id-no-match",
        ),
        pytest.param(
            {
                **operation("get", "/brands/{id}", "200", component_ref("Brand"), [path_param("id")]),
                **operation("post", "/brands", "201", component_ref("Brand")),
            },
            {
                "schemas": {
                    "Brand": {
                        "type": "object",
                        "required": ["id"],
                        "properties": {
                            "id": {"type": "string"},
                        },
                    },
                }
            },
            id="id-direct-match",
        ),
        pytest.param(
            {
                "/data_requests/{data_request_id}": {
                    "get": {},
                    "put": json_response(
                        "200",
                        {
                            "properties": {
                                "data_request": {
                                    "properties": {
                                        "id": {
                                            "type": "string",
                                        }
                                    }
                                }
                            }
                        },
                    ),
                },
            },
            None,
            id="same-name-wrapper",
        ),
        pytest.param(
            {
                "/{source}/datasets": {
                    "get": json_response(
                        "200",
                        {
                            "properties": {
                                "datasets": {
                                    "items": {
                                        "properties": {
                                            "dataset": {"$ref": "#/components/schemas/dataset"},
                                            "links": {},
                                        },
                                        "type": "object",
                                    },
                                    "type": "array",
                                },
                                "links": {},
                                "total_count": {"type": "integer"},
                            }
                        },
                    )
                },
                "/{source}/datasets/{dataset_id}/exports/json": {"get": {}},
            },
            {
                "schemas": {
                    "dataset": SCHEMA_WITH_ID,
                }
            },
            id="wrapper-with-items",
        ),
        pytest.param(
            {
                "/comments/{id}/read": {
                    "patch": {
                        "responses": {
                            "200": {"$ref": "#/components/responses/ReadCommentResponse"},
                        },
                    }
                }
            },
            {
                "responses": {
                    "ReadCommentResponse": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "properties": {"data": {"allOf": [{"$ref": "#/components/schemas/ReadComment"}]}}
                                }
                            }
                        }
                    }
                },
                "schemas": {
                    "Comment": {"properties": {"id": {}}},
                    "ReadComment": {"allOf": [{"$ref": "#/components/schemas/Comment"}]},
                },
            },
            id="multiple-all-of-layers",
        ),
        pytest.param(
            {
                **operation("post", "/customers", "201", SCHEMA_WITH_ID, operation_id="createCustomer"),
                **operation_with_body(
                    "post", "/orders", "201", ORDER_REQUEST_WITH_CUSTOMER, ORDER_RESPONSE, operation_id="createOrder"
                ),
            },
            None,
            id="requestbody-with-producer-id",
        ),
        pytest.param(
            {
                **operation_with_body(
                    "post", "/orders", "201", ORDER_REQUEST_WITH_CUSTOMER, ORDER_RESPONSE, operation_id="createOrder"
                ),
                **operation("post", "/customers", "201", SCHEMA_WITH_ID, operation_id="createCustomer"),
            },
            None,
            id="requestbody-producer-discovered-later",
        ),
        pytest.param(
            {
                **operation("post", "/customers", "201", SCHEMA_WITH_ID, operation_id="createCustomer"),
                **operation_with_body(
                    "post", "/products", "201", PRODUCT_REQUEST, PRODUCT_RESPONSE, operation_id="createProduct"
                ),
            },
            None,
            id="requestbody-without-producer-id",
        ),
        pytest.param(
            {
                **operation("post", "/recipients", "201", component_ref("Recipient"), operation_id="createRecipient"),
                **operation_with_body(
                    "post",
                    "/devices",
                    "201",
                    component_ref("DeviceDetails"),
                    component_ref("Device"),
                    operation_id="createDevice",
                ),
            },
            RECIPIENT_DEVICE_COMPONENTS,
            id="requestbody-field-ref-to-producer-schema",
        ),
        pytest.param(
            {
                **operation("post", "/recipients", "201", component_ref("Recipient"), operation_id="createRecipient"),
                "/devices": {
                    "post": {
                        "operationId": "createDevice",
                        "requestBody": {
                            "content": {
                                "application/json": {"schema": component_ref("DeviceDetails")},
                                "application/xml": {"schema": component_ref("DeviceDetails")},
                            },
                            "required": True,
                        },
                        "responses": {
                            "201": {
                                "description": "Device created",
                                "content": {"application/json": {"schema": component_ref("Device")}},
                            }
                        },
                    }
                },
            },
            RECIPIENT_DEVICE_COMPONENTS,
            id="requestbody-multiple-content-types-same-schema",
        ),
        pytest.param(
            {
                "/devices": {
                    "post": {
                        "operationId": "createDevice",
                        "requestBody": {
                            "content": {
                                ";invalid/media-type=malformed": {"schema": SCHEMA_WITH_ID},
                            },
                            "required": True,
                        },
                        "responses": {
                            "201": {
                                "description": "Device created",
                                "content": {"application/json": {"schema": SCHEMA_WITH_ID}},
                            }
                        },
                    }
                }
            },
            None,
            id="requestbody-invalid-media-type-key",
        ),
        pytest.param(
            {
                **operation("post", "/orders", "201", component_ref("Order"), operation_id="createOrder"),
                **operation("get", "/users/{userId}", "200", component_ref("User"), [path_param("userId")]),
            },
            {
                "schemas": {
                    "User": SCHEMA_WITH_ID,
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "user": component_ref("User"),
                            "another": True,
                            "total": {"type": "number"},
                        },
                        "required": ["id", "user", "total"],
                    },
                }
            },
            id="subresource-extraction-nested-ref",
        ),
        pytest.param(
            {
                **operation("get", "/tags/{tagId}", "200", component_ref("Tag")),
                "/tags/bulk": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "items": component_ref("Tag"),
                                    }
                                }
                            }
                        }
                    }
                },
            },
            {"schemas": {"Tag": SCHEMA_WITH_ID}},
            id="array-input",
        ),
        pytest.param(
            {
                **operation("post", "/items", "201", SCHEMA_WITH_ID),
                **operation(
                    "get",
                    "/items/search",
                    "200",
                    SCHEMA_WITH_ID,
                    [{"name": "itemId", "in": "query", "required": True, "schema": {"type": "string"}}],
                ),
            },
            None,
            id="query-parameter-consumer",
        ),
        pytest.param(
            {
                **operation(
                    "get",
                    "/conversations",
                    "200",
                    {
                        "properties": {
                            "_embedded": {
                                "properties": {
                                    "conversations": {
                                        "items": {
                                            "properties": {
                                                "_links": {},
                                                "name": {},
                                                "uuid": {"type": "string"},
                                            }
                                        },
                                        "type": "array",
                                    }
                                }
                            }
                        }
                    },
                ),
                **operation(
                    "delete",
                    "/conversations/{conversation_id}/members/{member_id}",
                    "200",
                    parameters=[
                        path_param("conversation_id"),
                        path_param("member_id"),
                    ],
                ),
            },
            None,
            id="id-synonym-uuid-field-matching",
        ),
        pytest.param(
            {
                **operation("post", "/balances", "201", component_ref("BalanceResponse")),
                **operation(
                    "get",
                    "/balances/{id}",
                    "200",
                    component_ref("BalanceResponse"),
                    [path_param("id")],
                ),
            },
            {
                "schemas": {
                    "BalanceResponse": {
                        "type": "object",
                        "properties": {
                            "result": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "amount": {"type": "number"},
                                },
                                "required": ["id"],
                            }
                        },
                        "required": ["result"],
                    }
                }
            },
            id="nested-id-field-behind-result",
        ),
        pytest.param(
            {
                **operation("get", "/leagues", "200", {"type": "array", "items": component_ref("League")}),
                **operation(
                    "get",
                    "/leagues/{league_id_or_slug}",
                    "200",
                    component_ref("League"),
                    [path_param("league_id_or_slug")],
                ),
                **operation(
                    "get",
                    "/leagues/{league_id_or_slug}/matches",
                    "200",
                    {"type": "array", "items": component_ref("Match")},
                    [path_param("league_id_or_slug")],
                ),
            },
            {
                "schemas": {
                    "League": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "slug": {"type": "string"},
                            "name": {"type": "string"},
                        },
                        "required": ["id", "slug"],
                    },
                    "Match": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "league_id": {"type": "integer"},
                        },
                        "required": ["id"],
                    },
                }
            },
            id="composite-id-or-slug-suffix",
        ),
        pytest.param(
            {
                **operation("get", "/categories", "200", {"type": "array", "items": component_ref("Category")}),
                **operation(
                    "get",
                    "/categories/{category_id_or_slug}",
                    "200",
                    component_ref("Category"),
                    [path_param("category_id_or_slug")],
                ),
            },
            {
                "schemas": {
                    "Category": {
                        "type": "object",
                        "properties": {
                            "slug": {"type": "string"},
                            "name": {"type": "string"},
                        },
                        "required": ["slug"],
                    },
                }
            },
            id="composite-id-or-slug-fallback-to-slug",
        ),
        pytest.param(
            {
                **operation("get", "/tags", "200", {"type": "array", "items": component_ref("Tag")}),
                **operation(
                    "get",
                    "/tags/{tag_slug}",
                    "200",
                    component_ref("Tag"),
                    [path_param("tag_slug")],
                ),
            },
            {
                "schemas": {
                    "Tag": {
                        "type": "object",
                        "properties": {
                            "slug": {"type": "string"},
                            "name": {"type": "string"},
                        },
                        "required": ["slug"],
                    },
                }
            },
            id="slug-suffix-field-matching",
        ),
        pytest.param(
            {
                **operation("post", "/recipes", "201", {"type": "string"}),
                **operation(
                    "get",
                    "/recipes/{slug}",
                    "200",
                    component_ref("Recipe"),
                    [path_param("slug")],
                ),
            },
            {
                "schemas": {
                    "Recipe": {
                        "type": "object",
                        "properties": {
                            "slug": {"type": "string"},
                            "name": {"type": "string"},
                        },
                        "required": ["slug"],
                    },
                }
            },
            id="post-returns-string-identifier",
        ),
        pytest.param(
            {
                **operation(
                    "get",
                    "/backups",
                    "200",
                    component_ref("AllBackups"),
                ),
                **operation(
                    "delete",
                    "/backups/{file_name}",
                    "200",
                    None,
                    [path_param("file_name")],
                ),
            },
            {
                "schemas": {
                    "AllBackups": {
                        "type": "object",
                        "properties": {
                            "imports": {
                                "type": "array",
                                "items": component_ref("BackupFile"),
                            },
                            "templates": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                    },
                    "BackupFile": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "date": {"type": "string"},
                            "size": {"type": "string"},
                        },
                        "required": ["name"],
                    },
                }
            },
            id="subresource-in-array-items",
        ),
        # `group_slug` finds no `Group`, but `GroupSummary` starts with `Group` and has a `slug` field
        pytest.param(
            {
                **operation(
                    "get",
                    "/groups/self",
                    "200",
                    component_ref("GroupSummary"),
                ),
                **operation(
                    "get",
                    "/explore/groups/{group_slug}/recipes",
                    "200",
                    component_ref("RecipeList"),
                    [path_param("group_slug")],
                ),
            },
            {
                "schemas": {
                    "GroupSummary": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "slug": {"type": "string"},
                        },
                        "required": ["id", "slug"],
                    },
                    "RecipeList": {
                        "type": "object",
                        "properties": {
                            "items": {"type": "array", "items": {"type": "object"}},
                        },
                    },
                }
            },
            id="prefix-matching-group-slug",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "customer_id": {"type": "string"},
                            "total": {"type": "number"},
                        },
                        "required": ["id", "customer_id"],
                    },
                    "Customer": SCHEMA_WITH_ID,
                }
            },
            id="foreign-key-field-linking",
        ),
        pytest.param(
            {
                **operation("get", "/bookings/{id}", "200", component_ref("Booking"), [path_param("id")]),
                **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id")]),
                **operation("get", "/events/{id}", "200", component_ref("Event"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Booking": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "customer_id": {"type": "string"},
                            "event_id": {"type": "string"},
                        },
                        "required": ["id"],
                    },
                    "Customer": SCHEMA_WITH_ID,
                    "Event": SCHEMA_WITH_ID,
                }
            },
            id="multiple-foreign-key-fields",
        ),
        pytest.param(
            {
                **operation("get", "/events/{id}", "200", component_ref("Event"), [path_param("id")]),
                **operation("get", "/sites/{id}", "200", component_ref("Site"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Event": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "site_ids": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["id"],
                    },
                    "Site": SCHEMA_WITH_ID,
                }
            },
            id="array-foreign-key-field",
        ),
        pytest.param(
            {
                **operation("get", "/sessions/{id}", "200", component_ref("Session"), [path_param("id")]),
                **operation("get", "/users/{id}", "200", component_ref("User"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Session": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "user_uuid": {"type": "string"},
                        },
                        "required": ["id"],
                    },
                    "User": SCHEMA_WITH_ID,
                }
            },
            id="foreign-key-uuid-no-match-to-id-consumer",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation(
                    "get", "/shipping-addresses/{id}", "200", component_ref("ShippingAddress"), [path_param("id")]
                ),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "shipping_address_id": {"type": "string"},
                        },
                        "required": ["id"],
                    },
                    "ShippingAddress": SCHEMA_WITH_ID,
                }
            },
            id="foreign-key-multi-word-snake-case",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "total": {"type": "number"},
                            "customer": component_ref("Customer"),
                        },
                        "required": ["id"],
                    },
                    "Customer": SCHEMA_WITH_ID,
                }
            },
            id="embedded-resource-linking",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "shipping": {
                                "type": "object",
                                "properties": {
                                    "warehouse_id": {"type": "string"},
                                    "tracking": {"type": "string"},
                                },
                            },
                        },
                        "required": ["id"],
                    },
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="nested-fk-field-linking",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/products/{id}", "200", component_ref("Product"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "line_items": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "product_id": {"type": "string"},
                                        "quantity": {"type": "integer"},
                                    },
                                },
                            },
                        },
                        "required": ["id"],
                    },
                    "Product": SCHEMA_WITH_ID,
                }
            },
            id="array-nested-fk-field-linking",
        ),
        pytest.param(
            {
                **operation("get", "/warehouses", "200", {"type": "array", "items": component_ref("Warehouse")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "total": {"type": "number"},
                                            "shipping": {
                                                "type": "object",
                                                "properties": {
                                                    "warehouse_id": {"type": "string"},
                                                    "address": {"type": "string"},
                                                },
                                                "required": ["warehouse_id"],
                                            },
                                        },
                                        "required": ["shipping"],
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="requestbody-nested-fk-field",
        ),
        pytest.param(
            {
                **operation("get", "/products", "200", {"type": "array", "items": component_ref("Product")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "total": {"type": "number"},
                                            "items": {
                                                "type": "array",
                                                "items": {
                                                    "type": "object",
                                                    "properties": {
                                                        "product_id": {"type": "string"},
                                                        "quantity": {"type": "integer"},
                                                    },
                                                    "required": ["product_id"],
                                                },
                                            },
                                        },
                                        "required": ["items"],
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Product": SCHEMA_WITH_ID,
                }
            },
            id="requestbody-array-nested-fk-field",
        ),
        pytest.param(
            {
                **operation("get", "/warehouses", "200", {"type": "array", "items": component_ref("Warehouse")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "warehouse_id": {"type": "string"},
                                            "config": True,
                                        },
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="requestbody-property-boolean-schema",
        ),
        pytest.param(
            {
                **operation("get", "/warehouses", "200", {"type": "array", "items": component_ref("Warehouse")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "shipping": {
                                                "type": "object",
                                                "properties": {
                                                    "warehouse_id": {"type": "string"},
                                                    "metadata": True,
                                                },
                                            },
                                        },
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="requestbody-nested-property-boolean-schema",
        ),
        pytest.param(
            {
                **operation("get", "/warehouses", "200", {"type": "array", "items": component_ref("Warehouse")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "fulfillment": {
                                                "type": "object",
                                                "properties": {
                                                    "shipping": {
                                                        "type": "object",
                                                        "properties": {
                                                            "warehouse_id": {"type": "string"},
                                                        },
                                                    },
                                                },
                                            },
                                        },
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="requestbody-deeply-nested-fk-field",
        ),
        pytest.param(
            {
                **operation("get", "/products", "200", {"type": "array", "items": component_ref("Product")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "items": {
                                                "type": "array",
                                                "items": {
                                                    "type": "object",
                                                    "properties": {
                                                        "product_id": {"type": "string"},
                                                        "metadata": True,
                                                    },
                                                },
                                            },
                                        },
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Product": SCHEMA_WITH_ID,
                }
            },
            id="requestbody-array-item-boolean-schema",
        ),
        pytest.param(
            {
                **operation("get", "/warehouses", "200", {"type": "array", "items": component_ref("Warehouse")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "level1": {
                                                "type": "object",
                                                "properties": {
                                                    "level2": {
                                                        "type": "object",
                                                        "properties": {
                                                            "level3": {
                                                                "type": "object",
                                                                "properties": {
                                                                    "level4": {
                                                                        "type": "object",
                                                                        "properties": {
                                                                            "level5": {
                                                                                "type": "object",
                                                                                "properties": {
                                                                                    "level6": {
                                                                                        "type": "object",
                                                                                        "properties": {
                                                                                            "level7": {
                                                                                                "type": "object",
                                                                                                "properties": {
                                                                                                    "level8": {
                                                                                                        "type": "object",
                                                                                                        "properties": {
                                                                                                            "level9": {
                                                                                                                "type": "object",
                                                                                                                "properties": {
                                                                                                                    "level10": {
                                                                                                                        "type": "object",
                                                                                                                        "properties": {
                                                                                                                            "warehouse_id": {
                                                                                                                                "type": "string"
                                                                                                                            },
                                                                                                                        },
                                                                                                                    },
                                                                                                                },
                                                                                                            },
                                                                                                        },
                                                                                                    },
                                                                                                },
                                                                                            },
                                                                                        },
                                                                                    },
                                                                                },
                                                                            },
                                                                        },
                                                                    },
                                                                },
                                                            },
                                                        },
                                                    },
                                                },
                                            },
                                        },
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="requestbody-max-depth-exceeded",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                # No /customers endpoint
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "customer_id": {"type": "string"},
                        },
                        "required": ["id"],
                    },
                }
            },
            id="fk-field-to-nonexistent-resource",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                # No /warehouses endpoint
            },
            {
                "schemas": {
                    "Order": ORDER_WITH_NESTED_WAREHOUSE,
                }
            },
            id="nested-fk-to-nonexistent-resource",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                # Both consumers expect `id`, so both links are named "GetCustomer"
                **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id")]),
                **operation(
                    "get", "/customers/{customerId}", "200", component_ref("Customer"), [path_param("customerId")]
                ),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "customer_id": {"type": "string"},
                        },
                        "required": ["id"],
                    },
                    "Customer": SCHEMA_WITH_ID,
                }
            },
            id="fk-duplicate-link-names",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "shipping": component_ref("ShippingDetails"),
                        },
                        "required": ["id"],
                    },
                    "ShippingDetails": {
                        "type": "object",
                        "properties": {
                            "warehouse_id": {"type": "string"},
                            "tracking": {"type": "string"},
                        },
                    },
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="nested-fk-with-ref-resolution",
        ),
        pytest.param(
            {
                **operation("get", "/orders", "200", {"type": "array", "items": component_ref("Order")}),
                **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": ORDER_WITH_NESTED_WAREHOUSE,
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="nested-fk-many-cardinality",
        ),
        pytest.param(
            {
                **operation("get", "/events/{id}", "200", component_ref("Event"), [path_param("id")]),
                **operation("get", "/sites/{id}", "200", component_ref("Site"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Event": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "location": {
                                "type": "object",
                                "properties": {
                                    "site_ids": {"type": "array", "items": {"type": "string"}},
                                },
                            },
                        },
                        "required": ["id"],
                    },
                    "Site": SCHEMA_WITH_ID,
                }
            },
            id="nested-fk-array-field",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation_with_body(
                    "post",
                    "/invoices",
                    "201",
                    {"type": "object", "properties": {"customer_id": {"type": "string"}}, "required": ["customer_id"]},
                    SCHEMA_WITH_ID,
                    operation_id="createInvoice",
                ),
                **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "customer_id": {"type": "string"},
                        },
                        "required": ["id"],
                    },
                    "Customer": SCHEMA_WITH_ID,
                }
            },
            id="fk-skip-body-parameter-consumer",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "shipping": {
                                "type": "object",
                                "properties": {
                                    "warehouse_id": {"type": "string"},
                                },
                            },
                            "billing": {
                                "type": "object",
                                "properties": {
                                    "warehouse_id": {"type": "string"},
                                },
                            },
                        },
                        "required": ["id"],
                    },
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="nested-fk-duplicate-link-names",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "shipping": {
                                "type": "object",
                                "properties": {
                                    "warehouse_uuid": {"type": "string"},
                                },
                            },
                        },
                        "required": ["id"],
                    },
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="nested-fk-mismatched-target-field",
        ),
        # GET /users/{user_id}/posts/{id} returns a Post whose `user_id` points back at its own path parameter
        pytest.param(
            {
                **operation(
                    "get",
                    "/users/{user_id}/posts/{id}",
                    "200",
                    component_ref("Post"),
                    [path_param("user_id"), path_param("id")],
                ),
                **operation("post", "/users", "201", component_ref("User")),
            },
            {
                "schemas": {
                    "User": SCHEMA_WITH_ID,
                    "Post": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "content": {"type": "string"},
                            "mentioned": {
                                "type": "object",
                                "properties": {
                                    "user_id": {"type": "string"},
                                },
                            },
                        },
                        "required": ["id"],
                    },
                }
            },
            id="nested-fk-self-reference",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation_with_body(
                    "post",
                    "/shipments",
                    "201",
                    {
                        "type": "object",
                        "properties": {"warehouse_id": {"type": "string"}},
                        "required": ["warehouse_id"],
                    },
                    SCHEMA_WITH_ID,
                    operation_id="createShipment",
                ),
                **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": ORDER_WITH_NESTED_WAREHOUSE,
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="nested-fk-skip-body-consumer",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id")]),
                **operation(
                    "get", "/warehouses/{warehouseId}", "200", component_ref("Warehouse"), [path_param("warehouseId")]
                ),
            },
            {
                "schemas": {
                    "Order": ORDER_WITH_NESTED_WAREHOUSE,
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="nested-fk-duplicate-consumers",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "metadata": True,
                            "config": True,
                        },
                        "required": ["id"],
                    },
                }
            },
            id="response-schema-boolean-properties",
        ),
        pytest.param(
            {
                **operation("get", "/warehouses", "200", {"type": "array", "items": component_ref("Warehouse")}),
                **operation("get", "/carriers", "200", {"type": "array", "items": component_ref("Carrier")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "shipping": {
                                                "type": "object",
                                                "properties": {
                                                    "warehouse_id": {"type": "string"},
                                                    "carrier_id": {"type": "string"},
                                                },
                                                "required": ["warehouse_id", "carrier_id"],
                                            },
                                        },
                                        "required": ["shipping"],
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Warehouse": SCHEMA_WITH_ID,
                    "Carrier": SCHEMA_WITH_ID,
                }
            },
            id="requestbody-multiple-fk-fields-merge",
        ),
        pytest.param(
            {
                **operation("get", "/products", "200", {"type": "array", "items": component_ref("Product")}),
                **operation("get", "/suppliers", "200", {"type": "array", "items": component_ref("Supplier")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "items": {
                                                "type": "array",
                                                "items": {
                                                    "type": "object",
                                                    "properties": {
                                                        "product_id": {"type": "string"},
                                                        "supplier_id": {"type": "string"},
                                                    },
                                                    "required": ["product_id", "supplier_id"],
                                                },
                                            },
                                        },
                                        "required": ["items"],
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Product": SCHEMA_WITH_ID,
                    "Supplier": SCHEMA_WITH_ID,
                }
            },
            id="requestbody-array-multiple-fk-fields-merge",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "shipping": component_ref("Shipping"),
                        },
                        "required": ["id"],
                    },
                    "Shipping": {
                        "type": "object",
                        "properties": {
                            "location": component_ref("Location"),
                        },
                    },
                    "Location": {
                        "type": "object",
                        "properties": {
                            "warehouse_id": {"type": "string"},
                            "address": {"type": "string"},
                        },
                    },
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="nested-refs-extract-fk-fields",
        ),
        pytest.param(
            {
                **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
                **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id")]),
            },
            {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "l1": {
                                "type": "object",
                                "properties": {
                                    "l2": {
                                        "type": "object",
                                        "properties": {
                                            "l3": {
                                                "type": "object",
                                                "properties": {
                                                    "l4": {
                                                        "type": "object",
                                                        "properties": {
                                                            "l5": {
                                                                "type": "object",
                                                                "properties": {
                                                                    "l6": {
                                                                        "type": "object",
                                                                        "properties": {
                                                                            "warehouse_id": {"type": "string"},
                                                                        },
                                                                    },
                                                                },
                                                            },
                                                        },
                                                    },
                                                },
                                            },
                                        },
                                    },
                                },
                            },
                        },
                        "required": ["id"],
                    },
                    "Warehouse": SCHEMA_WITH_ID,
                }
            },
            id="nested-fk-max-depth-response",
        ),
        # `account_id` and `account_uuid` both name the `Account` resource
        pytest.param(
            {
                **operation("get", "/accounts", "200", {"type": "array", "items": component_ref("Account")}),
                "/transfers": {
                    "post": {
                        "operationId": "createTransfer",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "account_id": {"type": "string"},
                                            "account_uuid": {"type": "string"},
                                            "amount": {"type": "number"},
                                        },
                                        "required": ["account_id", "account_uuid"],
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Account": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "uuid": {"type": "string"},
                        },
                        "required": ["id", "uuid"],
                    },
                }
            },
            id="requestbody-same-resource-multiple-fk-fields",
        ),
        pytest.param(
            {
                **operation("get", "/accounts", "200", {"type": "array", "items": component_ref("Account")}),
                "/payments": {
                    "post": {
                        "operationId": "createPayment",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "transfer": {
                                                "type": "object",
                                                "properties": {
                                                    "account_id": {"type": "string"},
                                                    "account_uuid": {"type": "string"},
                                                },
                                                "required": ["account_id", "account_uuid"],
                                            },
                                        },
                                        "required": ["transfer"],
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Account": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "uuid": {"type": "string"},
                        },
                        "required": ["id", "uuid"],
                    },
                }
            },
            id="requestbody-nested-same-resource-merge",
        ),
        pytest.param(
            {
                **operation("get", "/products", "200", {"type": "array", "items": component_ref("Product")}),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "items": {
                                                "type": "array",
                                                "items": {
                                                    "type": "object",
                                                    "properties": {
                                                        "product_id": {"type": "string"},
                                                        "product_uuid": {"type": "string"},
                                                    },
                                                    "required": ["product_id", "product_uuid"],
                                                },
                                            },
                                        },
                                        "required": ["items"],
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Product": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "uuid": {"type": "string"},
                        },
                        "required": ["id", "uuid"],
                    },
                }
            },
            id="requestbody-array-same-resource-list-merge",
        ),
        pytest.param(
            {
                **operation("get", "/users", "200", component_ref("User")),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/OrderInput"}}},
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "User": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}},
                    },
                    "OrderInput": {
                        "type": "object",
                        "properties": {
                            "user_id": {"type": "string"},
                        },
                    },
                }
            },
            id="requestbody-schema-ref",
        ),
        pytest.param(
            {
                **operation("get", "/products", "200", component_ref("Product")),
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "array",
                                        "items": {"$ref": "#/components/schemas/Product"},
                                        "properties": {
                                            "product_id": {"type": "string"},
                                        },
                                    }
                                }
                            },
                            "required": True,
                        },
                        "responses": {"201": {"description": "Created"}},
                    }
                },
            },
            {
                "schemas": {
                    "Product": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}},
                    },
                }
            },
            id="requestbody-array-and-property-same-resource",
        ),
        pytest.param(
            {
                "/v1/users": {
                    "post": {
                        "operationId": "createUser",
                        "responses": {
                            "201": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {"id": {"type": "string"}},
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/v2/users/{id}": {
                    "get": {
                        "operationId": "getUser",
                        "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "OK"}},
                    }
                },
            },
            None,
            id="cross-version-prefix-linking",
        ),
        pytest.param(
            {
                "/children/groups": {
                    "get": {
                        "operationId": "listChildrenGroups",
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {"id": {"type": "integer"}},
                                            },
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/smallgroups/groups": {
                    "get": {
                        "operationId": "listSmallGroups",
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {"id": {"type": "integer"}},
                                            },
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/smallgroups/groups/{id}": {
                    "get": {
                        "operationId": "getSmallGroup",
                        "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                        "responses": {"200": {"description": "OK"}},
                    }
                },
            },
            None,
            id="cross-namespace-collision-bare-id",
        ),
        pytest.param(
            {
                "/products/{productName}": {
                    "post": {
                        "operationId": "createProduct",
                        "parameters": [
                            {
                                "name": "productName",
                                "in": "path",
                                "required": True,
                                "schema": {"type": "string"},
                            }
                        ],
                        "responses": {"201": {"description": "Created"}},
                    },
                },
                "/products/{productName}/features/{featureName}": {
                    "delete": {
                        "operationId": "deleteFeature",
                        "parameters": [
                            {
                                "name": "productName",
                                "in": "path",
                                "required": True,
                                "schema": {"type": "string"},
                            },
                            {
                                "name": "featureName",
                                "in": "path",
                                "required": True,
                                "schema": {"type": "string"},
                            },
                        ],
                        "responses": {"204": {"description": "Deleted"}},
                    },
                },
            },
            None,
            id="post-creates-resource-keyed-by-path-param",
        ),
        pytest.param(
            {
                "/products": {
                    "get": {
                        "operationId": "listProducts",
                        "responses": {
                            "200": {
                                "description": "OK",
                                "content": {
                                    "application/json": {"schema": {"type": "array", "items": {"type": "string"}}}
                                },
                            }
                        },
                    },
                },
                "/products/{productName}/features/{featureName}": {
                    "delete": {
                        "operationId": "deleteFeature",
                        "parameters": [
                            {
                                "name": "productName",
                                "in": "path",
                                "required": True,
                                "schema": {"type": "string"},
                            },
                            {
                                "name": "featureName",
                                "in": "path",
                                "required": True,
                                "schema": {"type": "string"},
                            },
                        ],
                        "responses": {"204": {"description": "Deleted"}},
                    },
                },
            },
            None,
            id="primitive-array-collection-as-identifier-list",
        ),
        pytest.param(
            {
                "/products": {
                    "post": {
                        "operationId": "createProduct",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["productName"],
                                        "properties": {"productName": {"type": "string"}},
                                    }
                                }
                            },
                        },
                        "responses": {"201": {"description": "Created"}},
                    },
                },
                "/products/{productName}": {
                    "get": {
                        "operationId": "getProduct",
                        "parameters": [
                            {
                                "name": "productName",
                                "in": "path",
                                "required": True,
                                "schema": {"type": "string"},
                            }
                        ],
                        "responses": {"200": {"description": "OK"}},
                    },
                },
            },
            None,
            id="body-field-name-suffix-on-collection-path",
        ),
        pytest.param(
            {
                **operation(
                    "get",
                    "/warehouses",
                    "200",
                    {
                        "type": "object",
                        "properties": {"items": {"type": "array", "items": component_ref("WarehouseItem")}},
                    },
                ),
                **operation(
                    "get",
                    "/warehouses/{warehouse}/shelves",
                    "200",
                    {"type": "array", "items": {"type": "object"}},
                    [path_param("warehouse")],
                ),
            },
            {
                "schemas": {
                    "WarehouseItem": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    }
                }
            },
            id="listed-identifier-on-nested-operation",
        ),
        pytest.param(
            {
                **operation("post", "/warehouses", "201", component_ref("Warehouse")),
                **operation_with_body(
                    "post",
                    "/orders",
                    "201",
                    {
                        "type": "object",
                        "properties": {
                            "shipping": {**component_ref("Address"), "description": "Shipping address"},
                            "billing": {**component_ref("Address"), "description": "Billing address"},
                        },
                    },
                ),
            },
            {
                "schemas": {
                    "Warehouse": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}},
                        "required": ["id"],
                    },
                    "Address": {
                        "type": "object",
                        "properties": {"warehouse_id": {"type": "integer"}},
                    },
                }
            },
            id="nested-fk-shared-component",
        ),
        pytest.param(
            operation("get", "/cycle-roots", "200", component_ref("CycleRoot")),
            {
                "schemas": {
                    "A": {
                        "type": "object",
                        "properties": {"a": {"type": "string"}},
                        "allOf": [component_ref("B")],
                    },
                    "B": {
                        "type": "object",
                        "properties": {"b": {"type": "string"}},
                        "allOf": [component_ref("A")],
                    },
                    "CycleRoot": {
                        "type": "object",
                        "properties": {"root": {"type": "string"}},
                        "allOf": [component_ref("A"), component_ref("B")],
                    },
                }
            },
            id="all-of-inheritance-cycle",
        ),
        pytest.param(
            operation("get", "/combined", "200", component_ref("Combined")),
            {
                "schemas": {
                    "Base": {
                        "type": "object",
                        "properties": {"base": {"type": "string"}},
                    },
                    "Combined": {
                        "type": "object",
                        "properties": {"combined": {"type": "string"}},
                        "allOf": [
                            {
                                "type": "object",
                                "properties": {"left": {"type": "string"}},
                                "allOf": [component_ref("Base")],
                            },
                            {
                                "type": "object",
                                "properties": {"right": {"type": "string"}},
                                "allOf": [component_ref("Base")],
                            },
                        ],
                    },
                }
            },
            id="all-of-shared-base",
        ),
    ],
)
def test_dependency_graph(request, ctx, paths, components, snapshot_json):
    kwargs = {}
    if components is not None:
        kwargs["components"] = components
    schema, graph = analyze_dependencies(ctx, paths, **kwargs)

    graph.assert_no_incorrect_field_mappings(request.node.callspec.id, KNOWN_INCORRECT_FIELD_MAPPINGS)
    assert graph.serialize() == snapshot_json

    data = list(graph.iter_links())
    for response_links in data:
        source = schema.find_operation_by_reference(response_links.producer_operation_ref)
        assert response_links.status_code in source.responses.status_codes
        for link in response_links.links.values():
            _ = schema.find_operation_by_reference(link.operation_ref)

    assert [[entry.status_code, entry.producer_operation_ref, entry.to_openapi()] for entry in data] == snapshot_json

    assert (
        sorted((d.resource_name, d.operation, d.status_code, d.pointer) for d in schema.analysis.resource_descriptors)
        == snapshot_json
    )


def test_reference_to_boolean_response_schema(ctx):
    schema = ctx.openapi.load_schema(
        {
            **operation("post", "/items", "201", component_ref("Any")),
            **operation("get", "/items/{id}", "200", parameters=[path_param("id")]),
        },
        version="3.1.0",
        components={"schemas": {"Any": True}},
    )

    schema.as_state_machine()

    assert schema.raw_schema["paths"]["/items"]["post"]["responses"]["201"] == ctx.openapi.response(
        component_ref("Any"), description="Text"
    )


def test_all_of_response_with_boolean_schema_properties_keeps_fields_and_link(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", "/items", "201", component_ref("Item")),
            **operation("get", "/items/{id}", "200", parameters=[path_param("id")]),
        },
        version="3.1.0",
        components={
            "schemas": {
                "Base": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
                "Item": {
                    "allOf": [
                        component_ref("Base"),
                        {
                            "type": "object",
                            "properties": {"extra": component_ref("Any"), "never": component_ref("Never")},
                        },
                    ]
                },
                "Any": True,
                "Never": False,
            }
        },
    )
    assert graph.resources["Item"].fields == ["extra", "id", "never"]
    assert inferred_links(graph) == [
        [
            "#/paths/~1items/post",
            "201",
            {
                "operationRef": "#/paths/~1items~1{id}/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.id": "$response.body#/id"},
            },
        ]
    ]


@pytest.mark.parametrize(
    "order",
    [
        {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "customer": {
                    "$id": "https://example.com/customer",
                    "$defs": {"C": {"type": "object", "properties": {"id": {"type": "string"}}}},
                    "$ref": "#/$defs/C",
                },
            },
        },
        {
            "$id": "https://example.com/order",
            "$defs": {"Base": {"type": "object", "properties": {"id": {"type": "string"}}}},
            "allOf": [{"$ref": "#/$defs/Base"}, {"type": "object", "properties": {"customer": {"type": "string"}}}],
        },
    ],
    ids=["property", "all-of"],
)
def test_resource_naming_its_own_document_keeps_fields_and_link(ctx, order):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", "/orders", "201", component_ref("Order")),
            **operation("get", "/orders/{orderId}", "200", component_ref("Order"), parameters=[path_param("orderId")]),
        },
        version="3.1.0",
        components={"schemas": {"Order": order}},
    )
    assert graph.resources["Order"].fields == ["customer", "id"]
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/post",
            "201",
            {
                "operationRef": "#/paths/~1orders~1{orderId}/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.orderId": "$response.body#/id"},
            },
        ]
    ]


ORDERS_IN_OWN_DOCUMENT = {
    "$id": "https://example.com/orders",
    "$defs": {"Order": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    "type": "array",
    "items": {"$ref": "#/$defs/Order"},
}


def orders_page(orders):
    return {"type": "object", "properties": {"data": orders, "total": {"type": "integer"}}}


@pytest.mark.parametrize(
    ("orders", "pointer"),
    [
        (ORDERS_IN_OWN_DOCUMENT, "/*/id"),
        (component_ref("OrderList"), "/*/id"),
        ({"allOf": [ORDERS_IN_OWN_DOCUMENT]}, "/*/id"),
        ({"allOf": [component_ref("OrderList")]}, "/*/id"),
        ({"oneOf": [ORDERS_IN_OWN_DOCUMENT, {"type": "null"}]}, "/*/id"),
        ({"oneOf": [{"type": "array", "items": component_ref("Order")}, {"type": "null"}]}, "/*/id"),
        ({"anyOf": [ORDERS_IN_OWN_DOCUMENT]}, "/*/id"),
        ({"anyOf": [{"type": "array", "items": component_ref("Order")}]}, "/*/id"),
        ({"type": "array", "items": component_ref("Order")}, "/*/id"),
        (orders_page(ORDERS_IN_OWN_DOCUMENT), "/data/*/id"),
        (orders_page(component_ref("OrderList")), "/data/*/id"),
        (orders_page({"type": "array", "items": component_ref("Order")}), "/data/*/id"),
    ],
    ids=[
        "inline",
        "ref",
        "all-of",
        "all-of-ref",
        "one-of",
        "one-of-components",
        "any-of",
        "any-of-components",
        "components",
        "paginated-inline",
        "paginated-ref",
        "paginated-components",
    ],
)
def test_list_items_defined_in_their_own_document_link_to_read(ctx, orders, pointer):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("get", "/orders", "200", orders),
            **operation("get", "/orders/{orderId}", "200", component_ref("Order"), parameters=[path_param("orderId")]),
        },
        version="3.1.0",
        components={
            "schemas": {
                "Order": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
                "OrderList": ORDERS_IN_OWN_DOCUMENT,
            }
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/get",
            "200",
            {
                "operationRef": "#/paths/~1orders~1{orderId}/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.orderId": f"$response.body#{pointer}"},
            },
        ]
    ]


ORDER_IN_OTHER_FILE = ref("common.json#/components/schemas/Order")


def read_order_link(pointer):
    return {
        "operationRef": "#/paths/~1orders~1{orderId}/get",
        "x-schemathesis": {"is_inferred": True},
        "parameters": {"path.orderId": f"$response.body#{pointer}"},
    }


@pytest.mark.parametrize(
    ("method", "status", "response_schema", "pointer"),
    [
        ("post", "201", ORDER_IN_OTHER_FILE, "/id"),
        (
            "post",
            "201",
            {"type": "object", "properties": {"data": ORDER_IN_OTHER_FILE, "meta": {"type": "object"}}},
            "/data/id",
        ),
        ("post", "201", {"type": "object", "properties": {"order": ORDER_IN_OTHER_FILE}}, "/order/id"),
        ("get", "200", {"type": "array", "items": ORDER_IN_OTHER_FILE}, "/*/id"),
        (
            "get",
            "200",
            {
                "type": "object",
                "properties": {"data": {"type": "array", "items": ORDER_IN_OTHER_FILE}, "total": {"type": "integer"}},
            },
            "/data/*/id",
        ),
        (
            "get",
            "200",
            {
                "type": "object",
                "properties": {"items": ref("common.json#/components/schemas/Orders"), "count": {"type": "integer"}},
            },
            "/items/*/id",
        ),
        (
            "get",
            "200",
            {
                "type": "object",
                "properties": {
                    "_embedded": {
                        "type": "object",
                        "properties": {"orders": {"type": "array", "items": ORDER_IN_OTHER_FILE}},
                    },
                    "_links": {"type": "object"},
                },
            },
            "/_embedded/orders/*/id",
        ),
    ],
    ids=["direct", "envelope", "external-tag", "array", "pagination", "pagination-referenced-list", "hal"],
)
def test_resource_in_other_file_referring_to_sibling_definition(ctx, method, status, response_schema, pointer):
    ctx.makefile(
        {
            "components": {
                "schemas": {
                    "Order": {
                        "allOf": [
                            component_ref("OrderBase"),
                            {"type": "object", "properties": {"total": {"type": "integer"}}},
                        ]
                    },
                    "OrderBase": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
                    "Orders": {"type": "array", "items": component_ref("Order")},
                }
            }
        },
        filename="common",
    )
    root = ctx.openapi.write_schema(
        {
            **operation(method, "/orders", status, response_schema),
            **operation("get", "/orders/{orderId}", "200", ORDER_IN_OTHER_FILE, parameters=[path_param("orderId")]),
        }
    )
    assert inferred_links(analyze(schemathesis.openapi.from_path(str(root)))) == [
        [f"#/paths/~1orders/{method}", status, read_order_link(pointer)]
    ]


ADDRESS = {"type": "object", "properties": {"street": {"type": "string"}}}


@pytest.mark.parametrize(
    ("address", "common_schemas", "root_schemas"),
    [
        (component_ref("Address"), {"Address": ADDRESS}, {}),
        (
            ref("schema.json#/components/schemas/Addresses"),
            {},
            {"Addresses": {"type": "array", "items": component_ref("Address")}, "Address": ADDRESS},
        ),
    ],
    ids=["object", "array"],
)
def test_nested_field_in_other_file_referring_to_sibling_definition(ctx, address, common_schemas, root_schemas):
    customer = {"type": "object", "properties": {"address": address}}
    ctx.makefile({"components": {"schemas": {"Customer": customer, **common_schemas}}}, filename="common")
    order = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "customer": ref("common.json#/components/schemas/Customer")},
    }
    root = ctx.openapi.write_schema(
        {
            **operation("post", "/orders", "201", component_ref("Order")),
            **operation("get", "/orders/{orderId}", "200", component_ref("Order"), parameters=[path_param("orderId")]),
        },
        components={"schemas": {"Order": order, **root_schemas}},
    )
    assert inferred_links(analyze(schemathesis.openapi.from_path(str(root)))) == [
        ["#/paths/~1orders/post", "201", read_order_link("/id")]
    ]


@pytest.mark.parametrize("common_base", ["Base", "Core"], ids=["same-reference-text", "other-reference-text"])
def test_inherited_fields_through_other_file_reusing_reference_text(ctx, common_base):
    ctx.makefile(
        {
            "components": {
                "schemas": {
                    "Entity": {"allOf": [component_ref(common_base)]},
                    common_base: {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
                }
            }
        },
        filename="common",
    )
    order = {"allOf": [component_ref("Base"), {"type": "object", "properties": {"total": {"type": "integer"}}}]}
    root = ctx.openapi.write_schema(
        {
            "/orders": {
                "post": response("201", component_ref("Order")),
                "get": response("200", {"type": "array", "items": component_ref("Order")}),
            },
            **operation("get", "/orders/{orderId}", "200", component_ref("Order"), parameters=[path_param("orderId")]),
        },
        components={"schemas": {"Order": order, "Base": {"allOf": [ref("common.json#/components/schemas/Entity")]}}},
    )
    assert inferred_links(analyze(schemathesis.openapi.from_path(str(root)))) == [
        ["#/paths/~1orders/post", "201", read_order_link("/id")],
        ["#/paths/~1orders/get", "200", read_order_link("/*/id")],
    ]


def test_same_reference_text_in_another_file_names_a_different_schema(ctx):
    base = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    order_list = {
        "allOf": [{"type": "object", "properties": {"data": {"type": "array", "items": component_ref("Base")}}}]
    }
    ctx.makefile(
        {
            "components": {
                "responses": {"Listed": response("200", component_ref("Order"))["responses"]["200"]},
                "schemas": {"Order": order_list, "Base": base},
            }
        },
        filename="common",
    )
    root = ctx.openapi.write_schema(
        {
            "/archive": {"get": {"responses": {"200": ref("common.json#/components/responses/Listed")}}},
            **operation("post", "/orders", "201", component_ref("Order")),
            **operation("get", "/orders/{orderId}", "200", component_ref("Order"), parameters=[path_param("orderId")]),
        },
        components={"schemas": {"Order": {"allOf": [component_ref("Base"), {"type": "object"}]}, "Base": base}},
    )
    assert inferred_links(analyze(schemathesis.openapi.from_path(str(root)))) == [
        [
            "#/paths/~1orders/post",
            "201",
            {
                "operationRef": "#/paths/~1orders~1{orderId}/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.orderId": "$response.body#/id"},
            },
        ]
    ]


@pytest.mark.parametrize(
    "media_type",
    [{"schema": ORDER_IN_OTHER_FILE}, ref("common.json#/components/mediaTypes/Order")],
    ids=["schema-in-other-file", "media-type-in-other-file"],
)
def test_media_type_in_other_file_referring_to_sibling_definition(ctx, media_type):
    ctx.makefile(
        {
            "components": {
                "mediaTypes": {"Order": {"schema": component_ref("Order")}},
                "schemas": {"Order": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
            }
        },
        filename="common",
    )
    content = {"application/json": media_type}
    root = ctx.openapi.write_schema(
        {
            "/orders": {"post": {"responses": {"201": {"description": "Created", "content": content}}}},
            "/orders/{orderId}": {
                "get": {
                    "parameters": [path_param("orderId")],
                    "responses": {"200": {"description": "OK", "content": content}},
                }
            },
        },
        version="3.2.0",
    )
    assert inferred_links(analyze(schemathesis.openapi.from_path(str(root)))) == [
        ["#/paths/~1orders/post", "201", read_order_link("/id")]
    ]


def listed_in_operation(collection, keyword):
    return ref(
        f"#/paths/~1{collection}/get/responses/200/content/application~1json/schema/properties/{collection}/{keyword}"
    )


def read_purchase_link(method, pointer):
    return {
        "operationRef": f"#/paths/~1orders~1{{purchase_id}}/{method}",
        "x-schemathesis": {"is_inferred": True},
        "parameters": {"path.purchase_id": f"$response.body#{pointer}"},
    }


def warehouses_and_orders(listing, listed):
    paths = {
        f"/{collection}": {
            "get": response("200", {"type": "object", "properties": {collection: listing(collection)}}),
            "post": response("201", {"type": "object", "properties": {item: listed(collection)}}),
        }
        for collection, item in (("warehouses", "warehouse"), ("orders", "order"))
    }
    paths["/orders/{purchase_id}"] = {
        "get": {
            **response("200", {"type": "object", "properties": {"order": listed("orders")}}),
            "parameters": [path_param("purchase_id", "integer")],
        }
    }
    return paths


def collection_item(collection):
    field = {"warehouses": "city", "orders": "total"}[collection]
    return {"type": "object", "properties": {"id": {"type": "integer"}, field: {"type": "string"}}}


LIST_TO_PURCHASE = ["#/paths/~1orders/get", "200", read_purchase_link("get", "/orders/*/id")]
CREATE_TO_PURCHASE = ["#/paths/~1orders/post", "201", read_purchase_link("get", "/order/id")]


@pytest.mark.parametrize(
    ("keyword", "listing"),
    [
        ("items", lambda item: {"type": "array", "items": item}),
        ("additionalProperties", lambda item: {"type": "object", "additionalProperties": item}),
        ("items/allOf/0", lambda item: {"type": "array", "items": {"allOf": [item]}}),
        ("prefixItems/0", lambda item: {"type": "array", "prefixItems": [item]}),
    ],
    ids=["items", "map-values", "all-of-branch", "prefix-items"],
)
def test_references_to_items_of_different_collections_name_different_resources(ctx, keyword, listing):
    paths = warehouses_and_orders(
        lambda collection: listing(collection_item(collection)),
        lambda collection: listed_in_operation(collection, keyword),
    )
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0")
    assert inferred_links(graph) == [CREATE_TO_PURCHASE]


@pytest.mark.parametrize(
    "location",
    ["#/components/schemas/Purchase", "#/paths/~1catalog/get/responses/200/content/application~1json/schema"],
    ids=["component", "operation"],
)
@pytest.mark.parametrize(
    ("keyword", "shape"),
    [("oneOf", {}), ("anyOf", {}), ("allOf", {}), ("prefixItems", {"type": "array"})],
    ids=["one-of", "any-of", "all-of", "prefix-items"],
)
def test_references_to_sibling_subschemas_name_different_resources(ctx, location, keyword, shape):
    positions = {"orders": 0, "warehouses": 1}

    def sibling(collection):
        return ref(f"{location}/{keyword}/{positions[collection]}")

    paths = warehouses_and_orders(lambda collection: {"type": "array", "items": sibling(collection)}, sibling)
    purchase = {**shape, keyword: [collection_item("orders"), collection_item("warehouses")]}
    paths["/catalog"] = {"get": response("200", purchase)}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Purchase": purchase}}, version="3.1.0")
    assert inferred_links(graph) == [LIST_TO_PURCHASE, CREATE_TO_PURCHASE]


def test_references_to_items_of_different_component_lists_name_different_resources(ctx):
    paths = warehouses_and_orders(
        lambda collection: component_ref(collection.capitalize()),
        lambda collection: ref(f"#/components/schemas/{collection.capitalize()}/items"),
    )
    lists = {name.capitalize(): {"type": "array", "items": collection_item(name)} for name in ("warehouses", "orders")}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": lists})
    assert inferred_links(graph) == [CREATE_TO_PURCHASE]


@pytest.mark.parametrize(
    ("listing", "reference", "name"),
    [
        ("/orders", listed_in_operation("orders", "items"), "Order"),
        ("/orders", ref("#/components/schemas/Orders/items"), "Order"),
        ("/orders", ref("common.json#/Orders/items"), "Order"),
        ("/", ref("#/components/schemas/Orders/items"), "Resource"),
        ("/orders", component_ref("Purchase"), "Purchase"),
    ],
    ids=[
        "operation-list-item",
        "component-list-item",
        "other-file-list-item",
        "root-path-list-item",
        "named-component",
    ],
)
def test_link_names_for_unnamed_subschemas_come_from_the_consumer_path(ctx, listing, reference, name):
    item = collection_item("orders")
    orders = {"type": "array", "items": item}
    ctx.makefile({"Orders": orders}, filename="common")
    read = {**response("200", reference), "parameters": [path_param("purchase_id", "integer")]}
    purchase = f"{listing.rstrip('/')}/{{purchase_id}}"
    root = ctx.openapi.write_schema(
        {
            listing: {
                "get": response("200", {"type": "object", "properties": {"orders": orders}}),
                "post": response("201", reference),
            },
            purchase: {"get": read, "delete": read},
        },
        components={"schemas": {"Orders": orders, "Purchase": item}},
    )
    get, delete = (
        {
            "operationRef": f"#/paths/{purchase.replace('/', '~1')}/{method}",
            "parameters": {"path.purchase_id": "$response.body#/id"},
        }
        for method in ("get", "delete")
    )
    assert injected_links(schemathesis.openapi.from_path(str(root))) == {
        f"POST {listing} 201": {f"Get{name}": get, f"Delete{name}": delete},
        f"GET {purchase} 200": {f"Delete{name}": delete},
        f"DELETE {purchase} 200": {f"Get{name}": get},
    }


def test_components_named_after_keywords_keep_their_names(ctx):
    names = {"warehouses": "schema", "orders": "items"}
    paths = warehouses_and_orders(
        lambda collection: {"type": "array", "items": component_ref(names[collection])},
        lambda collection: component_ref(names[collection]),
    )
    items = {name: collection_item(collection) for collection, name in names.items()}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": items})
    assert [(resource.name, resource.fields) for resource in graph.resources.values()] == [
        ("schema", ["city", "id"]),
        ("items", ["id", "total"]),
    ]
    assert inferred_links(graph) == [LIST_TO_PURCHASE, CREATE_TO_PURCHASE]


def item_schema_ref(path):
    return ref(f"#/paths/{path.replace('/', '~1')}/get/responses/200/content/application~1json/schema")


@pytest.mark.parametrize("created", ["/orders/{purchase_id}", "/orders/%7Bpurchase_id%7D"], ids=["braces", "encoded"])
def test_references_to_operation_schemas_of_different_collections_name_different_resources(ctx, created):
    parameters = [path_param("purchase_id", "integer")]
    paths = {
        "/warehouses": {"post": response("201", item_schema_ref("/warehouses/{code}"))},
        "/warehouses/{code}": {
            "get": {
                **response(
                    "200", {"type": "object", "properties": {"id": {"type": "integer"}, "city": {"type": "string"}}}
                ),
                "parameters": [path_param("code", "integer")],
            }
        },
        "/orders": {"post": response("201", item_schema_ref(created))},
        "/orders/{purchase_id}": {
            "get": {
                **response(
                    "200", {"type": "object", "properties": {"id": {"type": "integer"}, "total": {"type": "integer"}}}
                ),
                "parameters": parameters,
            },
            "put": {**response("200", item_schema_ref("/orders/{purchase_id}")), "parameters": parameters},
        },
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        ["#/paths/~1orders/post", "201", read_purchase_link("get", "/id")],
        ["#/paths/~1orders/post", "201", read_purchase_link("put", "/id")],
        ["#/paths/~1orders~1{purchase_id}/put", "200", read_purchase_link("get", "/id")],
    ]


@pytest.mark.parametrize(
    ("keyword", "container"),
    [("items", "array"), ("additionalProperties", "object")],
    ids=["items", "map-values"],
)
def test_references_to_a_collection_and_its_members_name_different_resources(ctx, keyword, container):
    collection = item_schema_ref("/orders")["$ref"]
    member = ref(f"{collection}/{keyword}")
    paths = {
        "/orders": {
            "get": response("200", {"type": container, keyword: collection_item("orders")}),
            "post": response("201", member),
            "put": {"requestBody": ctx.openapi.request_body(ref(collection), required=None), **response("200")},
        },
        "/orders/{purchase_id}": {
            "get": {**response("200", member), "parameters": [path_param("purchase_id", "integer")]},
        },
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [["#/paths/~1orders/post", "201", read_purchase_link("get", "/id")]]


def inline_devices(*fields):
    properties = {field: {"type": "string"} for field in fields}
    return {"get": response("200", {"type": "array", "items": {"type": "object", "properties": properties}})}


def device_item_operation(parameter):
    return {"get": {**response("200"), "parameters": [path_param(parameter)]}}


def list_to_device_link(collection, target, parameter, field):
    return [
        f"#/paths/{collection.replace('/', '~1')}/get",
        "200",
        {
            "operationRef": f"#/paths/{target.replace('/', '~1')}/get",
            "x-schemathesis": {"is_inferred": True},
            "parameters": {f"path.{parameter}": f"$response.body#/*/{field}"},
        },
    ]


DEVICES_TO_DEVICE = list_to_device_link("/devices", "/devices/{serial}", "serial", "serial")
MANAGED_TO_REFRESH = list_to_device_link("/x/managed/devices", "/x/managed/device/{deviceId}/refresh", "deviceId", "id")


@pytest.mark.parametrize(
    ("parameter", "field"),
    [("deviceId", "id"), ("id", "id"), ("imei", "imei")],
    ids=["named-id", "bare-id", "own-field"],
)
def test_inline_items_of_a_qualified_collection_keyed_differently_are_another_resource(ctx, parameter, field):
    item = f"/x/managed/devices/{{{parameter}}}/apps"
    paths = {
        "/x/managed/devices": inline_devices("id", "imei", "serial"),
        item: device_item_operation(parameter),
        "/x/managed/device/{deviceId}/refresh": device_item_operation("deviceId"),
        "/devices": inline_devices("serial", "name"),
        "/devices/{serial}": device_item_operation("serial"),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        list_to_device_link("/x/managed/devices", item, parameter, field),
        MANAGED_TO_REFRESH,
        DEVICES_TO_DEVICE,
    ]


@pytest.mark.parametrize(
    ("method", "status", "schema", "pointer"),
    [("get", "200", {"type": "array", "items": {"type": "string"}}, "/*"), ("post", "201", {"type": "string"}, "")],
    ids=["listed", "created"],
)
def test_identifiers_of_a_qualified_collection_keyed_differently_are_another_resource(
    ctx, method, status, schema, pointer
):
    paths = {
        "/x/managed/devices": {method: response(status, schema)},
        "/x/managed/devices/{deviceId}/apps": device_item_operation("deviceId"),
        "/devices": inline_devices("serial", "name"),
        "/devices/{serial}": device_item_operation("serial"),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        [
            f"#/paths/~1x~1managed~1devices/{method}",
            status,
            {
                "operationRef": "#/paths/~1x~1managed~1devices~1{deviceId}~1apps/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.deviceId": f"$response.body#{pointer}"},
            },
        ],
        DEVICES_TO_DEVICE,
    ]


@pytest.mark.parametrize(
    "items",
    [component_ref("Device"), {"allOf": [component_ref("Device")]}],
    ids=["ref", "all-of-ref"],
)
def test_items_of_a_qualified_collection_declared_as_the_plain_collection_items_are_the_same_resource(ctx, items):
    def listed():
        return {"get": response("200", {"type": "array", "items": items})}

    paths = {
        "/x/managed/devices": listed(),
        "/x/managed/devices/{deviceId}/apps": device_item_operation("deviceId"),
        "/devices": listed(),
        "/devices/{serial}": device_item_operation("serial"),
    }
    device = {"type": "object", "properties": {"id": {"type": "string"}, "serial": {"type": "string"}}}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Device": device}})
    assert inferred_links(graph) == [
        list_to_device_link("/x/managed/devices", "/x/managed/devices/{deviceId}/apps", "deviceId", "id"),
        list_to_device_link("/x/managed/devices", "/devices/{serial}", "serial", "serial"),
        list_to_device_link("/devices", "/x/managed/devices/{deviceId}/apps", "deviceId", "id"),
        DEVICES_TO_DEVICE,
    ]


STOCK_TO_DEVICE = list_to_device_link("/x/stock/devices", "/devices/{serial}", "serial", "serial")


@pytest.mark.parametrize(
    ("stock", "expected"),
    [
        (
            {
                "/x/stock/devices": inline_devices("id", "serial"),
                "/x/stock/devices/{serial}": device_item_operation("serial"),
            },
            [
                list_to_device_link("/x/stock/devices", "/x/stock/devices/{serial}", "serial", "serial"),
                STOCK_TO_DEVICE,
                list_to_device_link("/devices", "/x/stock/devices/{serial}", "serial", "serial"),
                DEVICES_TO_DEVICE,
            ],
        ),
        (
            {
                "/x/stock/devices": inline_devices("id", "serial"),
                "/x/stock/devices/{owner}/{serial}": {
                    "get": {**response("200"), "parameters": [path_param("owner"), path_param("serial")]}
                },
            },
            [STOCK_TO_DEVICE, DEVICES_TO_DEVICE],
        ),
        (
            {"/x/stock/devices/{kind}": {**inline_devices("id", "serial"), "parameters": [path_param("kind")]}},
            [
                list_to_device_link("/x/stock/devices/{kind}", "/devices/{serial}", "serial", "serial"),
                DEVICES_TO_DEVICE,
            ],
        ),
    ],
    ids=["same-key", "composite-key", "list-selector"],
)
def test_inline_items_of_a_qualified_collection_without_own_key_are_the_same_resource(ctx, stock, expected):
    paths = {
        **stock,
        "/devices": inline_devices("serial", "name"),
        "/devices/{serial}": device_item_operation("serial"),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == expected


def test_inline_items_of_a_qualified_collection_feed_the_same_collection_under_another_parent(ctx):
    site_devices = inline_devices("id", "serial")
    site_devices["get"]["parameters"] = [path_param("siteId")]
    paths = {
        "/managed/devices": inline_devices("id", "serial"),
        "/managed/devices/{deviceId}": device_item_operation("deviceId"),
        "/sites/{siteId}/managed/devices": site_devices,
        "/sites/{siteId}/managed/devices/{deviceId}": {
            "get": {**response("200"), "parameters": [path_param("siteId"), path_param("deviceId")]}
        },
        "/devices": inline_devices("serial", "name"),
        "/devices/{serial}": device_item_operation("serial"),
    }
    _, graph = analyze_dependencies(ctx, paths)
    site_to_site = list_to_device_link(
        "/sites/{siteId}/managed/devices", "/sites/{siteId}/managed/devices/{deviceId}", "deviceId", "id"
    )
    site_to_site[2]["parameters"]["path.siteId"] = "$request.path.siteId"
    assert inferred_links(graph) == [
        list_to_device_link("/managed/devices", "/managed/devices/{deviceId}", "deviceId", "id"),
        list_to_device_link("/managed/devices", "/sites/{siteId}/managed/devices/{deviceId}", "deviceId", "id"),
        list_to_device_link("/sites/{siteId}/managed/devices", "/managed/devices/{deviceId}", "deviceId", "id"),
        site_to_site,
        DEVICES_TO_DEVICE,
    ]


def test_key_sent_in_path_to_a_qualified_collection_is_another_resource(ctx):
    paths = {
        "/x/managed/devices": inline_devices("id", "serial"),
        "/x/managed/devices/{deviceId}": {"post": {**response("201"), "parameters": [path_param("deviceId")]}},
        "/devices": inline_devices("serial", "name"),
        "/devices/{serial}": device_item_operation("serial"),
    }
    _, graph = analyze_dependencies(ctx, paths)
    create = list_to_device_link("/x/managed/devices", "/x/managed/devices/{deviceId}", "deviceId", "id")
    create[2]["operationRef"] = "#/paths/~1x~1managed~1devices~1{deviceId}/post"
    assert inferred_links(graph) == [create, DEVICES_TO_DEVICE]


def test_key_sent_in_body_to_a_qualified_collection_feeds_the_plain_one(ctx):
    paths = {
        **operation_with_body(
            "post",
            "/x/mirrors/videos",
            "201",
            {"type": "object", "properties": {"videoId": {"type": "string"}}, "required": ["videoId"]},
        ),
        **operation("get", "/x/mirrors/videos/{mirrorId}", "200", parameters=[path_param("mirrorId")]),
        **operation("get", "/videos/{id}", "200", parameters=[path_param("id")]),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        [
            "#/paths/~1x~1mirrors~1videos/post",
            "201",
            {
                "operationRef": "#/paths/~1videos~1{id}/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.id": "$request.body#/videoId"},
            },
        ]
    ]


@pytest.mark.parametrize(
    ("field", "field_schema", "expected"),
    [
        ("droplet_id", {"type": "integer"}, {"path.droplet_id": "$request.body#/droplet_id"}),
        ("droplet_ids", {"type": "array", "items": {"type": "integer"}}, None),
    ],
    ids=["scalar", "array"],
)
def test_request_body_key_fills_path_parameter_only_with_a_scalar(ctx, field, field_schema, expected):
    paths = {
        **operation_with_body(
            "post",
            "/firewalls/{firewall_id}/droplets",
            "204",
            {"type": "object", "properties": {field: field_schema}, "required": [field]},
            parameters=[path_param("firewall_id")],
        ),
        **operation("get", "/droplets/{droplet_id}", "200", parameters=[path_param("droplet_id", "integer")]),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == (
        []
        if expected is None
        else [
            [
                "#/paths/~1firewalls~1{firewall_id}~1droplets/post",
                "204",
                {
                    "operationRef": "#/paths/~1droplets~1{droplet_id}/get",
                    "x-schemathesis": {"is_inferred": True},
                    "parameters": expected,
                },
            ]
        ]
    )


@pytest.mark.parametrize(
    "response_schema",
    [
        pytest.param(ref("#/info/title"), id="direct"),
        pytest.param(
            {"type": "object", "properties": {"x": ref("#/info/title")}},
            id="nested-property",
        ),
    ],
)
def test_reference_to_non_object_response_schema(ctx, response_schema):
    schema = ctx.openapi.load_schema(operation("get", "/items", "200", response_schema))

    schema.as_state_machine()

    assert schema.raw_schema["paths"]["/items"]["get"] == response("200", response_schema)


@pytest.mark.parametrize("parameter_schema", [None, []], ids=["null", "array"])
def test_content_parameter_with_non_object_schema(ctx, parameter_schema):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "get": {
                    "parameters": [
                        {"name": "id", "in": "query", "content": {"application/json": {"schema": parameter_schema}}}
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )

    schema.as_state_machine()


def test_nested_fk_under_digit_named_property_links_into_object_body(ctx):
    warehouse_id = {"type": "object", "properties": {"warehouse_id": {"type": "string"}}, "required": ["warehouse_id"]}
    paths = {
        **operation("get", "/warehouses", "200", {"type": "array", "items": SCHEMA_WITH_ID}),
        **operation_with_body(
            "post",
            "/orders",
            "201",
            {"type": "object", "properties": {"2024": warehouse_id}, "required": ["2024"]},
            operation_id="createOrder",
        ),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        [
            "#/paths/~1warehouses/get",
            "200",
            {
                "operationRef": "#/paths/~1orders/post",
                "requestBody": {"2024": {"warehouse_id": "$response.body#/*/id"}},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


def test_path_param_named_after_collection_links_create_to_read(ctx):
    # `/sessions/{session}` names its parameter after the collection; the create must still link into the read.
    session_response = {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    }
    paths = {
        "/sessions": {
            "post": {
                "operationId": "createSession",
                "responses": {"201": {"content": {"application/json": {"schema": session_response}}}},
            }
        },
        "/sessions/{session}": {
            "get": {
                "operationId": "getSession",
                "parameters": [ctx.openapi.parameter("path", "session", {"type": "string"})],
                "responses": {"200": {"content": {"application/json": {"schema": session_response}}}},
            }
        },
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        [
            "#/paths/~1sessions/post",
            "201",
            {
                "operationRef": "#/paths/~1sessions~1{session}/get",
                "parameters": {"path.session": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_links_point_into_additional_operations(ctx):
    file = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    paths = {
        **operation("post", "/files", "201", file),
        "/files/{id}": {
            "parameters": [path_param("id")],
            "additionalOperations": {
                "COPY": {"responses": {"201": {"content": {"application/json": {"schema": file}}}}}
            },
        },
    }
    _, graph = analyze_dependencies(ctx, paths, version="3.2.0")
    assert inferred_links(graph) == [
        [
            "#/paths/~1files/post",
            "201",
            {
                "operationRef": "#/paths/~1files~1{id}/additionalOperations/COPY",
                "parameters": {"path.id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


LINK_PARAMETERS_SCRIPT = """
import json, sys
import schemathesis
from schemathesis.specs.openapi.stateful.dependencies import analyze
graph = analyze(schemathesis.openapi.from_dict(json.load(sys.stdin)))
print(json.dumps([list(link.parameters) for entry in graph.iter_links() for link in entry.links.values()]))
"""


ENTITY = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}


@pytest.mark.parametrize(
    ["paths", "components", "expected"],
    [
        (
            {
                **operation("get", "/orgs/{orgId}", "200", component_ref("Org"), [path_param("orgId")]),
                **operation(
                    "get",
                    "/orgs/{orgId}/users/{userId}",
                    "200",
                    component_ref("User"),
                    [path_param("orgId"), path_param("userId")],
                ),
                **operation(
                    "post",
                    "/orgs/{orgId}/users/{userId}/posts",
                    "201",
                    component_ref("Post"),
                    [path_param("orgId"), path_param("userId")],
                ),
                **operation(
                    "get",
                    "/orgs/{orgId}/users/{userId}/posts/{postId}",
                    "200",
                    component_ref("Post"),
                    [path_param("orgId"), path_param("userId"), path_param("postId")],
                ),
            },
            {"schemas": {"Org": ENTITY, "User": ENTITY, "Post": ENTITY}},
            [
                ["path.orgId"],
                ["path.orgId"],
                ["path.orgId"],
                ["path.userId", "path.orgId"],
                ["path.userId", "path.orgId"],
                ["path.postId", "path.orgId", "path.userId"],
            ],
        ),
        (
            {
                **operation("post", "/orgs/{orgId}/teams/{teamId}/members", "201", ENTITY),
                **operation("get", "/orgs/{orgId}/teams/{teamId}/members/{memberId}", "200", ENTITY),
            },
            None,
            [["path.orgId", "path.teamId", "path.memberId"]],
        ),
    ],
    ids=["shared-path-parameters", "undeclared-path-parameters"],
)
def test_link_parameters_identical_across_hash_seeds(ctx, paths, components, expected):
    raw_schema = ctx.openapi.build_schema(paths, **({"components": components} if components else {}))
    outputs = {
        subprocess.run(
            [sys.executable, "-c", LINK_PARAMETERS_SCRIPT],
            input=json.dumps(raw_schema),
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
        ).stdout
        for seed in range(8)
    }
    assert [json.loads(output) for output in outputs] == [expected]


BOOK = {"type": "object", "properties": {"book_title": {"type": "string"}, "owner": {"type": "string"}}}


@pytest.mark.parametrize(
    ["collection", "pointer"],
    [
        ("/books", "~1books"),
        ("/books/v1", "~1books~1v1"),
        ("/api/books/v2", "~1api~1books~1v2"),
    ],
    ids=["plain", "version-after-collection", "api-prefix-and-version-after-collection"],
)
def test_version_segment_after_collection_links_list_to_read(ctx, collection, pointer):
    paths = {
        **operation(
            "get",
            collection,
            "200",
            {"type": "object", "properties": {"Books": {"type": "array", "items": BOOK}}},
        ),
        **operation(
            "get",
            f"{collection}/{{book_title}}",
            "200",
            {"type": "array", "items": BOOK},
            parameters=[path_param("book_title")],
        ),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        [
            f"#/paths/{pointer}/get",
            "200",
            {
                "operationRef": f"#/paths/{pointer}~1{{book_title}}/get",
                "parameters": {"path.book_title": "$response.body#/Books/*/book_title"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


PROJECT_WITHOUT_ID = {
    "type": "object",
    "properties": {"idx": {"type": "integer"}, "code": {"type": "string"}, "title": {"type": "string"}},
}
CREATE_PROJECT = operation("post", "/api/project", "201", PROJECT_WITHOUT_ID, operation_id="createProject")


@pytest.mark.parametrize("consumer_first", [True, False], ids=["consumer-first", "producer-first"])
def test_path_param_named_after_resource_field_links_create_to_read(ctx, consumer_first):
    read = operation(
        "get", "/api/project/{code}", "200", {"type": "object"}, [path_param("code")], operation_id="getProject"
    )
    paths = {**read, **CREATE_PROJECT} if consumer_first else {**CREATE_PROJECT, **read}
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        [
            "#/paths/~1api~1project/post",
            "201",
            {
                "operationRef": "#/paths/~1api~1project~1{code}/get",
                "parameters": {"path.code": "$response.body#/code"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_path_param_named_after_field_of_unrelated_resource_is_not_bound(ctx):
    user = {"type": "object", "properties": {"name": {"type": "string"}}}
    paths = {
        **CREATE_PROJECT,
        **operation("get", "/users/{code}", "200", user, [path_param("code")], operation_id="getUser"),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == []


SHIPMENT_FIELDS = {"id": {"type": "string"}, "weight": {"type": "number"}}
SHIPMENTS_LISTING = {
    "type": "object",
    "properties": {"shipments": {"type": "array", "items": component_ref("Shipment")}},
}


def warehouse_shipment_paths(parameter="warehouseId", parameter_schema=None, item=None):
    parameters = [{"name": parameter, "in": "path", "required": True, "schema": parameter_schema or {"type": "string"}}]
    return {
        **operation("get", "/shipments", "200", SHIPMENTS_LISTING),
        **operation("get", f"/warehouses/{{{parameter}}}/shipments", "200", SHIPMENTS_LISTING, parameters),
        **operation(
            "get",
            f"/warehouses/{{{parameter}}}/shipments/{{shipmentId}}",
            "200",
            item or component_ref("Shipment"),
            [*parameters, path_param("shipmentId")],
        ),
    }


def listing_to_item(parameter, parent_value):
    parameters = {"path.shipmentId": "$response.body#/shipments/*/id"}
    if parent_value is not None:
        parameters[f"path.{parameter}"] = parent_value
    return {
        "operationRef": f"#/paths/~1warehouses~1{{{parameter}}}~1shipments~1{{shipmentId}}/get",
        "parameters": parameters,
        "x-schemathesis": {"is_inferred": True},
    }


def warehouse_shipment_links(parameter, parent_value):
    return [
        ["#/paths/~1shipments/get", "200", listing_to_item(parameter, parent_value)],
        [
            f"#/paths/~1warehouses~1{{{parameter}}}~1shipments/get",
            "200",
            listing_to_item(parameter, f"$request.path.{parameter}"),
        ],
    ]


@pytest.mark.parametrize(
    "schemas",
    [
        {"Shipment": {"type": "object", "properties": {**SHIPMENT_FIELDS, "warehouseId": {"type": "string"}}}},
        {
            "Shipment": {
                "allOf": [{"type": "object", "properties": {**SHIPMENT_FIELDS, "warehouseId": {"type": "string"}}}]
            }
        },
        {
            "Shipment": {"type": "object", "properties": {**SHIPMENT_FIELDS, "warehouseId": component_ref("Key")}},
            "Key": {"type": "string"},
        },
        {
            "Shipment": {"allOf": [component_ref("Stored"), {"type": "object", "properties": SHIPMENT_FIELDS}]},
            "Stored": {"type": "object", "properties": {"warehouseId": {"type": "string"}}},
        },
        {
            "Shipment": {
                "type": "object",
                "properties": {**SHIPMENT_FIELDS, "warehouseId": {"allOf": [component_ref("Key")]}},
            },
            "Key": {"type": "string"},
        },
    ],
    ids=["inline", "all-of", "reference", "all-of-reference", "field-all-of-reference"],
)
def test_parent_path_param_without_producer_is_filled_from_item_holding_it(ctx, schemas):
    _, graph = analyze_dependencies(ctx, warehouse_shipment_paths(), components={"schemas": schemas})

    assert inferred_links(graph) == warehouse_shipment_links("warehouseId", "$response.body#/shipments/*/warehouseId")


@pytest.mark.parametrize(
    ("parameter", "parameter_schema", "field"),
    [
        ("warehouseId", None, {"type": "array", "items": {"type": "string"}}),
        ("warehouse", None, {"type": "object", "properties": {"id": {"type": "string"}}}),
        ("warehouseId", {"type": "string", "format": "uuid"}, {"type": "integer"}),
    ],
    ids=["array", "object", "integer-into-uuid"],
)
def test_parent_path_param_is_not_filled_from_item_field_of_another_type(ctx, parameter, parameter_schema, field):
    shipment = {"type": "object", "properties": {**SHIPMENT_FIELDS, parameter: field}}
    paths = warehouse_shipment_paths(parameter, parameter_schema)

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Shipment": shipment}})

    assert inferred_links(graph) == warehouse_shipment_links(parameter, None)


@pytest.mark.parametrize("write_only", [True, False], ids=["write-only", "readable"])
@pytest.mark.parametrize(
    ("keyword", "field", "version"),
    [
        ("writeOnly", lambda key: key, "3.0.2"),
        ("x-writeOnly", lambda key: key, "3.0.2"),
        ("writeOnly", lambda key: component_ref("Key"), "3.0.2"),
        ("writeOnly", lambda key: {"allOf": [key]}, "3.0.2"),
        ("writeOnly", lambda key: {"allOf": [component_ref("Key")]}, "3.0.2"),
        ("writeOnly", lambda key: {"anyOf": [component_ref("Key"), {"type": "null"}]}, "3.1.0"),
    ],
    ids=["inline", "extension", "reference", "all-of", "all-of-reference", "nullable-reference"],
)
def test_parent_path_param_is_filled_only_from_readable_item_field(ctx, write_only, keyword, field, version):
    key = {"type": "string", keyword: write_only}
    shipment = {"type": "object", "properties": {**SHIPMENT_FIELDS, "warehouseId": field(key)}}

    _, graph = analyze_dependencies(
        ctx, warehouse_shipment_paths(), version=version, components={"schemas": {"Shipment": shipment, "Key": key}}
    )

    parent = None if write_only else "$response.body#/shipments/*/warehouseId"
    assert inferred_links(graph) == warehouse_shipment_links("warehouseId", parent)


BROKEN_DETAILS = {"type": "object", "properties": {"note": component_ref("Missing")}}


def shipment_detail(key, details):
    return {"type": "object", "properties": {**SHIPMENT_FIELDS, "warehouseId": key, "details": details}}


@pytest.mark.parametrize("write_only", [True, False], ids=["write-only", "readable"])
@pytest.mark.parametrize(
    "detail",
    [
        lambda key: (shipment_detail(key, BROKEN_DETAILS), {}),
        lambda key: (component_ref("ShipmentDetail"), {"ShipmentDetail": shipment_detail(key, BROKEN_DETAILS)}),
        lambda key: (shipment_detail(key, component_ref("Details")), {"Details": BROKEN_DETAILS}),
        lambda key: (shipment_detail(key, component_ref("Missing")), {}),
        lambda key: (
            {"allOf": [component_ref("Shipment"), {"properties": {"details": component_ref("Details")}}]},
            {"Details": BROKEN_DETAILS},
        ),
        lambda key: (
            shipment_detail(component_ref("Key"), {"type": "object"}),
            {"Key": {**key, "not": component_ref("Missing")}},
        ),
        lambda key: (
            shipment_detail({"allOf": [component_ref("Key")]}, {"type": "object"}),
            {"Key": {**key, "not": component_ref("Missing")}},
        ),
        lambda key: (
            shipment_detail({"allOf": [component_ref("Key"), component_ref("Missing")]}, {"type": "object"}),
            {"Key": key},
        ),
    ],
    ids=[
        "inline",
        "reference",
        "sibling-reference",
        "dangling-sibling",
        "inherited",
        "inside-field",
        "inside-all-of-branch",
        "beside-all-of-branch",
    ],
)
def test_parent_path_param_is_filled_only_from_readable_item_field_beside_broken_reference(ctx, write_only, detail):
    key = {"type": "string", "writeOnly": write_only}
    item, schemas = detail(key)
    shipment = {"type": "object", "properties": {**SHIPMENT_FIELDS, "warehouseId": key}}

    _, graph = analyze_dependencies(
        ctx, warehouse_shipment_paths(item=item), components={"schemas": {"Shipment": shipment, **schemas}}
    )

    parent = None if write_only else "$response.body#/shipments/*/warehouseId"
    assert inferred_links(graph) == warehouse_shipment_links("warehouseId", parent)


def test_parent_path_param_is_filled_from_item_field_when_item_response_does_not_resolve(ctx):
    shipment = {"type": "object", "properties": {**SHIPMENT_FIELDS, "warehouseId": {"type": "string"}}}

    _, graph = analyze_dependencies(
        ctx, warehouse_shipment_paths(item=component_ref("Missing")), components={"schemas": {"Shipment": shipment}}
    )

    assert inferred_links(graph) == warehouse_shipment_links("warehouseId", "$response.body#/shipments/*/warehouseId")


def parent_key_link(target, parameters):
    return {"operationRef": target, "parameters": parameters, "x-schemathesis": {"is_inferred": True}}


def test_parent_path_param_with_producer_is_not_filled_from_item(ctx):
    shipment = {"type": "object", "properties": {**SHIPMENT_FIELDS, "warehouseId": {"type": "string"}}}
    warehouse = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
    paths = {
        **operation("get", "/warehouses", "200", {"type": "array", "items": component_ref("Warehouse")}),
        **warehouse_shipment_paths(),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Shipment": shipment, "Warehouse": warehouse}})

    item = "#/paths/~1warehouses~1{warehouseId}~1shipments~1{shipmentId}/get"
    collection = "#/paths/~1warehouses~1{warehouseId}~1shipments/get"
    from_warehouses = {"path.warehouseId": "$response.body#/*/id"}
    from_shipments = {"path.warehouseId": "$response.body#/shipments/*/warehouseId"}
    assert inferred_links(graph) == [
        ["#/paths/~1warehouses/get", "200", parent_key_link(collection, from_warehouses)],
        ["#/paths/~1warehouses/get", "200", parent_key_link(item, from_warehouses)],
        [
            "#/paths/~1shipments/get",
            "200",
            parent_key_link(item, {"path.shipmentId": "$response.body#/shipments/*/id"}),
        ],
        [collection, "200", listing_to_item("warehouseId", "$request.path.warehouseId")],
        ["#/paths/~1shipments/get", "200", parent_key_link(collection, from_shipments)],
        ["#/paths/~1shipments/get", "200", parent_key_link(item, from_shipments)],
        [collection, "200", parent_key_link(item, from_shipments)],
        [item, "200", parent_key_link(collection, {"path.warehouseId": "$response.body#/warehouseId"})],
    ]


BOOKS = {"type": "object", "properties": {"Books": {"type": "array", "items": BOOK}}}
MESSAGE = {"type": "object", "properties": {"message": {"type": "string"}, "status": {"type": "string"}}}


@pytest.mark.parametrize(
    ["collection", "pointer", "parameters", "create_response"],
    [
        ("/books", "~1books", [], MESSAGE),
        ("/books/v1", "~1books~1v1", [], MESSAGE),
        ("/books", "~1books", [], None),
        ("/shelves/{shelf}/books", "~1shelves~1{shelf}~1books", [path_param("shelf")], MESSAGE),
    ],
    ids=["plain", "version-segment", "no-response-body", "nested"],
)
def test_create_sending_the_item_key_links_to_read(ctx, collection, pointer, parameters, create_response):
    # The client picks the key and the create returns only a message.
    create_body = {"type": "object", "properties": {"book_title": {"type": "string"}, "secret": {"type": "string"}}}
    paths = {
        collection: {
            **operation("get", collection, "200", BOOKS, parameters=parameters)[collection],
            **operation_with_body("post", collection, "200", create_body, create_response, parameters=parameters)[
                collection
            ],
        },
        **operation(
            "get", f"{collection}/{{book_title}}", "200", BOOK, parameters=[*parameters, path_param("book_title")]
        ),
    }
    _, graph = analyze_dependencies(ctx, paths)
    parents = {f"path.{parameter['name']}": f"$request.path.{parameter['name']}" for parameter in parameters}
    assert inferred_links(graph) == [
        [
            f"#/paths/{pointer}/get",
            "200",
            {
                "operationRef": f"#/paths/{pointer}~1{{book_title}}/get",
                "parameters": {"path.book_title": "$response.body#/Books/*/book_title", **parents},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            f"#/paths/{pointer}/post",
            "200",
            {
                "operationRef": f"#/paths/{pointer}~1{{book_title}}/get",
                "parameters": {"path.book_title": "$request.body#/book_title", **parents},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
    ]


@pytest.mark.parametrize(
    ["method", "create_body", "create_response"],
    [
        ("post", {"type": "object", "properties": {"secret": {"type": "string"}}}, MESSAGE),
        ("post", {"type": "object", "properties": {"book_title": {"type": "object"}}}, MESSAGE),
        (
            "post",
            {"type": "object", "properties": {"book_title": {"type": "string"}}},
            {"type": "object", "properties": {"id": {"type": "string"}, "message": {"type": "string"}}},
        ),
        ("put", {"type": "object", "properties": {"book_title": {"type": "string"}}}, MESSAGE),
    ],
    ids=["no-key-sent", "non-scalar-key", "server-issues-id", "not-a-create"],
)
def test_create_does_not_link_to_read_by_a_sent_field(ctx, method, create_body, create_response):
    paths = {
        "/books": {
            **operation("get", "/books", "200", BOOKS)["/books"],
            **operation_with_body(method, "/books", "200", create_body, create_response)["/books"],
        },
        **operation("get", "/books/{book_title}", "200", BOOK, parameters=[path_param("book_title")]),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert [link[0] for link in inferred_links(graph)] == ["#/paths/~1books/get"]


def test_create_without_success_response_does_not_link_sent_key_to_read(ctx):
    create_body = {"type": "object", "properties": {"book_title": {"type": "string"}}}
    paths = {
        **operation_with_body("post", "/books", "400", create_body, MESSAGE),
        **operation("get", "/books/{book_title}", "200", BOOK, parameters=[path_param("book_title")]),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == []


def test_path_param_without_matching_resource_field_does_not_link_to_missing_field(ctx):
    paths = {
        **CREATE_PROJECT,
        **operation(
            "get", "/api/project/{projectId}", "200", {"type": "object"}, [path_param("projectId")], "getProject"
        ),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == []


@pytest.mark.parametrize(
    "site",
    [
        {"allOf": [component_ref("Base")], "properties": {"kind": {"type": "string"}}},
        {"allOf": [component_ref("Missing"), component_ref("Base")]},
    ],
    ids=["inherited-identifier", "sibling-branch-reference-dangles"],
)
def test_list_items_link_through_allof_identifier(ctx, site):
    paths = {
        **operation(
            "get", "/sites", "200", {"type": "array", "items": component_ref("Site")}, operation_id="listSites"
        ),
        **operation("get", "/sites/{siteId}", "200", component_ref("Site"), [path_param("siteId")], "getSite"),
    }
    components = {
        "schemas": {
            "Base": {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}},
            "Site": site,
        }
    }
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1sites/get",
            "200",
            {
                "operationRef": "#/paths/~1sites~1{siteId}/get",
                "parameters": {"path.siteId": "$response.body#/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


GROUP_NAME_ONLY = {"type": "object", "properties": {"name": {"type": "string"}}}
GROUP_WITH_ID = {"type": "object", "properties": {"groupId": {"type": "string"}, "name": {"type": "string"}}}
LIST_MEMBERS = operation("get", "/groups/{groupId}/members", "200", {"type": "object"}, [path_param("groupId")])
GROUP_ID_TO_MEMBERS = {
    "operationRef": "#/paths/~1groups~1{groupId}~1members/get",
    "parameters": {"path.groupId": "$response.body#/groupId"},
    "x-schemathesis": {"is_inferred": True},
}


@pytest.mark.parametrize(
    ["item_schema", "components"],
    [
        (GROUP_WITH_ID, None),
        (component_ref("Group"), {"schemas": {"Group": GROUP_WITH_ID}}),
        (
            {"allOf": [component_ref("Named"), component_ref("Identified")]},
            {
                "schemas": {
                    "Named": GROUP_NAME_ONLY,
                    "Identified": {"type": "object", "properties": {"groupId": {"type": "string"}}},
                }
            },
        ),
    ],
    ids=["inline", "reference", "all-of-references"],
)
def test_link_reads_field_declared_by_producer_response_when_resource_has_other_fields(ctx, item_schema, components):
    # `Group` takes its fields from the first response naming it; the item response declares `groupId` itself
    paths = {
        **operation("post", "/groups", "201", GROUP_NAME_ONLY, operation_id="createGroup"),
        **operation("get", "/groups/{groupId}", "200", item_schema, [path_param("groupId")], "getGroup"),
        **LIST_MEMBERS,
    }
    kwargs = {"components": components} if components is not None else {}
    _, graph = analyze_dependencies(ctx, paths, **kwargs)
    assert inferred_links(graph) == [["#/paths/~1groups~1{groupId}/get", "200", GROUP_ID_TO_MEMBERS]]


def test_list_link_reads_field_declared_by_any_of_item_alternatives(ctx):
    items = {"anyOf": [component_ref("Team"), component_ref("Club")]}
    paths = {
        "/groups": {
            **operation("post", "/groups", "201", GROUP_NAME_ONLY, operation_id="createGroup")["/groups"],
            **operation("get", "/groups", "200", {"type": "array", "items": items}, operation_id="listGroups")[
                "/groups"
            ],
        },
        **LIST_MEMBERS,
    }
    components = {
        "schemas": {
            "Team": {"type": "object", "properties": {"name": {"type": "string"}}},
            "Club": GROUP_WITH_ID,
        }
    }
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1groups/get",
            "200",
            {**GROUP_ID_TO_MEMBERS, "parameters": {"path.groupId": "$response.body#/*/groupId"}},
        ]
    ]


@pytest.mark.parametrize(
    ["alternative", "version"],
    [(component_ref("Missing"), "3.0.2"), (True, "3.1.0")],
    ids=["dangling-reference", "boolean-schema"],
)
def test_list_link_reads_field_declared_by_any_of_item_alternative_next_to_fieldless_one(ctx, alternative, version):
    items = {"anyOf": [alternative, component_ref("Club")]}
    paths = {
        "/groups": {
            **operation("post", "/groups", "201", GROUP_NAME_ONLY, operation_id="createGroup")["/groups"],
            **operation("get", "/groups", "200", {"type": "array", "items": items}, operation_id="listGroups")[
                "/groups"
            ],
        },
        **LIST_MEMBERS,
    }
    _, graph = analyze_dependencies(ctx, paths, version=version, components={"schemas": {"Club": GROUP_WITH_ID}})
    assert inferred_links(graph) == [
        [
            "#/paths/~1groups/get",
            "200",
            {**GROUP_ID_TO_MEMBERS, "parameters": {"path.groupId": "$response.body#/*/groupId"}},
        ]
    ]


def test_no_link_to_field_the_producer_response_lacks_when_resource_declares_it(ctx):
    paths = {
        **operation("get", "/groups/{groupId}", "200", GROUP_WITH_ID, [path_param("groupId")], "getGroup"),
        **operation("post", "/groups", "201", GROUP_NAME_ONLY, operation_id="createGroup"),
        **LIST_MEMBERS,
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [["#/paths/~1groups~1{groupId}/get", "200", GROUP_ID_TO_MEMBERS]]


def test_no_link_reads_field_from_binary_response(ctx):
    paths = {
        **operation("post", "/groups", "201", GROUP_WITH_ID, operation_id="createGroup"),
        "/groups/{groupId}": {
            "get": {
                "parameters": [path_param("groupId")],
                "responses": {
                    "200": ctx.openapi.response(
                        {"type": "string", "format": "binary"}, media_type="application/octet-stream"
                    )
                },
            }
        },
        **LIST_MEMBERS,
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert [(producer, definition["operationRef"]) for producer, _, definition in inferred_links(graph)] == [
        ("#/paths/~1groups/post", "#/paths/~1groups~1{groupId}/get"),
        ("#/paths/~1groups/post", "#/paths/~1groups~1{groupId}~1members/get"),
    ]


@pytest.mark.parametrize("parameter", ["id", "bookingid"])
def test_create_links_item_operations_through_identifier_next_to_wrapped_resource(ctx, parameter):
    # `{bookingid, booking: Booking}`: the id of the created booking sits next to it, not inside it
    booking = {"type": "object", "$ref": "#/definitions/Booking"}
    item_parameters = [{"name": parameter, "in": "path", "required": True, "type": "integer"}]
    item_response = {"200": {"description": "OK", "schema": booking}}
    paths = {
        "/booking": {
            "post": {
                "parameters": [ctx.openapi.parameter("body", "body", booking)],
                "responses": {
                    "200": {"description": "OK", "schema": {"type": "object", "$ref": "#/definitions/BookingResponse"}}
                },
            }
        },
        f"/booking/{{{parameter}}}": {
            "get": {"parameters": item_parameters, "responses": item_response},
            "put": {
                "parameters": [*item_parameters, ctx.openapi.parameter("body", "body", booking)],
                "responses": item_response,
            },
            "delete": {"parameters": item_parameters, "responses": {"201": {"description": "Created"}}},
        },
    }
    definitions = {
        "Booking": {
            "type": "object",
            "properties": {"firstname": {"type": "string"}, "totalprice": {"type": "integer"}},
        },
        "BookingResponse": {
            "type": "object",
            "properties": {
                "bookingid": {"type": "integer"},
                "booking": {"type": "object", "$ref": "#/definitions/Booking"},
            },
        },
    }
    _, graph = analyze_dependencies(ctx, paths, version="2.0", definitions=definitions)
    item = f"#/paths/~1booking~1{{{parameter}}}"
    assert inferred_links(graph) == [
        [
            "#/paths/~1booking/post",
            "200",
            {
                "operationRef": f"{item}/{method}",
                "parameters": {f"path.{parameter}": "$response.body#/bookingid"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
        for method in ("get", "put", "delete")
    ]
    assert [output["identifier_pointer"] for output in graph.serialize()["operations"]["POST /booking"]["outputs"]] == [
        "/bookingid"
    ]


def test_list_links_nested_foreign_key_declared_through_all_of(ctx):
    paths = {
        **operation(
            "get",
            "/subscriptions",
            "200",
            {"type": "array", "items": component_ref("Subscription")},
            operation_id="listSubscriptions",
        ),
        **operation("post", "/users/{id}/unlock", "204", parameters=[path_param("id")], operation_id="unlockUser"),
    }
    components = {
        "schemas": {
            "Named": {"type": "object", "properties": {"name": {"type": "string"}}},
            "Subscription": {
                "allOf": [
                    component_ref("Named"),
                    {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "owner": {"type": "object", "properties": {"userId": {"type": "string"}}},
                        },
                    },
                ]
            },
        }
    }
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1subscriptions/get",
            "200",
            {
                "operationRef": "#/paths/~1users~1{id}~1unlock/post",
                "parameters": {"path.id": "$response.body#/*/owner/userId"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


INHERITED_ID_COMPONENTS = {
    "schemas": {
        "Resource": {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}},
        "BarrierReport": {
            "allOf": [component_ref("Resource"), {"type": "object", "properties": {"status": {"type": "string"}}}]
        },
        "Barrier": {"type": "object", "properties": {"id": {"type": "string"}, "enabled": {"type": "boolean"}}},
        "ReservationTransaction": {
            "allOf": [component_ref("Resource"), {"type": "object", "properties": {"amount": {"type": "number"}}}]
        },
        "ReservationDetail": {
            "type": "object",
            "properties": {"reservationId": {"type": "string"}, "usedHours": {"type": "number"}},
        },
    }
}


def test_parameter_binds_to_named_resource_over_prefix_named_one_with_inherited_id(ctx):
    # A report's id, inherited from a generic base, is not the id of the barrier it reports on
    paths = {
        **operation(
            "get",
            "/barrier_reports",
            "200",
            {"type": "array", "items": component_ref("BarrierReport")},
            [ctx.openapi.parameter("query", "barrier_id", {"type": "string"})],
            "listBarrierReports",
        ),
        **operation(
            "get",
            "/barrier_reports/{report_id}",
            "200",
            component_ref("BarrierReport"),
            [path_param("report_id")],
            "getBarrierReport",
        ),
        **operation("post", "/barriers", "201", component_ref("Barrier"), operation_id="createBarrier"),
    }
    _, graph = analyze_dependencies(ctx, paths, components=INHERITED_ID_COMPONENTS)
    assert inferred_links(graph) == [
        [
            "#/paths/~1barrier_reports/get",
            "200",
            {
                "operationRef": "#/paths/~1barrier_reports~1{report_id}/get",
                "parameters": {"path.report_id": "$response.body#/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1barriers/post",
            "201",
            {
                "operationRef": "#/paths/~1barrier_reports/get",
                "parameters": {"query.barrier_id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
    ]


KEYED_BY_ID = {"type": "object", "properties": {"id": INTEGER}}


def get_by_key(name: str, collection: str, key: str):
    # `name` is what `GET /{collection}/{key}` returns
    return operation("get", f"/{collection}/{{{key}}}", "200", component_ref(name), [path_param(key, "integer")])


def links_filling(graph, parameter: str):
    return [
        [source, status, link["parameters"][parameter]]
        for source, status, link in inferred_links(graph)
        if parameter in link["parameters"]
    ]


def labels_by(parameter: str):
    return operation(
        "get",
        "/labels",
        "200",
        {"type": "object"},
        [{"name": parameter, "in": "query", "required": True, "schema": INTEGER}],
    )


@pytest.mark.parametrize("group_first", [True, False], ids=["group-first", "group-last"])
def test_parameter_takes_schema_named_like_it_over_one_served_as_another_resource(ctx, group_first):
    group, widget = (
        get_by_key("widget-group", "widget-groups", "group_id"),
        get_by_key("widget", "widgets", "widget_id"),
    )
    paths = {**(group | widget if group_first else widget | group), **labels_by("widget_id")}
    schemas = {"widget-group": KEYED_BY_ID, "widget": KEYED_BY_ID}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})
    assert links_filling(graph, "query.widget_id") == [
        ["#/paths/~1widgets~1{widget_id}/get", "200", "$response.body#/id"]
    ]


@pytest.mark.parametrize(
    ("schema", "fields", "collection", "expected"),
    [
        ("WidgetRole", {"id": INTEGER}, "roles", []),
        (
            "WidgetRole",
            {"id": INTEGER, "widget_id": INTEGER},
            "roles",
            [["#/paths/~1roles~1{key}/get", "200", "$response.body#/widget_id"]],
        ),
        ("WidgetSummary", {"id": INTEGER}, "widgets", [["#/paths/~1widgets~1{key}/get", "200", "$response.body#/id"]]),
        (
            "WidgetSummary",
            {"id": INTEGER},
            "get-widgets",
            [["#/paths/~1get-widgets~1{key}/get", "200", "$response.body#/id"]],
        ),
        (
            "BlueWidget",
            {"id": INTEGER},
            "blue-widgets",
            [["#/paths/~1blue-widgets~1{key}/get", "200", "$response.body#/id"]],
        ),
        (
            "WidgetDownload",
            {"id": INTEGER},
            "widgets/downloads",
            [["#/paths/~1widgets~1downloads~1{key}/get", "200", "$response.body#/id"]],
        ),
    ],
    ids=[
        "served-as-another",
        "field-named-like-parameter",
        "served-as-the-resource",
        "collection-ends-with-it",
        "qualified-name",
        "collection-under-the-resource",
    ],
)
def test_prefix_named_schema_keys_parameter_unless_served_as_another_resource(
    ctx, schema, fields, collection, expected
):
    paths = {
        **get_by_key(schema, collection, "key"),
        **operation("delete", "/widgets/{widget_id}", "204", parameters=[path_param("widget_id", "integer")]),
        **labels_by("widget_id"),
    }
    schemas = {schema: {"type": "object", "properties": fields}}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})
    assert [
        link for link in links_filling(graph, "query.widget_id") if link[0] != "#/paths/~1widgets~1{widget_id}/delete"
    ] == expected


@pytest.mark.parametrize(
    ("abbreviation_collection", "expected"),
    [
        ("runners", [["#/paths/~1runs~1{run_id}/get", "200", "$response.body#/id"]]),
        (None, [["#/paths/~1runners~1{runner_id}/get", "200", "$response.body#/id"]]),
    ],
    ids=["resource-has-own-collection", "word-only-abbreviated"],
)
def test_parameter_skips_longer_word_served_as_another_resource(ctx, abbreviation_collection, expected):
    # `runner` is not a run when the API keys runs; `Application` may be an app when nothing else is one
    paths = {
        **get_by_key("runner", "runners", "runner_id"),
        **(
            {"/runs/{run_id}": get_by_key("workflow-run", "runs", "run_id")["/runs/{run_id}"]}
            if abbreviation_collection
            else {}
        ),
        **labels_by("run_id"),
    }
    schemas = {"runner": KEYED_BY_ID, "workflow-run": KEYED_BY_ID}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})
    assert links_filling(graph, "query.run_id") == expected


def test_item_key_takes_schema_its_own_path_returns_among_those_served_as_its_resource(ctx):
    paths = {
        **get_by_key("hook-delivery", "deliveries", "delivery_id"),
        **operation(
            "get",
            "/orgs/{org}/hooks/{hook_id}",
            "200",
            component_ref("org-hook"),
            [path_param("org"), path_param("hook_id")],
        ),
        **operation(
            "get",
            "/repos/{repo}/hooks/{hook_id}",
            "200",
            component_ref("hook"),
            [path_param("repo"), path_param("hook_id")],
        ),
        **operation(
            "get",
            "/repos/{repo}/hooks/{hook_id}/config",
            "200",
            {"type": "object"},
            [path_param("repo"), path_param("hook_id")],
        ),
    }
    schemas = {"hook-delivery": KEYED_BY_ID, "org-hook": KEYED_BY_ID, "hook": KEYED_BY_ID}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})
    assert [
        [source, status, link["parameters"]["path.hook_id"]]
        for source, status, link in inferred_links(graph)
        if link["operationRef"] == "#/paths/~1repos~1{repo}~1hooks~1{hook_id}~1config/get"
    ] == [["#/paths/~1repos~1{repo}~1hooks~1{hook_id}/get", "200", "$response.body#/id"]]


def test_item_key_takes_schema_listed_by_the_collection_keying_it(ctx):
    # `/enterprises/{enterprise}/organizations` lists `OrganizationSimple`, so it is what `{org_id}` there keys
    paths = {
        **operation(
            "get",
            "/enterprises/{enterprise}/organizations",
            "200",
            {"type": "array", "items": component_ref("OrganizationSimple")},
            [path_param("enterprise")],
        ),
        **operation(
            "delete",
            "/enterprises/{enterprise}/organizations/{org_id}",
            "204",
            parameters=[path_param("enterprise"), path_param("org_id", "integer")],
        ),
        **get_by_key("org", "orgs", "key"),
    }
    schemas = {"OrganizationSimple": KEYED_BY_ID, "org": KEYED_BY_ID}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})
    assert links_filling(graph, "path.org_id") == [
        ["#/paths/~1enterprises~1{enterprise}~1organizations/get", "200", "$response.body#/*/id"]
    ]


GROUP_LINK = ["#/paths/~1widget-groups~1{group_id}/get", "200", "$response.body#/id"]


@pytest.mark.parametrize(
    ("item_operations", "expected"),
    [
        (
            {"get": {**response("200", component_ref("Gadget")), "parameters": [path_param("widget_id")]}},
            [GROUP_LINK],
        ),
        (
            {
                "get": {**response("200", component_ref("Gadget")), "parameters": [path_param("widget_id")]},
                "put": {**response("200", component_ref("GadgetUpdate")), "parameters": [path_param("widget_id")]},
            },
            [GROUP_LINK],
        ),
        (
            {
                "get": {
                    **response("200", {"type": "array", "items": component_ref("Gadget")}),
                    "parameters": [path_param("widget_id")],
                }
            },
            [["#/paths/~1widgets~1{key}/get", "200", "$response.body#/id"]],
        ),
    ],
    ids=["returns-another-object", "returns-several-objects", "returns-a-list"],
)
def test_item_key_rebinds_only_to_what_its_path_returns(ctx, item_operations, expected):
    # `Gadget` is what `/widgets/{widget_id}` returns, which no name match finds; a list there holds other items
    paths = {
        **get_by_key("widget-group", "widget-groups", "group_id"),
        "/widgets/{widget_id}": item_operations,
        **operation("get", "/widgets/{widget_id}/labels", "200", {"type": "object"}, [path_param("widget_id")]),
        **get_by_key("widget", "widgets", "key"),
    }
    schemas = {"widget-group": KEYED_BY_ID, "widget": KEYED_BY_ID, "Gadget": KEYED_BY_ID, "GadgetUpdate": KEYED_BY_ID}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})
    assert [
        [source, status, link["parameters"]["path.widget_id"]]
        for source, status, link in inferred_links(graph)
        if link["operationRef"] == "#/paths/~1widgets~1{widget_id}~1labels/get"
        and link["parameters"]["path.widget_id"].startswith("$response")
    ] == expected


def test_item_key_collection_shares_no_namespace_with_other_resources(ctx):
    # `actions` names no item, so `runner-group` under `/actions/runner-groups` is not a runner
    paths = {
        **get_by_key("runner-group", "actions/runner-groups", "group_id"),
        **get_by_key("runner", "actions/runners", "runner_id"),
        **operation(
            "get",
            "/actions/runners/{runner_id}/labels",
            "200",
            {"type": "object"},
            [path_param("runner_id", "integer")],
        ),
    }
    _, graph = analyze_dependencies(
        ctx, paths, components={"schemas": {"runner-group": KEYED_BY_ID, "runner": KEYED_BY_ID}}
    )
    assert [
        [source, status, link["parameters"]["path.runner_id"]]
        for source, status, link in inferred_links(graph)
        if link["operationRef"] == "#/paths/~1actions~1runners~1{runner_id}~1labels/get"
    ] == [["#/paths/~1actions~1runners~1{runner_id}/get", "200", "$response.body#/id"]]


def test_item_key_under_a_parent_other_scopes_also_key_keeps_its_binding(ctx):
    # `{group_id}` keys groups of orgs and of enterprises; a runner listed in one would pass its group into the other
    group = [path_param("group_id", "integer")]
    runner = [path_param("enterprise"), *group, path_param("runner_id", "integer")]
    org_runners = {"type": "object", "properties": {"runners": {"type": "array", "items": component_ref("runner")}}}
    paths = {
        **operation(
            "get",
            "/enterprises/{enterprise}/groups/{group_id}",
            "200",
            component_ref("runner-group"),
            [path_param("enterprise"), *group],
        ),
        **operation("get", "/orgs/{org}/groups/{group_id}/runners", "200", org_runners, [path_param("org"), *group]),
        "/enterprises/{enterprise}/groups/{group_id}/runners/{runner_id}": {
            "put": {**response("204"), "parameters": runner},
            "delete": {**response("204"), "parameters": runner},
        },
        **get_by_key("runner", "runners", "runner_id"),
    }
    _, graph = analyze_dependencies(
        ctx, paths, components={"schemas": {"runner-group": KEYED_BY_ID, "runner": KEYED_BY_ID}}
    )
    links = inferred_links(graph)
    nested = "#/paths/~1enterprises~1{enterprise}~1groups~1{group_id}~1runners~1{runner_id}"
    assert [
        link["parameters"]
        for source, _, link in links
        if source == "#/paths/~1orgs~1{org}~1groups~1{group_id}~1runners/get"
        and link["operationRef"] == f"{nested}/delete"
    ] == []
    # A bodyless `PUT` there still confirms the runner it adds
    assert [
        link["parameters"]
        for source, _, link in links
        if source == f"{nested}/put" and "runners~1{runner_id}/get" in link["operationRef"]
    ] == [{"path.runner_id": "$request.path.runner_id"}]


def test_bodyless_put_confirms_resource_its_key_rebinds_to(ctx):
    paths = {
        **operation("post", "/widget-groups", "201", component_ref("widget-group")),
        "/widget-groups/{group_id}/widgets/{widget_id}": {
            "put": {**response("204"), "parameters": [path_param("group_id"), path_param("widget_id")]}
        },
        **operation("get", "/widgets/{widget_id}", "200", component_ref("widget"), [path_param("widget_id")]),
    }
    _, graph = analyze_dependencies(
        ctx, paths, components={"schemas": {"widget-group": KEYED_BY_ID, "widget": KEYED_BY_ID}}
    )
    assert [
        [source, status, link["operationRef"], link["parameters"]] for source, status, link in inferred_links(graph)
    ] == [
        [
            "#/paths/~1widget-groups/post",
            "201",
            "#/paths/~1widget-groups~1{group_id}~1widgets~1{widget_id}/put",
            {"path.group_id": "$response.body#/id"},
        ],
        [
            "#/paths/~1widget-groups~1{group_id}~1widgets~1{widget_id}/put",
            "204",
            "#/paths/~1widgets~1{widget_id}/get",
            {"path.widget_id": "$request.path.widget_id"},
        ],
        [
            "#/paths/~1widgets~1{widget_id}/get",
            "200",
            "#/paths/~1widget-groups~1{group_id}~1widgets~1{widget_id}/put",
            {"path.widget_id": "$response.body#/id"},
        ],
    ]


def test_parameter_binds_to_field_named_after_it_over_prefix_named_resource_with_inherited_id(ctx):
    # A reservation transaction's id is not a reservation id; reservation details have one
    paths = {
        **operation(
            "get",
            "/transactions",
            "200",
            {"type": "array", "items": component_ref("ReservationTransaction")},
            operation_id="listTransactions",
        ),
        **operation(
            "get",
            "/reservations/{reservationId}/summary",
            "200",
            {"type": "object"},
            [path_param("reservationId")],
            "getReservationSummary",
        ),
        **operation(
            "get",
            "/details",
            "200",
            {"type": "array", "items": component_ref("ReservationDetail")},
            operation_id="listDetails",
        ),
    }
    _, graph = analyze_dependencies(ctx, paths, components=INHERITED_ID_COMPONENTS)
    assert inferred_links(graph) == [
        [
            "#/paths/~1details/get",
            "200",
            {
                "operationRef": "#/paths/~1reservations~1{reservationId}~1summary/get",
                "parameters": {"path.reservationId": "$response.body#/*/reservationId"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_parameter_keeps_inherited_id_of_resource_it_names_in_other_case(ctx):
    paths = {
        **operation(
            "get", "/sites", "200", {"type": "array", "items": component_ref("site")}, operation_id="listSites"
        ),
        **operation("get", "/sites/{siteId}/stats", "200", {"type": "object"}, [path_param("siteId")], "getSiteStats"),
        **operation(
            "get",
            "/site-details",
            "200",
            {"type": "array", "items": component_ref("SiteDetail")},
            operation_id="listSiteDetails",
        ),
    }
    components = {
        "schemas": {
            "Resource": INHERITED_ID_COMPONENTS["schemas"]["Resource"],
            "site": {
                "allOf": [component_ref("Resource"), {"type": "object", "properties": {"kind": {"type": "string"}}}]
            },
            "SiteDetail": {"type": "object", "properties": {"siteId": {"type": "string"}, "note": {"type": "string"}}},
        }
    }
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1sites/get",
            "200",
            {
                "operationRef": "#/paths/~1sites~1{siteId}~1stats/get",
                "parameters": {"path.siteId": "$response.body#/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


@pytest.mark.parametrize("parent_first", [True, False], ids=["parent-first", "parent-last"])
def test_update_body_field_binds_to_updated_resource_when_parent_has_it_too(ctx, parent_first):
    # Both the site and its add-on inherit `location`; the add-on update keeps the add-on's own one
    tracked = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "location": {"type": "string"}},
    }
    components = {
        "schemas": {
            "Tracked": tracked,
            "Site": {"allOf": [component_ref("Tracked")]},
            "Addon": {"allOf": [component_ref("Tracked")]},
        }
    }
    parameters = [path_param("siteName"), path_param("addonName")]
    addon = {
        "/sites/{siteName}/addons/{addonName}": {
            **operation(
                "get", "/sites/{siteName}/addons/{addonName}", "200", component_ref("Addon"), parameters, "getAddon"
            )["/sites/{siteName}/addons/{addonName}"],
            **operation_with_body(
                "put",
                "/sites/{siteName}/addons/{addonName}",
                "200",
                {"type": "object", "properties": {"location": {"type": "string"}}, "required": ["location"]},
                component_ref("Addon"),
                parameters,
                "updateAddon",
            )["/sites/{siteName}/addons/{addonName}"],
        }
    }
    site = operation("get", "/sites/{siteName}", "200", component_ref("Site"), [path_param("siteName")], "getSite")
    paths = {**site, **addon} if parent_first else {**addon, **site}
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert sorted(
        (producer, definition["operationRef"], definition.get("requestBody"))
        for producer, _, definition in inferred_links(graph)
        if definition["operationRef"].endswith("/put")
    ) == [
        ("#/paths/~1sites~1{siteName}/get", "#/paths/~1sites~1{siteName}~1addons~1{addonName}/put", None),
        (
            "#/paths/~1sites~1{siteName}~1addons~1{addonName}/get",
            "#/paths/~1sites~1{siteName}~1addons~1{addonName}/put",
            {"location": "$response.body#/location"},
        ),
    ]


def test_nested_fk_inference_independent_of_path_order(ctx):
    # Inference registers a nested-body FK input slot whatever the order of consumer and producer in `paths`.
    location_response = {
        "type": "object",
        "properties": {"id": {"type": "integer"}},
        "required": ["id"],
    }
    department_body = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "shipping": {
                "type": "object",
                "properties": {"location_id": {"type": "integer"}},
            },
        },
    }
    consumer_path = {
        "/departments": {
            "post": {
                "operationId": "createDepartment",
                "requestBody": ctx.openapi.request_body(department_body),
                "responses": {"201": {"description": "OK"}},
            }
        }
    }
    producer_path = {
        "/locations": {
            "post": {
                "operationId": "createLocation",
                "responses": {"201": {"content": {"application/json": {"schema": location_response}}}},
            }
        }
    }

    def _slot_for(graph):
        for operation in graph.operations.values():
            for slot in operation.inputs:
                if slot.parameter_name == "shipping/location_id":
                    return slot.resource.name, slot.resource_field
        return None

    _, producer_first = analyze_dependencies(ctx, {**producer_path, **consumer_path})
    _, consumer_first = analyze_dependencies(ctx, {**consumer_path, **producer_path})

    expected = ("Location", "id")
    assert _slot_for(producer_first) == expected
    assert _slot_for(consumer_first) == expected


def test_nested_fk_inference_array_items_consumer_first(ctx):
    # The consumer references the producer through an array of nested objects; the FK lands whatever the order.
    bulk_body = {
        "type": "object",
        "properties": {
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"location_id": {"type": "integer"}},
                },
            }
        },
    }
    consumer_path = {
        "/bulk-departments": {
            "post": {
                "operationId": "createBulkDepartments",
                "requestBody": ctx.openapi.request_body(bulk_body),
                "responses": {"201": {"description": "OK"}},
            }
        }
    }
    producer_path = {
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
        }
    }
    _, graph = analyze_dependencies(ctx, {**consumer_path, **producer_path})

    array_slot = next(
        (
            slot
            for operation in graph.operations.values()
            for slot in operation.inputs
            if slot.parameter_name == "rows/0/location_id"
        ),
        None,
    )
    assert array_slot is not None
    assert (array_slot.resource.name, array_slot.resource_field) == ("Location", "id")


def test_top_level_array_body_links_every_fk_field_of_its_items(ctx):
    item = {
        "type": "object",
        "properties": {"product_id": {"type": "string"}, "product_uuid": {"type": "string"}},
        "required": ["product_id"],
    }
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("get", "/products", "200", {"type": "array", "items": component_ref("Product")}),
            **operation_with_body("post", "/orders", "201", {"type": "array", "items": item}),
        },
        components={
            "schemas": {
                "Product": {"type": "object", "properties": {"id": {"type": "string"}, "uuid": {"type": "string"}}}
            }
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1products/get",
            "200",
            {
                "operationRef": "#/paths/~1orders/post",
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
                "requestBody": [{"product_id": "$response.body#/*/id", "product_uuid": "$response.body#/*/uuid"}],
            },
        ]
    ]


WAREHOUSES = {"type": "array", "items": component_ref("Warehouse")}
WAREHOUSES_OR_NULL = {"anyOf": [WAREHOUSES, {"type": "null"}]}


@pytest.mark.parametrize(
    ["body", "takes_item"],
    [
        (WAREHOUSES, True),
        (WAREHOUSES_OR_NULL, True),
        ({"oneOf": [{"type": "null"}, WAREHOUSES]}, True),
        (component_ref("WarehousesOrNull"), True),
        ({"allOf": [WAREHOUSES_OR_NULL]}, True),
        (
            {
                "oneOf": [
                    WAREHOUSES,
                    {"type": "array", "items": {"type": "object", "properties": {"tracking_id": {"type": "string"}}}},
                ]
            },
            False,
        ),
    ],
    ids=[
        "array",
        "any-of-array-or-null",
        "one-of-null-or-array",
        "any-of-array-or-null-ref",
        "any-of-array-or-null-all-of",
        "one-of-two-arrays",
    ],
)
@pytest.mark.parametrize(
    ["list_schema", "items_pointer"],
    [
        (WAREHOUSES, "/*"),
        ({"type": "object", "properties": {"data": WAREHOUSES}}, "/data/*"),
    ],
    ids=["bare", "enveloped"],
)
def test_top_level_array_body_takes_one_item_of_a_list_response(ctx, list_schema, items_pointer, body, takes_item):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("get", "/warehouses", "200", list_schema),
            **operation("get", "/warehouses/{id}", "200", component_ref("Warehouse"), [path_param("id", "integer")]),
            **operation_with_body("post", "/warehouses/batch", "200", body),
        },
        version="3.1.0",
        components={
            "schemas": {
                "Warehouse": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}},
                "WarehousesOrNull": WAREHOUSES_OR_NULL,
            }
        },
    )
    read = [
        "#/paths/~1warehouses/get",
        "200",
        {
            "operationRef": "#/paths/~1warehouses~1{id}/get",
            "x-schemathesis": {"is_inferred": True},
            "parameters": {"path.id": f"$response.body#{items_pointer}/id"},
        },
    ]
    batch = [
        [
            "#/paths/~1warehouses/get",
            "200",
            {
                "operationRef": "#/paths/~1warehouses~1batch/post",
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
                "requestBody": [f"$response.body#{items_pointer}"],
            },
        ],
        [
            "#/paths/~1warehouses~1{id}/get",
            "200",
            {
                "operationRef": "#/paths/~1warehouses~1batch/post",
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
                "requestBody": ["$response.body#"],
            },
        ],
    ]
    assert inferred_links(graph) == [read, *(batch if takes_item else [])]


def inline_object(*names):
    return {"type": "object", "properties": {name: {"type": "string"} for name in names}}


WAREHOUSE_SCHEMAS = {
    "Warehouse": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}
}


@pytest.mark.parametrize(
    ["list_items", "items", "schemas", "takes_item"],
    [
        (component_ref("Warehouse"), component_ref("Warehouse"), WAREHOUSE_SCHEMAS, True),
        (
            component_ref("WarehouseOutput"),
            component_ref("WarehouseInput"),
            {"WarehouseOutput": inline_object("id", "name"), "WarehouseInput": inline_object("name", "region")},
            True,
        ),
        (
            component_ref("WarehouseOutput"),
            component_ref("WarehouseInput"),
            {"WarehouseOutput": inline_object("id", "slug"), "WarehouseInput": inline_object("title", "color")},
            False,
        ),
        (
            component_ref("WarehouseOutput"),
            {"allOf": [component_ref("WarehouseInput")]},
            {"WarehouseOutput": inline_object("id", "slug"), "WarehouseInput": inline_object("title", "color")},
            False,
        ),
        (component_ref("Warehouse"), {"allOf": [component_ref("Warehouse")]}, WAREHOUSE_SCHEMAS, True),
        (inline_object("id", "name"), component_ref("Warehouse"), WAREHOUSE_SCHEMAS, True),
        (
            inline_object("id", "name"),
            component_ref("Warehouse"),
            {"Warehouse": inline_object("label", "color")},
            False,
        ),
        (inline_object("id", "name"), component_ref("Warehouse"), {"Warehouse": True}, True),
        (
            component_ref("Warehouse"),
            {"type": "object", "properties": {"name": {"type": "string"}, "region": {"type": "string"}}},
            WAREHOUSE_SCHEMAS,
            True,
        ),
        (component_ref("Warehouse"), {"type": "object"}, WAREHOUSE_SCHEMAS, True),
        (component_ref("Warehouse"), {"not": {"type": "string"}}, WAREHOUSE_SCHEMAS, True),
        (
            component_ref("Warehouse"),
            {"anyOf": [inline_object("name"), {"type": "string"}]},
            WAREHOUSE_SCHEMAS,
            True,
        ),
        ({"type": "object"}, {"type": "object", "properties": {"name": {"type": "string"}}}, WAREHOUSE_SCHEMAS, True),
        ({"type": "integer"}, {"type": "integer"}, WAREHOUSE_SCHEMAS, True),
        (component_ref("Warehouse"), {"type": "integer"}, WAREHOUSE_SCHEMAS, False),
        ({"type": "integer"}, component_ref("Warehouse"), WAREHOUSE_SCHEMAS, False),
        ({"type": "integer"}, {"allOf": [component_ref("Warehouse")]}, WAREHOUSE_SCHEMAS, False),
        ({"type": "string"}, {"type": "integer"}, WAREHOUSE_SCHEMAS, False),
        ({"type": "integer"}, {"type": "number"}, WAREHOUSE_SCHEMAS, True),
        (inline_object("id", "name"), component_ref("Warehouse"), {"Warehouse": {"type": "string"}}, False),
        (
            inline_object("id", "name"),
            {"allOf": [component_ref("Warehouse")]},
            {"Warehouse": {"type": "string"}},
            False,
        ),
        (
            component_ref("Warehouse"),
            {"anyOf": [{"type": "string"}, {"type": "integer"}]},
            WAREHOUSE_SCHEMAS,
            False,
        ),
        (component_ref("Warehouse"), {"enum": ["north", "south"]}, WAREHOUSE_SCHEMAS, False),
        (component_ref("Warehouse"), {"not": {"type": "object"}}, WAREHOUSE_SCHEMAS, False),
        (
            component_ref("Warehouse"),
            {"type": "object", "properties": {"op": {"type": "string"}, "path": {"type": "string"}}},
            WAREHOUSE_SCHEMAS,
            False,
        ),
    ],
    ids=[
        "ref",
        "ref-output-into-ref-input-shared-field",
        "ref-output-into-ref-input-no-shared-field",
        "ref-output-into-all-of-ref-input-no-shared-field",
        "all-of-ref",
        "inline-list-into-ref",
        "inline-list-into-ref-no-shared-field",
        "inline-list-into-ref-to-any-value",
        "inline-shared-field",
        "any-object",
        "anything-but-a-scalar",
        "any-of-object-or-scalar",
        "fieldless-list",
        "scalar-list-into-scalar",
        "object-into-scalar",
        "scalar-list-into-objects",
        "scalar-list-into-all-of-ref-objects",
        "string-list-into-integers",
        "integer-list-into-numbers",
        "object-into-ref-scalar",
        "object-into-all-of-ref-scalar",
        "object-into-any-of-scalars",
        "object-into-enum-of-scalars",
        "object-into-anything-but-an-object",
        "inline-no-shared-field",
    ],
)
def test_top_level_array_body_takes_a_list_item_only_when_its_items_accept_it(
    ctx, list_items, items, schemas, takes_item
):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/warehouses": {
                **operation("get", "/warehouses", "200", {"type": "array", "items": list_items})["/warehouses"],
                **operation_with_body("post", "/warehouses", "200", {"type": "array", "items": items})["/warehouses"],
            }
        },
        components={"schemas": schemas},
    )
    link = [
        "#/paths/~1warehouses/get",
        "200",
        {
            "operationRef": "#/paths/~1warehouses/post",
            "x-schemathesis": {"is_inferred": True, "merge_body": True},
            "requestBody": ["$response.body#/*"],
        },
    ]
    assert inferred_links(graph) == ([link] if takes_item else [])


@pytest.mark.parametrize(
    ["paths", "expected"],
    [
        (
            {
                **operation(
                    "get",
                    "/warehouses/{id}",
                    "200",
                    {"type": "object", "properties": {"data": inline_object("id", "name")}},
                    [path_param("id")],
                ),
                **operation_with_body("post", "/warehouses", "200", {"type": "array", "items": inline_object("name")}),
            },
            [
                [
                    "#/paths/~1warehouses~1{id}/get",
                    "200",
                    {
                        "operationRef": "#/paths/~1warehouses/post",
                        "x-schemathesis": {"is_inferred": True, "merge_body": True},
                        "requestBody": ["$response.body#/data"],
                    },
                ]
            ],
        ),
        (
            {
                **operation(
                    "get",
                    "/depots/{depot_id}/warehouses",
                    "200",
                    {"type": "array", "items": inline_object("id", "name")},
                    [path_param("depot_id")],
                ),
                **operation_with_body("post", "/warehouses", "200", {"type": "array", "items": inline_object("name")}),
            },
            [
                [
                    "#/paths/~1depots~1{depot_id}~1warehouses/get",
                    "200",
                    {
                        "operationRef": "#/paths/~1warehouses/post",
                        "x-schemathesis": {"is_inferred": True, "merge_body": True},
                        "requestBody": ["$response.body#/*"],
                    },
                ]
            ],
        ),
        (
            {
                **operation(
                    "get",
                    "/depots/{depot_id}/warehouses/{id}",
                    "200",
                    {"type": "object", "properties": {"data": inline_object("id", "name")}},
                    [path_param("depot_id"), path_param("id")],
                ),
                **operation_with_body("post", "/warehouses", "200", {"type": "array", "items": inline_object("name")}),
            },
            [
                [
                    "#/paths/~1depots~1{depot_id}~1warehouses~1{id}/get",
                    "200",
                    {
                        "operationRef": "#/paths/~1warehouses/post",
                        "x-schemathesis": {"is_inferred": True, "merge_body": True},
                        "requestBody": ["$response.body#/data"],
                    },
                ]
            ],
        ),
        (
            {
                **operation(
                    "get",
                    "/warehouses/{id}",
                    "200",
                    {"type": "object", "properties": {"data": inline_object("id", "name")}},
                    [path_param("id")],
                ),
                **operation_with_body(
                    "post",
                    "/depots/{depot_id}/warehouses",
                    "200",
                    {"type": "array", "items": inline_object("name")},
                    parameters=[path_param("depot_id")],
                ),
            },
            [
                [
                    "#/paths/~1warehouses~1{id}/get",
                    "200",
                    {
                        "operationRef": "#/paths/~1depots~1{depot_id}~1warehouses/post",
                        "x-schemathesis": {"is_inferred": True, "merge_body": True},
                        "requestBody": ["$response.body#/data"],
                    },
                ]
            ],
        ),
        (
            {
                **operation("post", "/devices/import", "200", {"type": "array", "items": inline_object("mac", "name")}),
                **operation_with_body(
                    "post", "/assets/import", "200", {"type": "array", "items": inline_object("mac", "name")}
                ),
            },
            [],
        ),
        (
            {
                **operation("post", "/devices/import", "200", {"type": "array", "items": inline_object("mac", "name")}),
                **operation_with_body("post", "/assets/import", "200", {"type": "array", "items": {"type": "object"}}),
            },
            [],
        ),
        (
            {
                **operation(
                    "get",
                    "/depots/{depot_id}/warehouses",
                    "200",
                    {"type": "array", "items": inline_object("id", "name")},
                    [path_param("depot_id")],
                ),
                **operation_with_body("post", "/warehouses", "200", {"type": "array", "items": {"type": "object"}}),
            },
            [
                [
                    "#/paths/~1depots~1{depot_id}~1warehouses/get",
                    "200",
                    {
                        "operationRef": "#/paths/~1warehouses/post",
                        "x-schemathesis": {"is_inferred": True, "merge_body": True},
                        "requestBody": ["$response.body#/*"],
                    },
                ]
            ],
        ),
        (
            {
                **operation("get", "/jobs", "200", {"type": "array", "items": inline_object("id", "name")}),
                **operation_with_body(
                    "put",
                    "/jobs/{id}",
                    "200",
                    {"type": "array", "items": inline_object("id", "name", "size")},
                    parameters=[path_param("id")],
                ),
            },
            [
                [
                    "#/paths/~1jobs/get",
                    "200",
                    {
                        "operationRef": "#/paths/~1jobs~1{id}/put",
                        "x-schemathesis": {"is_inferred": True},
                        "parameters": {"path.id": "$response.body#/*/id"},
                    },
                ]
            ],
        ),
    ],
    ids=[
        "item-of-the-collection",
        "collection-under-a-parent",
        "item-of-the-collection-under-a-parent",
        "item-into-the-collection-under-a-parent",
        "same-action-on-another-collection",
        "any-object-into-the-same-action-on-another-collection",
        "any-object-from-the-collection-under-a-parent",
        "parent-collection",
    ],
)
def test_inline_array_items_take_a_whole_resource_only_from_their_own_collection(ctx, paths, expected):
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == expected


@pytest.mark.parametrize(
    ("producer", "producer_parameters", "consumer", "consumer_parameters", "is_linked"),
    [
        ("/warehouses/{id}/", ["id"], "/warehouses/", [], True),
        ("/depots/{depot_id}/warehouses/{id}/", ["depot_id", "id"], "/warehouses/", [], True),
        ("/warehouses/{id}/", ["id"], "/depots/{depot_id}/warehouses/", ["depot_id"], True),
        ("/devices/{id}/", ["id"], "/warehouses/", [], False),
    ],
    ids=[
        "item-of-the-collection",
        "item-of-the-collection-under-a-parent",
        "item-into-the-collection-under-a-parent",
        "item-of-another-collection",
    ],
)
def test_inline_array_items_take_a_whole_resource_from_their_own_collection_behind_trailing_slashes(
    ctx, producer, producer_parameters, consumer, consumer_parameters, is_linked
):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation(
                "get",
                producer,
                "200",
                {"type": "object", "properties": {"data": inline_object("id", "name")}},
                [path_param(name) for name in producer_parameters],
            ),
            **operation_with_body(
                "post",
                consumer,
                "200",
                {"type": "array", "items": inline_object("name")},
                parameters=[path_param(name) for name in consumer_parameters],
            ),
        },
    )
    expected = [
        [
            f"#/paths/{producer.replace('/', '~1')}/get",
            "200",
            {
                "operationRef": f"#/paths/{consumer.replace('/', '~1')}/post",
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
                "requestBody": ["$response.body#/data"],
            },
        ]
    ]
    assert inferred_links(graph) == (expected if is_linked else [])


def nested_object(name, schema):
    return {"type": "object", "properties": {name: schema}}


LINES_COMPONENTS = {"schemas": {"Lines": {"type": "array", "items": nested_object("warehouse_id", {"type": "string"})}}}
ALIASED_LINES_COMPONENTS = {"schemas": {**LINES_COMPONENTS["schemas"], "LinesAlias": component_ref("Lines")}}
RECURSIVE_LINES_COMPONENTS = {
    "schemas": {
        "Lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"warehouse_id": {"type": "string"}, "children": component_ref("Lines")},
            },
        }
    }
}


@pytest.mark.parametrize(
    ["body", "components", "expected"],
    [
        (
            nested_object("shipping", nested_object("address", nested_object("warehouse_id", {"type": "string"}))),
            {},
            {"shipping": {"address": {"warehouse_id": "$response.body#/id"}}},
        ),
        (
            nested_object(
                "shipping",
                nested_object("lines", {"type": "array", "items": nested_object("warehouse_id", {"type": "string"})}),
            ),
            {},
            {"shipping": {"lines": [{"warehouse_id": "$response.body#/id"}]}},
        ),
        (
            nested_object("lines", component_ref("Lines")),
            LINES_COMPONENTS,
            {"lines": [{"warehouse_id": "$response.body#/id"}]},
        ),
        (
            nested_object("lines", component_ref("LinesAlias")),
            ALIASED_LINES_COMPONENTS,
            {"lines": [{"warehouse_id": "$response.body#/id"}]},
        ),
        (
            nested_object("shipping", nested_object("lines", component_ref("Lines"))),
            LINES_COMPONENTS,
            {"shipping": {"lines": [{"warehouse_id": "$response.body#/id"}]}},
        ),
        (
            nested_object("lines", component_ref("Lines")),
            RECURSIVE_LINES_COMPONENTS,
            {"lines": [{"warehouse_id": "$response.body#/id", "children": [{"warehouse_id": "$response.body#/id"}]}]},
        ),
    ],
    ids=[
        "object-in-object",
        "array-in-object",
        "array-ref",
        "array-alias-ref",
        "array-ref-in-object",
        "recursive-array-ref",
    ],
)
def test_nested_body_fk_links_from_producer(ctx, body, components, expected):
    paths = {
        **operation("post", "/warehouses", "201", SCHEMA_WITH_ID, operation_id="createWarehouse"),
        **operation_with_body("post", "/orders", "201", body, operation_id="createOrder"),
    }
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1warehouses/post",
            "201",
            {
                "operationRef": "#/paths/~1orders/post",
                "requestBody": expected,
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


WAREHOUSE_LINE = nested_object("warehouse_id", {"type": "string"})
LINES_OR_NULL = {"anyOf": [{"type": "array", "items": WAREHOUSE_LINE}, {"type": "null"}]}
LINES_OR_NULL_COMPONENTS = {
    "schemas": {
        "Lines": {"type": ["array", "null"], "items": WAREHOUSE_LINE},
        "NullableLines": LINES_OR_NULL,
        "Described": {"description": "Order lines"},
    }
}
LINKED_LINES = [{"warehouse_id": "$response.body#/id"}]


@pytest.mark.parametrize(
    ["version", "lines", "components", "expected"],
    [
        ("3.0.2", {"type": "array", "nullable": True, "items": WAREHOUSE_LINE}, {}, LINKED_LINES),
        ("3.1.0", {"type": ["array", "null"], "items": WAREHOUSE_LINE}, {}, LINKED_LINES),
        ("3.1.0", component_ref("Lines"), LINES_OR_NULL_COMPONENTS, LINKED_LINES),
        (
            "3.1.0",
            {**component_ref("Described"), "type": "array", "items": WAREHOUSE_LINE},
            LINES_OR_NULL_COMPONENTS,
            LINKED_LINES,
        ),
        (
            "3.1.0",
            {**component_ref("Described"), "type": ["array", "null"], "items": WAREHOUSE_LINE},
            LINES_OR_NULL_COMPONENTS,
            LINKED_LINES,
        ),
        ("3.1.0", LINES_OR_NULL, {}, LINKED_LINES),
        ("3.1.0", component_ref("NullableLines"), LINES_OR_NULL_COMPONENTS, LINKED_LINES),
        ("3.1.0", {"allOf": [LINES_OR_NULL]}, {}, LINKED_LINES),
        ("3.1.0", {"allOf": [component_ref("NullableLines")]}, LINES_OR_NULL_COMPONENTS, LINKED_LINES),
        ("3.1.0", {"oneOf": [component_ref("Lines"), {"type": "null"}]}, LINES_COMPONENTS, LINKED_LINES),
        (
            "3.1.0",
            {"type": ["array", "null"], "items": nested_object("warehouse_ids", {"type": "array"})},
            {},
            [{"warehouse_ids": ["$response.body#/id"]}],
        ),
        (
            "3.1.0",
            {
                "anyOf": [
                    {
                        "type": "array",
                        "items": nested_object("warehouse_ids", {"anyOf": [{"type": "array"}, {"type": "null"}]}),
                    },
                    {"type": "null"},
                ]
            },
            {},
            [{"warehouse_ids": ["$response.body#/id"]}],
        ),
        ("3.1.0", {"anyOf": [WAREHOUSE_LINE, {"type": "null"}]}, {}, {"warehouse_id": "$response.body#/id"}),
        ("3.1.0", {"properties": {"warehouse_id": {"type": "string"}}}, {}, {"warehouse_id": "$response.body#/id"}),
    ],
    ids=[
        "nullable",
        "array-or-null",
        "array-or-null-ref",
        "array-next-to-ref",
        "array-or-null-next-to-ref",
        "any-of-array-or-null",
        "any-of-array-or-null-ref",
        "any-of-array-or-null-all-of",
        "any-of-array-or-null-all-of-ref",
        "one-of-ref-or-null",
        "plural-ids-in-array-or-null",
        "plural-ids-any-of-array-or-null",
        "any-of-object-or-null",
        "untyped-object",
    ],
)
@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "nested"])
def test_nested_body_fk_links_through_nullable_array(ctx, version, lines, components, expected, nested):
    body = lines
    if nested:
        body, expected = nested_object("lines", lines), {"lines": expected}
    paths = {
        **operation("post", "/warehouses", "201", SCHEMA_WITH_ID, operation_id="createWarehouse"),
        **operation_with_body("post", "/orders", "201", body, operation_id="createOrder"),
    }
    _, graph = analyze_dependencies(ctx, paths, version=version, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1warehouses/post",
            "201",
            {
                "operationRef": "#/paths/~1orders/post",
                "requestBody": expected,
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


# Open API 3.0 ignores keywords next to `$ref`.
@pytest.mark.parametrize(("version", "is_linked"), [("3.1.0", True), ("3.0.2", False)], ids=["applied", "ignored"])
def test_body_fk_next_to_reference(ctx, version, is_linked):
    paths = {
        **operation("post", "/warehouses", "201", SCHEMA_WITH_ID, operation_id="createWarehouse"),
        **operation_with_body("post", "/orders", "201", {**component_ref("Order"), **WAREHOUSE_LINE}),
    }
    order = nested_object("note", {"type": "string"})
    _, graph = analyze_dependencies(ctx, paths, version=version, components={"schemas": {"Order": order}})
    link = [
        "#/paths/~1warehouses/post",
        "201",
        {
            "operationRef": "#/paths/~1orders/post",
            "requestBody": {"warehouse_id": "$response.body#/id"},
            "x-schemathesis": {"is_inferred": True, "merge_body": True},
        },
    ]
    assert inferred_links(graph) == ([link] if is_linked else [])


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
@pytest.mark.parametrize(
    ["alternative", "pointer"],
    [
        (SCHEMA_WITH_ID, "/id"),
        ({**SCHEMA_WITH_ID, "type": ["object", "null"]}, "/id"),
        ({"type": ["array", "null"], "items": SCHEMA_WITH_ID}, "/*/id"),
    ],
    ids=["object", "object-or-null", "array-or-null"],
)
def test_links_from_response_next_to_primitive_type_list(ctx, keyword, alternative, pointer):
    schema = {keyword: [{"type": ["string", "null"]}, alternative]}
    paths = {
        **operation("post", "/warehouses", "201", schema, operation_id="createWarehouse"),
        **operation("get", "/warehouses/{warehouse_id}", "200", SCHEMA_WITH_ID, [path_param("warehouse_id")]),
    }
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0")
    assert inferred_links(graph) == [
        [
            "#/paths/~1warehouses/post",
            "201",
            {
                "operationRef": "#/paths/~1warehouses~1{warehouse_id}/get",
                "parameters": {"path.warehouse_id": f"$response.body#{pointer}"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_nested_body_fk_links_from_producer_next_to_boolean_schema_reference(ctx):
    body = nested_object(
        "shipping", {"allOf": [component_ref("Any"), nested_object("warehouse_id", {"type": "string"})]}
    )
    paths = {
        **operation("post", "/warehouses", "201", SCHEMA_WITH_ID, operation_id="createWarehouse"),
        **operation_with_body("post", "/orders", "201", body, operation_id="createOrder"),
    }
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components={"schemas": {"Any": True}})
    assert inferred_links(graph) == [
        [
            "#/paths/~1warehouses/post",
            "201",
            {
                "operationRef": "#/paths/~1orders/post",
                "requestBody": {"shipping": {"warehouse_id": "$response.body#/id"}},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


CUSTOMER_IDS = {"type": "array", "items": {"type": "integer"}}
CUSTOMER_IDS_OR_NULL = {"anyOf": [CUSTOMER_IDS, {"type": "null"}]}
CUSTOMER_COMPONENTS = {
    "schemas": {
        "Customer": {"type": "object", "properties": {"id": {"type": "integer"}}},
        "CustomerIds": CUSTOMER_IDS,
        "RecursiveId": {"type": "integer", "allOf": [component_ref("RecursiveId")]},
        "CustomerIdsOrNull": {"anyOf": [component_ref("CustomerIds"), {"type": "null"}]},
        "CustomerKey": {"type": "object", "properties": {"customer_id": {"type": "integer"}}},
        "RecursiveIdsOrNull": {"anyOf": [component_ref("RecursiveIdsOrNull"), {"type": "null"}]},
    }
}
CREATE_CUSTOMER = operation("post", "/customers", "201", component_ref("Customer"))
CREATED_CUSTOMER_TO_READ = [
    "#/paths/~1customers/post",
    "201",
    {
        "operationRef": "#/paths/~1customers~1{id}/get",
        "parameters": {"path.id": "$response.body#/id"},
        "x-schemathesis": {"is_inferred": True},
    },
]


def order_to_customer(pointer):
    return [
        "#/paths/~1orders~1{order_id}/get",
        "200",
        {
            "operationRef": "#/paths/~1customers~1{id}/get",
            "parameters": {"path.id": f"$response.body#{pointer}"},
            "x-schemathesis": {"is_inferred": True},
        },
    ]


@pytest.mark.parametrize(
    ["order", "expected"],
    [
        ({"customer_id": CUSTOMER_IDS}, [CREATED_CUSTOMER_TO_READ]),
        ({"customer_id": component_ref("CustomerIds")}, [CREATED_CUSTOMER_TO_READ]),
        ({"customer_id": {"type": ["array", "null"], "items": {"type": "integer"}}}, [CREATED_CUSTOMER_TO_READ]),
        ({"shipping": nested_object("customer_id", CUSTOMER_IDS)}, [CREATED_CUSTOMER_TO_READ]),
        ({"shipping": nested_object("customer_id", component_ref("CustomerIds"))}, [CREATED_CUSTOMER_TO_READ]),
        ({"customer_id": {"allOf": [CUSTOMER_IDS]}}, [CREATED_CUSTOMER_TO_READ]),
        ({"customer_id": {"allOf": [component_ref("CustomerIds")]}}, [CREATED_CUSTOMER_TO_READ]),
        ({"shipping": nested_object("customer_id", {"allOf": [CUSTOMER_IDS]})}, [CREATED_CUSTOMER_TO_READ]),
        (
            {"shipping": nested_object("customer_id", {"allOf": [component_ref("CustomerIds")]})},
            [CREATED_CUSTOMER_TO_READ],
        ),
        ({"customer_ids": CUSTOMER_IDS}, [CREATED_CUSTOMER_TO_READ, order_to_customer("/customer_ids/*")]),
        (
            {"shipping": nested_object("customer_ids", CUSTOMER_IDS)},
            [CREATED_CUSTOMER_TO_READ, order_to_customer("/shipping/customer_ids/*")],
        ),
        ({"customer_id": {"type": "integer"}}, [CREATED_CUSTOMER_TO_READ, order_to_customer("/customer_id")]),
        (
            {"shipping": nested_object("customer_id", {"type": "integer"})},
            [CREATED_CUSTOMER_TO_READ, order_to_customer("/shipping/customer_id")],
        ),
        (
            {"shipping": nested_object("customer_id", component_ref("Missing"))},
            [CREATED_CUSTOMER_TO_READ, order_to_customer("/shipping/customer_id")],
        ),
        ({"customer_id": component_ref("RecursiveId")}, [CREATED_CUSTOMER_TO_READ, order_to_customer("/customer_id")]),
        ({"customer_id": CUSTOMER_IDS_OR_NULL}, [CREATED_CUSTOMER_TO_READ]),
        ({"customer_id": {"oneOf": [CUSTOMER_IDS, {"type": "null"}]}}, [CREATED_CUSTOMER_TO_READ]),
        ({"customer_id": component_ref("CustomerIdsOrNull")}, [CREATED_CUSTOMER_TO_READ]),
        ({"shipping": nested_object("customer_id", CUSTOMER_IDS_OR_NULL)}, [CREATED_CUSTOMER_TO_READ]),
        (
            {"customer_id": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
            [CREATED_CUSTOMER_TO_READ, order_to_customer("/customer_id")],
        ),
        (
            {"customer_id": {"oneOf": [CUSTOMER_IDS, {"type": "integer"}]}},
            [CREATED_CUSTOMER_TO_READ, order_to_customer("/customer_id")],
        ),
        (
            {"shipping": nested_object("customer_id", {"anyOf": [{"type": "integer"}, {"type": "null"}]})},
            [CREATED_CUSTOMER_TO_READ, order_to_customer("/shipping/customer_id")],
        ),
        ({"customer_id": {"type": "object", "properties": {"name": {"type": "string"}}}}, [CREATED_CUSTOMER_TO_READ]),
        (
            {"customer_id": component_ref("CustomerKey")},
            [CREATED_CUSTOMER_TO_READ, order_to_customer("/customer_id/customer_id")],
        ),
        ({"shipping": nested_object("customer_id", component_ref("CustomerKey"))}, [CREATED_CUSTOMER_TO_READ]),
    ],
    ids=[
        "array",
        "array-ref",
        "nullable-array",
        "nested-array",
        "nested-array-ref",
        "array-all-of",
        "array-all-of-ref",
        "nested-array-all-of",
        "nested-array-all-of-ref",
        "plural-array",
        "nested-plural-array",
        "integer",
        "nested-integer",
        "nested-unresolvable-ref",
        "recursive-ref",
        "any-of-array-or-null",
        "one-of-array-or-null",
        "any-of-ref",
        "nested-any-of-array-or-null",
        "any-of-integer-or-null",
        "one-of-array-or-integer",
        "nested-any-of-integer-or-null",
        "object",
        "object-ref",
        "nested-object-ref",
    ],
)
def test_singular_fk_response_field_holding_an_array_or_object_does_not_fill_scalar_parameters(ctx, order, expected):
    paths = {
        **CREATE_CUSTOMER,
        **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id", "integer")]),
        **operation(
            "get",
            "/orders/{order_id}",
            "200",
            {"type": "object", "properties": order},
            [path_param("order_id", "integer")],
        ),
    }
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=CUSTOMER_COMPONENTS)
    assert inferred_links(graph) == expected


@pytest.mark.parametrize(
    ["common_schemas", "root_schemas", "expected"],
    [
        (
            {"CustomerId": {"anyOf": [component_ref("Ids"), {"type": "null"}]}, "Ids": CUSTOMER_IDS},
            {},
            [CREATED_CUSTOMER_TO_READ],
        ),
        (
            {"CustomerId": {"anyOf": [component_ref("Ids"), {"type": "null"}]}, "Ids": CUSTOMER_IDS},
            {"Ids": {"type": "integer"}},
            [CREATED_CUSTOMER_TO_READ],
        ),
        (
            {"CustomerId": {"anyOf": [component_ref("Id"), {"type": "null"}]}, "Id": {"type": "integer"}},
            {"Id": CUSTOMER_IDS},
            [CREATED_CUSTOMER_TO_READ, order_to_customer("/customer_id")],
        ),
    ],
    ids=["array-or-null", "array-or-null-shadowed-by-integer", "integer-or-null-shadowed-by-array"],
)
def test_fk_response_field_alternatives_in_other_file_resolve_from_that_file(
    ctx, common_schemas, root_schemas, expected
):
    ctx.makefile({"components": {"schemas": common_schemas}}, filename="common")
    order = {"type": "object", "properties": {"customer_id": ref("common.json#/components/schemas/CustomerId")}}
    root = ctx.openapi.write_schema(
        {
            **CREATE_CUSTOMER,
            **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id", "integer")]),
            **operation("get", "/orders/{order_id}", "200", order, [path_param("order_id", "integer")]),
        },
        version="3.1.0",
        components={"schemas": {"Customer": CUSTOMER_COMPONENTS["schemas"]["Customer"], **root_schemas}},
    )
    assert inferred_links(analyze(schemathesis.openapi.from_path(str(root)))) == expected


LISTED_CUSTOMER_TO_READ = [
    "#/paths/~1customers/get",
    "200",
    {
        "operationRef": "#/paths/~1customers~1{id}/get",
        "parameters": {"path.id": "$response.body#/*/id"},
        "x-schemathesis": {"is_inferred": True},
    },
]

READ_CUSTOMER_TO_LIST = [
    "#/paths/~1customers~1{id}/get",
    "200",
    {
        "operationRef": "#/paths/~1customers/get",
        "parameters": {"query.ids": "$response.body#/id"},
        "x-schemathesis": {"is_inferred": True},
    },
]


def order_to_listed_customers(pointer):
    return [
        "#/paths/~1orders~1{order_id}/get",
        "200",
        {
            "operationRef": "#/paths/~1customers/get",
            "parameters": {"query.ids": f"$response.body#{pointer}"},
            "x-schemathesis": {"is_inferred": True},
        },
    ]


@pytest.mark.parametrize(
    ["order", "ids", "expected"],
    [
        ({"customer_id": CUSTOMER_IDS}, CUSTOMER_IDS, [order_to_listed_customers("/customer_id")]),
        ({"customer_id": CUSTOMER_IDS}, component_ref("CustomerIds"), [order_to_listed_customers("/customer_id")]),
        ({"customer_id": CUSTOMER_IDS}, {"allOf": [CUSTOMER_IDS]}, [order_to_listed_customers("/customer_id")]),
        (
            {"customer_id": CUSTOMER_IDS},
            {"allOf": [component_ref("CustomerIds")]},
            [order_to_listed_customers("/customer_id")],
        ),
        (
            {"customer_id": CUSTOMER_IDS},
            {"type": ["array", "string"], "items": {"type": "integer"}},
            [order_to_listed_customers("/customer_id")],
        ),
        (
            {"shipping": nested_object("customer_id", CUSTOMER_IDS)},
            CUSTOMER_IDS,
            [order_to_listed_customers("/shipping/customer_id")],
        ),
        (
            {"customer_id": CUSTOMER_IDS},
            {"anyOf": [CUSTOMER_IDS, {"type": "null"}]},
            [order_to_listed_customers("/customer_id")],
        ),
        (
            {"customer_id": CUSTOMER_IDS},
            {"oneOf": [CUSTOMER_IDS, {"type": "integer"}]},
            [order_to_listed_customers("/customer_id")],
        ),
        (
            {"customer_id": CUSTOMER_IDS},
            {"anyOf": [component_ref("CustomerIds"), {"type": "string"}]},
            [order_to_listed_customers("/customer_id")],
        ),
        (
            {"customer_id": CUSTOMER_IDS},
            component_ref("CustomerIdsOrNull"),
            [order_to_listed_customers("/customer_id")],
        ),
        ({"customer_id": CUSTOMER_IDS}, {"type": "integer"}, []),
        ({"customer_id": CUSTOMER_IDS}, {"anyOf": [{"type": "integer"}, {"type": "null"}]}, []),
        ({"customer_id": CUSTOMER_IDS}, {"type": "integer", "oneOf": [CUSTOMER_IDS, {"type": "integer"}]}, []),
        ({"customer_id": CUSTOMER_IDS}, component_ref("RecursiveIdsOrNull"), []),
        ({"customer_id": CUSTOMER_IDS}, {}, []),
        ({"customer_id": CUSTOMER_IDS}, True, []),
        ({"shipping": nested_object("customer_id", CUSTOMER_IDS)}, {"type": "integer"}, []),
        (
            {"customer_ids": CUSTOMER_IDS},
            CUSTOMER_IDS,
            [order_to_listed_customers("/customer_ids/*"), order_to_customer("/customer_ids/*")],
        ),
        ({"customer_id": CUSTOMER_IDS_OR_NULL}, CUSTOMER_IDS, [order_to_listed_customers("/customer_id")]),
    ],
    ids=[
        "array",
        "array-ref",
        "array-all-of",
        "array-all-of-ref",
        "array-or-string",
        "nested-array",
        "any-of-array-or-null",
        "one-of-array-or-integer",
        "any-of-array-ref-or-string",
        "any-of-ref",
        "scalar",
        "any-of-without-array",
        "integer-with-array-one-of",
        "recursive-any-of",
        "untyped",
        "boolean",
        "nested-scalar",
        "plural-array",
        "source-any-of-array-or-null",
    ],
)
def test_singular_fk_response_field_holding_an_array_fills_array_parameters(ctx, order, ids, expected):
    paths = {
        **operation(
            "get",
            "/customers",
            "200",
            {"type": "array", "items": component_ref("Customer")},
            [ctx.openapi.parameter("query", "ids", ids, required=None)],
        ),
        **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id", "integer")]),
        **operation(
            "get",
            "/orders/{order_id}",
            "200",
            {"type": "object", "properties": order},
            [path_param("order_id", "integer")],
        ),
    }
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=CUSTOMER_COMPONENTS)
    assert inferred_links(graph) == [LISTED_CUSTOMER_TO_READ, READ_CUSTOMER_TO_LIST, *expected]


def customer_to_order(body):
    return [
        "#/paths/~1customers/post",
        "201",
        {
            "operationRef": "#/paths/~1orders/post",
            "requestBody": body,
            "x-schemathesis": {"is_inferred": True, "merge_body": True},
        },
    ]


@pytest.mark.parametrize(
    ["body", "expected"],
    [
        (nested_object("customer_id", CUSTOMER_IDS), []),
        (nested_object("customer_id", component_ref("CustomerIds")), []),
        (nested_object("customer_id", {"allOf": [CUSTOMER_IDS]}), []),
        (nested_object("customer_id", {"allOf": [component_ref("CustomerIds")]}), []),
        (nested_object("customer_id", CUSTOMER_IDS_OR_NULL), []),
        (nested_object("customer_id", component_ref("CustomerIdsOrNull")), []),
        (nested_object("customer_id", {"allOf": [CUSTOMER_IDS_OR_NULL]}), []),
        (nested_object("customer_id", {"allOf": [component_ref("CustomerIdsOrNull")]}), []),
        (
            nested_object("customer_id", {"anyOf": [CUSTOMER_IDS, {"type": "integer"}]}),
            [customer_to_order({"customer_id": "$response.body#/id"})],
        ),
        (
            nested_object("customer_id", {"type": "integer"}),
            [customer_to_order({"customer_id": "$response.body#/id"})],
        ),
        (
            nested_object("customer_id", component_ref("RecursiveId")),
            [customer_to_order({"customer_id": "$response.body#/id"})],
        ),
        (nested_object("shipping", nested_object("customer_id", CUSTOMER_IDS)), []),
        (nested_object("shipping", nested_object("customer_id", component_ref("CustomerIds"))), []),
        (nested_object("shipping", nested_object("customer_id", {"allOf": [CUSTOMER_IDS]})), []),
        (nested_object("shipping", nested_object("customer_id", {"allOf": [component_ref("CustomerIds")]})), []),
        (nested_object("shipping", nested_object("customer_id", CUSTOMER_IDS_OR_NULL)), []),
        (nested_object("shipping", nested_object("customer_id", component_ref("CustomerIdsOrNull"))), []),
        (
            nested_object(
                "lines",
                {
                    "anyOf": [
                        {"type": "array", "items": nested_object("customer_id", CUSTOMER_IDS_OR_NULL)},
                        {"type": "null"},
                    ]
                },
            ),
            [],
        ),
        (
            nested_object("shipping", nested_object("customer_id", {"anyOf": [CUSTOMER_IDS, {"type": "integer"}]})),
            [customer_to_order({"shipping": {"customer_id": "$response.body#/id"}})],
        ),
        (
            nested_object("shipping", nested_object("customer_id", {"type": "integer"})),
            [customer_to_order({"shipping": {"customer_id": "$response.body#/id"}})],
        ),
    ],
    ids=[
        "array",
        "array-ref",
        "array-all-of",
        "array-all-of-ref",
        "any-of-array-or-null",
        "any-of-array-or-null-ref",
        "any-of-array-or-null-all-of",
        "any-of-array-or-null-all-of-ref",
        "any-of-array-or-integer",
        "integer",
        "recursive-ref",
        "nested-array",
        "nested-array-ref",
        "nested-array-all-of",
        "nested-array-all-of-ref",
        "nested-any-of-array-or-null",
        "nested-any-of-array-or-null-ref",
        "any-of-array-or-null-in-nullable-array",
        "nested-any-of-array-or-integer",
        "nested-integer",
    ],
)
def test_singular_fk_body_field_holding_an_array_gets_no_link(ctx, body, expected):
    paths = {**CREATE_CUSTOMER, **operation_with_body("post", "/orders", "201", body)}
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=CUSTOMER_COMPONENTS)
    assert inferred_links(graph) == expected


@pytest.mark.parametrize(
    ["body", "expected"],
    [
        (nested_object("customer_ids", CUSTOMER_IDS), {"customer_ids": ["$response.body#/id"]}),
        (nested_object("customer_ids", component_ref("CustomerIds")), {"customer_ids": ["$response.body#/id"]}),
        (nested_object("customer_ids", {"allOf": [CUSTOMER_IDS]}), {"customer_ids": ["$response.body#/id"]}),
        (
            nested_object("customer_ids", {"allOf": [component_ref("CustomerIds")]}),
            {"customer_ids": ["$response.body#/id"]},
        ),
        (
            nested_object("customer_ids", {"type": ["array", "null"], "items": {"type": "integer"}}),
            {"customer_ids": ["$response.body#/id"]},
        ),
        (nested_object("customer_ids", CUSTOMER_IDS_OR_NULL), {"customer_ids": ["$response.body#/id"]}),
        (nested_object("customer_ids", component_ref("CustomerIdsOrNull")), {"customer_ids": ["$response.body#/id"]}),
        (
            nested_object("customer_ids", {"oneOf": [CUSTOMER_IDS, {"type": "null"}]}),
            {"customer_ids": ["$response.body#/id"]},
        ),
        (nested_object("customerIds", CUSTOMER_IDS), {"customerIds": ["$response.body#/id"]}),
        (
            nested_object("shipping", nested_object("customer_ids", CUSTOMER_IDS)),
            {"shipping": {"customer_ids": ["$response.body#/id"]}},
        ),
        (
            nested_object("shipping", nested_object("customer_ids", component_ref("CustomerIds"))),
            {"shipping": {"customer_ids": ["$response.body#/id"]}},
        ),
        (
            nested_object("shipping", nested_object("customer_ids", {"allOf": [CUSTOMER_IDS]})),
            {"shipping": {"customer_ids": ["$response.body#/id"]}},
        ),
        (
            nested_object("shipping", nested_object("customer_ids", {"allOf": [component_ref("CustomerIds")]})),
            {"shipping": {"customer_ids": ["$response.body#/id"]}},
        ),
        (
            nested_object("shipping", nested_object("customer_ids", CUSTOMER_IDS_OR_NULL)),
            {"shipping": {"customer_ids": ["$response.body#/id"]}},
        ),
        (
            nested_object("shipping", nested_object("customer_ids", {"allOf": [component_ref("CustomerIdsOrNull")]})),
            {"shipping": {"customer_ids": ["$response.body#/id"]}},
        ),
        (
            nested_object("lines", {"type": "array", "items": nested_object("customer_ids", CUSTOMER_IDS)}),
            {"lines": [{"customer_ids": ["$response.body#/id"]}]},
        ),
        (nested_object("customer_ids", {"type": "integer"}), {"customer_ids": "$response.body#/id"}),
        (
            nested_object("customer_ids", {"anyOf": [CUSTOMER_IDS, {"type": "integer"}]}),
            {"customer_ids": "$response.body#/id"},
        ),
        (
            nested_object("shipping", nested_object("customer_ids", {"type": "integer"})),
            {"shipping": {"customer_ids": "$response.body#/id"}},
        ),
        (
            nested_object("customer_ids", {"type": "array", "items": {"description": "Customer"}}),
            {"customer_ids": ["$response.body#/id"]},
        ),
        (
            nested_object("customer_ids", {"type": "array", "items": {"type": "number"}}),
            {"customer_ids": ["$response.body#/id"]},
        ),
    ],
    ids=[
        "array",
        "array-ref",
        "array-all-of",
        "array-all-of-ref",
        "nullable-array",
        "any-of-array-or-null",
        "any-of-array-or-null-ref",
        "one-of-array-or-null",
        "camel-case-array",
        "nested-array",
        "nested-array-ref",
        "nested-array-all-of",
        "nested-array-all-of-ref",
        "nested-any-of-array-or-null",
        "nested-any-of-array-or-null-all-of-ref",
        "array-item-array",
        "integer",
        "array-or-integer",
        "nested-integer",
        "untyped-items",
        "number-items",
    ],
)
def test_plural_fk_body_field_holding_an_array_takes_one_identifier_as_its_item(ctx, body, expected):
    paths = {**CREATE_CUSTOMER, **operation_with_body("post", "/orders", "201", body)}
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=CUSTOMER_COMPONENTS)
    assert inferred_links(graph) == [customer_to_order(expected)]


@pytest.mark.parametrize(
    ("media_type", "expected"),
    [("application/json", False), ("application/x-www-form-urlencoded", True), ("multipart/form-data", True)],
    ids=["json", "urlencoded", "multipart"],
)
def test_form_field_takes_identifiers_of_any_type(ctx, media_type, expected):
    orders = operation("post", "/orders", "201")
    orders["/orders"]["post"]["requestBody"] = ctx.openapi.request_body(
        nested_object("customer_ids", CUSTOMER_IDS), media_type=media_type, required=None
    )
    paths = {**operation("post", "/customers", "201", {"type": "string"}), **orders}
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0")
    link = customer_to_order({"customer_ids": ["$response.body#"]})
    assert inferred_links(graph) == ([link] if expected else [])


# Both schemas name the same resource, yet only one of them returns integer ids.
@pytest.mark.parametrize("integer_first", [False, True], ids=["string-first", "integer-first"])
def test_body_field_takes_identifiers_by_the_types_each_response_declares(ctx, integer_first):
    customers = {
        **operation("get", "/customers/{customerId}", "200", component_ref("Customer"), [path_param("customerId")]),
        **operation(
            "get",
            "/stores/{storeId}/visits",
            "200",
            nested_object("customers", {"type": "array", "items": component_ref("CustomerDTO")}),
            [path_param("storeId")],
        ),
    }
    if integer_first:
        customers = dict(reversed(customers.items()))
    paths = {**customers, **operation_with_body("post", "/orders", "201", nested_object("customer_ids", CUSTOMER_IDS))}
    components = {
        "schemas": {
            "Customer": {"type": "object", "properties": {"id": {"type": "string"}}},
            "CustomerDTO": {"type": "object", "properties": {"id": {"type": "integer"}}},
        }
    }
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1stores~1{storeId}~1visits/get",
            "200",
            {
                "operationRef": "#/paths/~1customers~1{customerId}/get",
                "parameters": {"path.customerId": "$response.body#/customers/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1stores~1{storeId}~1visits/get",
            "200",
            {
                "operationRef": "#/paths/~1orders/post",
                "requestBody": {"customer_ids": ["$response.body#/customers/*/id"]},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ],
    ]


CUSTOMER_REFERENCE = {"type": "object", "properties": {"id": {"type": "integer"}}}
CUSTOMER_REFERENCES = {"type": "array", "items": CUSTOMER_REFERENCE}


BY_KEY = {"type": "object", "properties": {"customer_id": {"type": "string"}, "key": {"type": "string"}}}
BY_ID = {"type": "object", "properties": {"customer_id": {"type": "integer"}, "note": {"type": "string"}}}
BY_NAME = {"type": "object", "properties": {"customer_id": {"type": "string"}, "name": {"type": "string"}}}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (nested_object("customer_ids", CUSTOMER_REFERENCES), None),
        (nested_object("customer_ids", {"type": "array", "items": {"properties": {"id": {"type": "integer"}}}}), None),
        (nested_object("customer_ids", {"type": "array", "items": component_ref("CustomerReference")}), None),
        (
            nested_object("customer_ids", {"type": "array", "items": {"allOf": [component_ref("CustomerReference")]}}),
            None,
        ),
        (nested_object("customer_ids", component_ref("CustomerReferences")), None),
        (nested_object("customer_ids", {"anyOf": [CUSTOMER_REFERENCES, {"type": "null"}]}), None),
        (nested_object("shipping", nested_object("customer_ids", CUSTOMER_REFERENCES)), None),
        (nested_object("lines", {"type": "array", "items": nested_object("customer_ids", CUSTOMER_REFERENCES)}), None),
        (nested_object("customer_id", CUSTOMER_REFERENCE), None),
        (nested_object("customer_id", component_ref("CustomerReference")), None),
        (nested_object("shipping", nested_object("customer_id", component_ref("CustomerReference"))), None),
        (nested_object("customer_id", {"type": "integer"}), {"customer_id": "$response.body#/id"}),
        (nested_object("customer_id", {"anyOf": [{"type": "string"}, {"type": "null"}]}), None),
        (nested_object("customer_id", {"anyOf": [component_ref("CustomerReference"), {"type": "null"}]}), None),
        (
            nested_object("customer_id", {"anyOf": [{"type": "integer"}, {"type": "null"}]}),
            {"customer_id": "$response.body#/id"},
        ),
        ({"oneOf": [BY_KEY, BY_ID]}, {"customer_id": "$response.body#/id"}),
        ({"oneOf": [BY_ID, BY_KEY]}, {"customer_id": "$response.body#/id"}),
        ({"anyOf": [BY_KEY, BY_NAME]}, None),
        (nested_object("customer_id", component_ref("RecursiveKey")), {"customer_id": "$response.body#/id"}),
    ],
    ids=[
        "array",
        "untyped-object-items",
        "ref-items",
        "all-of-ref-items",
        "array-ref",
        "nullable-array",
        "nested-array",
        "array-item-array",
        "object",
        "object-ref",
        "nested-object-ref",
        "integer",
        "nullable-string",
        "nullable-object-ref",
        "nullable-integer",
        "string-branch-first",
        "integer-branch-first",
        "string-branches",
        "recursive-alternative",
    ],
)
def test_fk_body_field_takes_identifiers_its_type_accepts(ctx, body, expected):
    paths = {**CREATE_CUSTOMER, **operation_with_body("post", "/orders", "201", body)}
    components = {
        "schemas": {
            **CUSTOMER_COMPONENTS["schemas"],
            "CustomerReference": CUSTOMER_REFERENCE,
            "CustomerReferences": {"type": "array", "items": component_ref("CustomerReference")},
            "RecursiveKey": {"anyOf": [component_ref("RecursiveKey"), {"type": "string"}]},
        }
    }
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=components)
    assert inferred_links(graph) == ([] if expected is None else [customer_to_order(expected)])


@pytest.mark.parametrize(
    ("customer_id", "expected"),
    [({"type": ["string", "null"]}, False), ({"type": ["integer", "null"]}, True), ({"type": "integer"}, True)],
    ids=["nullable-string", "nullable-integer", "integer"],
)
def test_nullable_identifier_fills_only_fields_taking_its_type(ctx, customer_id, expected):
    customer = {"type": "object", "properties": {"id": {"type": ["integer", "null"]}}}
    paths = {
        **operation("post", "/customers", "201", customer),
        **operation_with_body("post", "/orders", "201", nested_object("customer_id", customer_id)),
    }
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0")
    link = customer_to_order({"customer_id": "$response.body#/id"})
    assert inferred_links(graph) == ([link] if expected else [])


KIT_OPTION = nested_object("option", nested_object("option_id", {"type": "integer"}))
ADD_KIT_OPTION = operation_with_body("post", "/kits/options/add", "200", KIT_OPTION, {"type": "integer"})
CATALOG_FIELD = nested_object("field", nested_object("field_id", {"type": "integer"}))
UPDATE_CATALOG_FIELD = operation_with_body(
    "put", "/catalog/fields/{fieldCode}", "200", CATALOG_FIELD, {"type": "integer"}, [path_param("fieldCode")]
)
OPTION_KEYS = [path_param("sku"), path_param("optionId", "integer")]
ADD_KIT_OPTION_REF = operation_with_body(
    "post", "/kits/options/add", "200", nested_object("option", component_ref("KitOption")), {"type": "integer"}
)
OPTION_SCHEMAS = {
    "schemas": {
        "KitOption": nested_object("option_id", {"type": "integer"}),
        "CustomOption": nested_object("option_id", {"type": "integer"}),
    }
}


# Collections under different parents share the name of their items, yet each one keys its own items.
@pytest.mark.parametrize(
    ("producer", "consumer", "expected"),
    [
        (
            operation_with_body(
                "put",
                "/kits/options/{optionId}",
                "200",
                KIT_OPTION,
                {"type": "integer"},
                [path_param("optionId", "integer")],
            ),
            ADD_KIT_OPTION,
            {"option": {"option_id": "$response.body#"}},
        ),
        (
            operation_with_body("post", "/options", "200", KIT_OPTION, {"type": "integer"}),
            ADD_KIT_OPTION,
            {"option": {"option_id": "$response.body#"}},
        ),
        (
            operation_with_body(
                "post", "/kits/{kitId}/options", "200", KIT_OPTION, {"type": "integer"}, [path_param("kitId")]
            ),
            ADD_KIT_OPTION,
            {"option": {"option_id": "$response.body#"}},
        ),
        (
            operation_with_body(
                "post", "/variants/{sku}/options", "200", KIT_OPTION, {"type": "integer"}, [path_param("sku")]
            ),
            ADD_KIT_OPTION,
            None,
        ),
        (
            operation_with_body("post", "/products/options", "200", KIT_OPTION, {"type": "integer"}),
            ADD_KIT_OPTION,
            None,
        ),
        (
            operation_with_body(
                "post", "/variants/{sku}/options", "200", KIT_OPTION, {"type": "integer"}, [path_param("sku")]
            ),
            operation_with_body("post", "/carts", "200", KIT_OPTION, {"type": "integer"}),
            {"option": {"option_id": "$response.body#"}},
        ),
        (
            operation("post", "/kits/{sku}/links/{optionId}", "200", parameters=OPTION_KEYS),
            ADD_KIT_OPTION,
            {"option": {"option_id": "$request.path.optionId"}},
        ),
        (
            {
                **operation("post", "/variants/{sku}/links/{optionId}", "200", parameters=OPTION_KEYS),
                **operation("get", "/variants/{sku}/options", "200", parameters=[path_param("sku")]),
            },
            ADD_KIT_OPTION,
            None,
        ),
        (
            operation("post", "/variants/{sku}/links/{optionId}", "200", parameters=OPTION_KEYS),
            ADD_KIT_OPTION,
            {"option": {"option_id": "$request.path.optionId"}},
        ),
        (
            operation("post", "/catalog/fields", "200", {"type": "integer"}),
            UPDATE_CATALOG_FIELD,
            {"field": {"field_id": "$response.body#"}},
        ),
        (operation("post", "/catalog/field-sets/fields", "200", {"type": "integer"}), UPDATE_CATALOG_FIELD, None),
        (
            operation_with_body(
                "post",
                "/products/options",
                "200",
                nested_object("option", component_ref("KitOption")),
                {"type": "integer"},
            ),
            ADD_KIT_OPTION_REF,
            {"option": {"option_id": "$response.body#"}},
        ),
        (
            operation_with_body(
                "post",
                "/products/options",
                "200",
                nested_object("option", component_ref("CustomOption")),
                {"type": "integer"},
            ),
            ADD_KIT_OPTION_REF,
            None,
        ),
    ],
    ids=[
        "same-collection",
        "collection-nested-under-a-parent",
        "collection-of-one-parent",
        "collection-under-another-parent",
        "collection-under-another-prefix",
        "consumer-naming-no-collection",
        "key-under-the-same-parent",
        "key-under-another-parent",
        "key-of-the-only-collection",
        "same-sub-collection",
        "sub-collection-of-another-collection",
        "same-schema-under-another-prefix",
        "other-schema-under-another-prefix",
    ],
)
def test_body_key_of_a_collection_takes_only_keys_of_that_collection(ctx, producer, consumer, expected):
    _, graph = analyze_dependencies(ctx, {**producer, **consumer}, components=OPTION_SCHEMAS)
    producer_path, producer_operations = next(iter(producer.items()))
    [(consumer_path, consumer_operations)] = consumer.items()
    link = [
        f"#/paths/{producer_path.replace('/', '~1')}/{next(iter(producer_operations))}",
        "200",
        {
            "operationRef": f"#/paths/{consumer_path.replace('/', '~1')}/{next(iter(consumer_operations))}",
            "requestBody": expected,
            "x-schemathesis": {"is_inferred": True, "merge_body": True},
        },
    ]
    assert inferred_links(graph) == ([] if expected is None else [link])


OPTION_KEY = path_param("optionId", "integer")
UPDATE_KIT_OPTION = operation_with_body("put", "/kits/options/{optionId}", "200", KIT_OPTION, parameters=[OPTION_KEY])


def links_into(graph, operation_ref):
    return [link for link in inferred_links(graph) if link[2]["operationRef"] == operation_ref]


# Kit options are sent as `{option: {option_id}}`, so a kit option key in a path takes keys of kit options only.
@pytest.mark.parametrize(
    ("producer", "value"),
    [
        (operation("post", "/kits/options", "200", {"type": "integer"}), "$response.body#"),
        (operation("post", "/options", "200", {"type": "integer"}), "$response.body#"),
        (
            operation("post", "/kits/{kitId}/options", "200", {"type": "integer"}, [path_param("kitId")]),
            "$response.body#",
        ),
        (
            operation("post", "/shops/{shopId}/kits/options", "200", {"type": "integer"}, [path_param("shopId")]),
            "$response.body#",
        ),
        (operation("post", "/kits/option", "200", {"type": "integer"}), "$response.body#"),
        (operation("post", "/variants/{sku}/options", "200", {"type": "integer"}, [path_param("sku")]), None),
        (
            operation(
                "put",
                "/variants/{sku}/options/{id}",
                "200",
                {"type": "integer"},
                [path_param("sku"), path_param("id", "integer")],
            ),
            None,
        ),
        (operation("post", "/products/options", "200", {"type": "integer"}), None),
        (operation("post", "/kits/bundles/options", "200", {"type": "integer"}), None),
        (operation_with_body("post", "/products/options", "200", KIT_OPTION, {"type": "object"}), None),
        (
            operation("post", "/kits/{sku}/links/{optionId}", "200", parameters=OPTION_KEYS),
            "$request.path.optionId",
        ),
        (
            {
                **operation("post", "/variants/{sku}/links/{optionId}", "200", parameters=OPTION_KEYS),
                **operation("get", "/variants/{sku}/options", "200", parameters=[path_param("sku")]),
            },
            None,
        ),
        (
            operation("post", "/variants/{sku}/links/{optionId}", "200", parameters=OPTION_KEYS),
            "$request.path.optionId",
        ),
    ],
    ids=[
        "same-collection",
        "collection-nested-under-a-parent",
        "collection-of-one-parent",
        "same-collection-under-a-parent",
        "singular-collection",
        "collection-under-another-parent",
        "item-under-another-parent",
        "collection-under-another-prefix",
        "sub-collection-of-the-collection",
        "body-key-under-another-prefix",
        "key-under-the-same-parent",
        "key-under-another-parent",
        "key-of-the-only-collection",
    ],
)
def test_key_parameter_of_a_collection_takes_only_keys_of_that_collection(ctx, producer, value):
    _, graph = analyze_dependencies(ctx, {**producer, **UPDATE_KIT_OPTION})
    producer_path, producer_operations = next(iter(producer.items()))
    link = [
        f"#/paths/{producer_path.replace('/', '~1')}/{next(iter(producer_operations))}",
        "200",
        {
            "operationRef": "#/paths/~1kits~1options~1{optionId}/put",
            "parameters": {"path.optionId": value},
            "requestBody": {"option": {"option_id": value}},
            "x-schemathesis": {"is_inferred": True, "merge_body": True},
        },
    ]
    assert links_into(graph, "#/paths/~1kits~1options~1{optionId}/put") == ([] if value is None else [link])


@pytest.mark.parametrize(
    ("consumer", "slot"),
    [
        (
            operation("get", "/kits/{kitId}/options/{optionId}", "200", parameters=[path_param("kitId"), OPTION_KEY]),
            "path.optionId",
        ),
        (
            operation(
                "get",
                "/kits/options/search",
                "200",
                parameters=[{"name": "optionId", "in": "query", "schema": {"type": "integer"}}],
            ),
            "query.optionId",
        ),
    ],
    ids=["path", "query"],
)
@pytest.mark.parametrize(
    ("collection", "expected"), [("/kits/options", True), ("/products/options", False)], ids=["same", "other"]
)
def test_key_parameter_takes_keys_of_the_items_its_collection_sends(ctx, consumer, slot, collection, expected):
    producer = operation("post", collection, "200", {"type": "integer"})
    _, graph = analyze_dependencies(ctx, {**producer, **UPDATE_KIT_OPTION, **consumer})
    [(consumer_path, consumer_operations)] = consumer.items()
    operation_ref = f"#/paths/{consumer_path.replace('/', '~1')}/{next(iter(consumer_operations))}"
    created = [
        f"#/paths/{collection.replace('/', '~1')}/post",
        "200",
        {
            "operationRef": operation_ref,
            "parameters": {slot: "$response.body#"},
            "x-schemathesis": {"is_inferred": True},
        },
    ]
    updated = [
        "#/paths/~1kits~1options~1{optionId}/put",
        "200",
        {
            "operationRef": operation_ref,
            "parameters": {slot: "$request.path.optionId"},
            "x-schemathesis": {"is_inferred": True},
        },
    ]
    assert links_into(graph, operation_ref) == [created if expected else updated]


# Paths alone do not tell videos listed under channels and groups apart from unrelated items sharing a name.
def test_key_parameter_of_a_collection_sending_no_items_takes_keys_of_same_named_collections(ctx):
    paths = {
        **operation("post", "/channels/{channelId}/videos", "200", {"type": "integer"}, [path_param("channelId")]),
        **operation(
            "put",
            "/groups/{groupId}/videos/{videoId}",
            "200",
            parameters=[path_param("groupId"), path_param("videoId", "integer")],
        ),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        [
            "#/paths/~1channels~1{channelId}~1videos/post",
            "200",
            {
                "operationRef": "#/paths/~1groups~1{groupId}~1videos~1{videoId}/put",
                "parameters": {"path.videoId": "$response.body#"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


OPTION_REQUEST_SCHEMAS = {
    "schemas": {
        **OPTION_SCHEMAS["schemas"],
        "KitOptionRequest": nested_object("option", component_ref("KitOption")),
        "CustomOptionRequest": nested_object("option", component_ref("CustomOption")),
        "OptionBase": nested_object("option_id", {"type": "integer"}),
    }
}


def option_object(schema):
    return nested_object("option", schema)


@pytest.mark.parametrize(
    ("body", "item_body", "expected"),
    [
        (option_object(component_ref("KitOption")), option_object(component_ref("KitOption")), True),
        (option_object(component_ref("CustomOption")), option_object(component_ref("KitOption")), False),
        (
            option_object({"allOf": [component_ref("KitOption")]}),
            option_object({"allOf": [component_ref("KitOption")]}),
            True,
        ),
        (
            option_object({"allOf": [component_ref("CustomOption")]}),
            option_object({"allOf": [component_ref("KitOption")]}),
            False,
        ),
        (
            option_object({"allOf": [component_ref("KitOption"), {"description": "Kit option"}]}),
            option_object(component_ref("KitOption")),
            True,
        ),
        (
            option_object({"allOf": [component_ref("OptionBase"), nested_object("price", {"type": "integer"})]}),
            option_object({"allOf": [component_ref("OptionBase"), nested_object("qty", {"type": "integer"})]}),
            False,
        ),
        (
            option_object({"anyOf": [component_ref("KitOption"), {"type": "null"}]}),
            option_object(component_ref("KitOption")),
            True,
        ),
        (component_ref("KitOptionRequest"), component_ref("KitOptionRequest"), True),
        (component_ref("CustomOptionRequest"), component_ref("KitOptionRequest"), False),
    ],
    ids=[
        "ref",
        "other-ref",
        "all-of-ref",
        "other-all-of-ref",
        "annotated-all-of-ref",
        "extensions-of-one-base",
        "nullable-ref",
        "root-ref",
        "other-root-ref",
    ],
)
def test_key_parameter_takes_keys_of_another_collection_writing_the_same_item_schema(ctx, body, item_body, expected):
    paths = {
        **operation_with_body("post", "/products/options", "200", body, {"type": "integer"}),
        **operation_with_body("put", "/kits/options/{optionId}", "200", item_body, parameters=[OPTION_KEY]),
    }
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=OPTION_REQUEST_SCHEMAS)
    assert inferred_links(graph) == (
        [
            [
                "#/paths/~1products~1options/post",
                "200",
                {
                    "operationRef": "#/paths/~1kits~1options~1{optionId}/put",
                    "parameters": {"path.optionId": "$response.body#"},
                    "requestBody": {"option": {"option_id": "$response.body#"}},
                    "x-schemathesis": {"is_inferred": True, "merge_body": True},
                },
            ],
            [
                "#/paths/~1kits~1options~1{optionId}/put",
                "200",
                {
                    "operationRef": "#/paths/~1products~1options/post",
                    "requestBody": {"option": {"option_id": "$request.path.optionId"}},
                    "x-schemathesis": {"is_inferred": True, "merge_body": True},
                },
            ],
        ]
        if expected
        else []
    )


def test_key_parameter_takes_keys_of_items_written_with_any_schema_of_its_collection(ctx):
    kit_option, custom_option = (option_object(component_ref(name)) for name in ("KitOption", "CustomOption"))
    paths = {
        **operation_with_body("post", "/products/options", "200", kit_option, {"type": "integer"}),
        **operation_with_body("put", "/kits/options/{optionId}", "204", kit_option, parameters=[OPTION_KEY]),
        **operation_with_body("put", "/kits/options", "204", custom_option),
    }
    _, graph = analyze_dependencies(ctx, paths, components=OPTION_REQUEST_SCHEMAS)
    assert links_into(graph, "#/paths/~1kits~1options~1{optionId}/put") == [
        [
            "#/paths/~1products~1options/post",
            "200",
            {
                "operationRef": "#/paths/~1kits~1options~1{optionId}/put",
                "parameters": {"path.optionId": "$response.body#"},
                "requestBody": {"option": {"option_id": "$response.body#"}},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


def test_body_key_of_a_flat_collection_fills_the_same_item_under_its_parent(ctx):
    update = operation_with_body(
        "put",
        "/kits/{kitId}/options/{optionId}",
        "200",
        KIT_OPTION,
        {"type": "integer"},
        [path_param("kitId"), path_param("optionId", "integer")],
    )
    _, graph = analyze_dependencies(
        ctx, {**operation_with_body("post", "/kits/options", "200", KIT_OPTION, {"type": "integer"}), **update}
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1kits~1options/post",
            "200",
            {
                "operationRef": "#/paths/~1kits~1{kitId}~1options~1{optionId}/put",
                "parameters": {"path.optionId": "$response.body#"},
                "requestBody": {"option": {"option_id": "$response.body#"}},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ],
        [
            "#/paths/~1kits~1{kitId}~1options~1{optionId}/put",
            "200",
            {
                "operationRef": "#/paths/~1kits~1options/post",
                "requestBody": {"option": {"option_id": "$response.body#"}},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ],
    ]


def test_plural_fk_body_field_holding_an_array_under_several_media_types_takes_one_identifier_as_its_item(ctx):
    body = {
        "type": "object",
        "properties": {
            "customer_ids": CUSTOMER_IDS,
            "lines": {"type": "array", "items": nested_object("customer_ids", CUSTOMER_IDS)},
        },
    }
    orders = operation("post", "/orders", "201")
    orders["/orders"]["post"]["requestBody"] = {
        "content": {media_type: {"schema": body} for media_type in ("application/json", "text/json")}
    }
    _, graph = analyze_dependencies(ctx, {**CREATE_CUSTOMER, **orders}, version="3.1.0", components=CUSTOMER_COMPONENTS)
    assert inferred_links(graph) == [
        customer_to_order({"customer_ids": ["$response.body#/id"], "lines": [{"customer_ids": ["$response.body#/id"]}]})
    ]


CUSTOMER_KEYS = {"type": "array", "items": {"type": "string"}}
CREATED = {
    "responses": {
        "Created": {"description": "Created", "content": {"application/json": {"schema": {"type": "object"}}}}
    }
}


@pytest.mark.parametrize(
    ["producer", "body", "expected"],
    [
        (
            operation_with_body("post", "/customers", "201", nested_object("customer_id", {"type": "string"})),
            nested_object("customer_ids", CUSTOMER_KEYS),
            [customer_to_order({"customer_ids": ["$request.body#/customer_id"]})],
        ),
        (
            operation_with_body("post", "/customers", "201", nested_object("customer_ids", CUSTOMER_KEYS)),
            nested_object("customer_ids", CUSTOMER_KEYS),
            [customer_to_order({"customer_ids": "$request.body#/customer_ids"})],
        ),
        (
            operation_with_body("post", "/customers", "201", nested_object("customer_id", CUSTOMER_KEYS)),
            nested_object("customer_ids", CUSTOMER_KEYS),
            [customer_to_order({"customer_ids": "$request.body#/customer_id"})],
        ),
        (
            operation_with_body("post", "/customers", "201", nested_object("customer_id", {"type": "string"})),
            nested_object("customer_id", {"type": "string"}),
            [customer_to_order({"customer_id": "$request.body#/customer_id"})],
        ),
        (
            operation("put", "/customers/{customer_id}", "201", parameters=[path_param("customer_id")]),
            nested_object("customer_ids", CUSTOMER_KEYS),
            [
                [
                    "#/paths/~1customers~1{customer_id}/put",
                    "201",
                    {
                        "operationRef": "#/paths/~1orders/post",
                        "requestBody": {"customer_ids": ["$request.path.customer_id"]},
                        "x-schemathesis": {"is_inferred": True, "merge_body": True},
                    },
                ]
            ],
        ),
        (
            operation("post", "/customers", "201", {"type": "string"}),
            nested_object("customer_ids", CUSTOMER_KEYS),
            [customer_to_order({"customer_ids": ["$response.body#"]})],
        ),
        (
            operation("post", "/customers", "201", {"type": "string"}),
            nested_object("customer_id", {"type": "string"}),
            [customer_to_order({"customer_id": "$response.body#"})],
        ),
        (
            operation("get", "/customers", "200", CUSTOMER_KEYS),
            nested_object("customer_ids", CUSTOMER_KEYS),
            [
                [
                    "#/paths/~1customers/get",
                    "200",
                    {
                        "operationRef": "#/paths/~1orders/post",
                        "requestBody": {"customer_ids": ["$response.body#/*"]},
                        "x-schemathesis": {"is_inferred": True, "merge_body": True},
                    },
                ]
            ],
        ),
        (
            {"/customers": {"post": {"responses": {"201": {"$ref": "#/components/responses/Created"}}}}},
            nested_object("customer_ids", CUSTOMER_KEYS),
            [customer_to_order({"customer_ids": "$response.body#/customer_ids"})],
        ),
        (
            operation_with_body("post", "/customers", "201", nested_object("customer_id", {"type": "string"})),
            nested_object("customer_ids", CUSTOMER_IDS),
            [],
        ),
        (
            operation_with_body("post", "/customers", "201", nested_object("customer_id", {"type": "string"})),
            nested_object("customer_id", {"type": "integer"}),
            [],
        ),
        (
            operation("put", "/customers/{customer_id}", "201", parameters=[path_param("customer_id")]),
            nested_object("customer_ids", CUSTOMER_IDS),
            [],
        ),
        (
            operation("put", "/customers/{customer_id}", "201", parameters=[path_param("customer_id", "integer")]),
            nested_object("customer_ids", CUSTOMER_IDS),
            [
                [
                    "#/paths/~1customers~1{customer_id}/put",
                    "201",
                    {
                        "operationRef": "#/paths/~1orders/post",
                        "requestBody": {"customer_ids": ["$request.path.customer_id"]},
                        "x-schemathesis": {"is_inferred": True, "merge_body": True},
                    },
                ]
            ],
        ),
        (
            operation("post", "/customers", "201", {"type": "string"}),
            nested_object("customer_ids", CUSTOMER_IDS),
            [],
        ),
        (
            operation("post", "/customers", "201", {"type": "string"}),
            nested_object("customer_id", {"type": "integer"}),
            [],
        ),
        (
            operation("post", "/customers", "201", {"type": "string"}),
            nested_object("shipping", nested_object("customer_ids", component_ref("CustomerIds"))),
            [],
        ),
        (
            operation("post", "/customers", "201", {"type": "string"}),
            nested_object("customer_ids", {"allOf": [component_ref("CustomerIds")]}),
            [],
        ),
        (
            operation("post", "/customers", "201", {"type": "string"}),
            nested_object("customer_ids", CUSTOMER_IDS_OR_NULL),
            [],
        ),
        (
            operation("get", "/customers", "200", CUSTOMER_KEYS),
            nested_object("customer_ids", CUSTOMER_IDS),
            [],
        ),
        (
            operation("get", "/customers", "200", CUSTOMER_KEYS),
            nested_object("lines", {"type": "array", "items": nested_object("customer_ids", CUSTOMER_IDS)}),
            [],
        ),
        (
            operation_with_body("post", "/customers", "201", nested_object("customer_ids", CUSTOMER_KEYS)),
            nested_object("customer_id", {"type": "string"}),
            [],
        ),
    ],
    ids=[
        "client-key",
        "client-keys",
        "client-key-array",
        "client-key-scalar",
        "path-key",
        "bare-key",
        "bare-key-scalar",
        "listed-keys",
        "same-field",
        "string-client-key-into-integers",
        "string-client-key-into-integer",
        "string-path-key-into-integers",
        "integer-path-key-into-integers",
        "string-bare-key-into-integers",
        "string-bare-key-into-integer",
        "string-bare-key-into-nested-ref-integers",
        "string-bare-key-into-all-of-ref-integers",
        "string-bare-key-into-nullable-integers",
        "string-listed-keys-into-integers",
        "string-listed-keys-into-item-integers",
        "client-keys-into-key",
    ],
)
def test_plural_fk_body_field_holding_an_array_takes_a_forwarded_identifier_as_its_item(ctx, producer, body, expected):
    paths = {**operation_with_body("post", "/orders", "201", body), **producer}
    components = {**CREATED, "schemas": {"CustomerIds": CUSTOMER_IDS}}
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=components)
    assert inferred_links(graph) == expected


@pytest.mark.parametrize("name", ["customer_id", "customer_ids"])
@pytest.mark.parametrize(
    "customer_id",
    [
        CUSTOMER_IDS,
        component_ref("CustomerIds"),
        {"allOf": [CUSTOMER_IDS]},
        {"allOf": [component_ref("CustomerIds")]},
        CUSTOMER_IDS_OR_NULL,
        component_ref("CustomerIdsOrNull"),
    ],
    ids=["array", "array-ref", "array-all-of", "array-all-of-ref", "any-of-array-or-null", "any-of-array-or-null-ref"],
)
def test_fk_body_field_holding_an_array_takes_the_same_array_field(ctx, customer_id, name):
    order = {"type": "object", "properties": {"id": {"type": "integer"}, name: customer_id}}
    paths = {
        **operation_with_body("post", "/orders", "201", nested_object(name, customer_id), order),
        **operation("get", "/orders/{order_id}", "200", order, [path_param("order_id", "integer")]),
    }
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=CUSTOMER_COMPONENTS)
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/post",
            "201",
            {
                "operationRef": "#/paths/~1orders~1{order_id}/get",
                "parameters": {"path.order_id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1orders~1{order_id}/get",
            "200",
            {
                "operationRef": "#/paths/~1orders/post",
                "requestBody": {name: f"$response.body#/{name}"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ],
    ]


def test_nested_fk_inference_drops_slot_when_target_never_registered(ctx):
    # A nested FK whose target resource is never declared stays dropped.
    consumer_only = {
        "/orders": {
            "post": {
                "operationId": "createOrder",
                "requestBody": ctx.openapi.request_body(
                    {
                        "type": "object",
                        "properties": {
                            "shipping": {
                                "type": "object",
                                "properties": {"phantom_id": {"type": "integer"}},
                            }
                        },
                    }
                ),
                "responses": {"201": {"description": "OK"}},
            }
        }
    }
    _, graph = analyze_dependencies(ctx, consumer_only)

    assert "Phantom" not in graph.resources
    for operation in graph.operations.values():
        for slot in operation.inputs:
            assert slot.parameter_name != "shipping/phantom_id"


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        pytest.param("locationId", ("Location", "id", False), id="locationId"),
        pytest.param("userUuid", ("User", "uuid", False), id="userUuid"),
        pytest.param("orderId", ("Order", "id", False), id="orderId"),
        pytest.param("customerGuid", ("Customer", "guid", False), id="customerGuid"),
        pytest.param("warehouseId", ("Warehouse", "id", False), id="warehouseId"),
        pytest.param("locationIds", ("Location", "id", True), id="locationIds"),
        pytest.param("userUuids", ("User", "uuid", True), id="userUuids"),
        pytest.param("orderGuids", ("Order", "guid", True), id="orderGuids"),
    ],
)
def test_infer_fk_target_recognizes_camelcase(field, expected):
    assert infer_fk_target(field) == expected


@pytest.mark.parametrize(
    "field",
    [
        "id",
        "uuid",
        "guid",
        "bid",
        "fid",
        "lid",
        "eid",
        "paid",
        "valid",
        "applied",
        "denied",
        "void",
        "customerName",
        "displayLabel",
    ],
)
def test_infer_fk_target_avoids_false_positives(field):
    assert infer_fk_target(field) is None


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        pytest.param("customer_id", ("Customer", "id", False), id="customer_id"),
        pytest.param("user_uuid", ("User", "uuid", False), id="user_uuid"),
        pytest.param("session_guid", ("Session", "guid", False), id="session_guid"),
        pytest.param("site_ids", ("Site", "id", True), id="site_ids"),
        pytest.param("user_uuids", ("User", "uuid", True), id="user_uuids"),
    ],
)
def test_infer_fk_target_snake_case_unchanged(field, expected):
    assert infer_fk_target(field) == expected


@pytest.mark.parametrize("holds_array", [False, True], ids=["scalar", "array"])
@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "nested"])
@pytest.mark.parametrize(
    ("collection", "resource", "key", "foreign_key"),
    [
        ("parts", "Part", "id", "part_id"),
        ("parts", "Part", "pk", "part_pk"),
        ("customers", "Customer", "id", "customer-id"),
    ],
    ids=["snake-id", "snake-pk", "kebab-id"],
)
def test_foreign_key_name_variants_link_both_ways_unless_holding_an_array(
    ctx, collection, resource, key, foreign_key, nested, holds_array
):
    fields = {foreign_key: {"type": "array", "items": {"type": "integer"}} if holds_array else {"type": "integer"}}
    if nested:
        fields = {"shipping": {"type": "object", "properties": fields}}
    components = {
        "schemas": {
            resource: {"type": "object", "properties": {key: {"type": "integer"}, "name": {"type": "string"}}},
            "Order": {"type": "object", "properties": {"id": {"type": "integer"}, **fields}},
        }
    }
    item = f"/{collection}/{{{key}}}"
    paths = {
        **operation("post", f"/{collection}", "201", component_ref(resource)),
        **operation("get", item, "200", component_ref(resource), parameters=[path_param(key, "integer")]),
        **operation_with_body(
            "post", "/orders", "201", {"type": "object", "properties": fields}, component_ref("Order")
        ),
        **operation(
            "get", "/orders/{order_id}", "200", component_ref("Order"), parameters=[path_param("order_id", "integer")]
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components=components)

    body = {foreign_key: f"$response.body#/{key}"}
    pointer = f"/{foreign_key}"
    if nested:
        body = {"shipping": body}
        pointer = f"/shipping{pointer}"
    item_ref = f"#/paths/{item.replace('/', '~1')}/get"
    into_orders = {
        "operationRef": "#/paths/~1orders/post",
        "requestBody": body,
        "x-schemathesis": {"is_inferred": True, "merge_body": True},
    }
    into_item = {
        "operationRef": item_ref,
        "parameters": {f"path.{key}": f"$response.body#{pointer}"},
        "x-schemathesis": {"is_inferred": True},
    }
    created_to_item = [
        f"#/paths/~1{collection}/post",
        "201",
        {
            "operationRef": item_ref,
            "parameters": {f"path.{key}": f"$response.body#/{key}"},
            "x-schemathesis": {"is_inferred": True},
        },
    ]
    created_order_to_read = [
        "#/paths/~1orders/post",
        "201",
        {
            "operationRef": "#/paths/~1orders~1{order_id}/get",
            "parameters": {"path.order_id": "$response.body#/id"},
            "x-schemathesis": {"is_inferred": True},
        },
    ]
    if holds_array:
        assert inferred_links(graph) == [created_to_item, created_order_to_read]
    else:
        assert inferred_links(graph) == [
            created_to_item,
            [f"#/paths/~1{collection}/post", "201", into_orders],
            [item_ref, "200", into_orders],
            created_order_to_read,
            ["#/paths/~1orders/post", "201", into_item],
            ["#/paths/~1orders~1{order_id}/get", "200", into_item],
        ]


def test_camelcase_nested_fk_produces_input_slot(ctx):
    _, graph = analyze_dependencies(
        ctx,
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
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "shipping": {
                                    "type": "object",
                                    "properties": {"locationId": {"type": "integer"}},
                                },
                            },
                        }
                    ),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        },
    )

    nested_slot = next(
        (
            slot
            for operation in graph.operations.values()
            for slot in operation.inputs
            if slot.parameter_name == "shipping/locationId"
        ),
        None,
    )
    assert nested_slot is not None
    assert (nested_slot.resource.name, nested_slot.resource_field) == ("Location", "id")


@pytest.mark.parametrize(
    ("consumer", "parameter", "expected"),
    [
        ("/events", {"name": "client_name", "in": "query", "required": True, "schema": {"type": "string"}}, []),
        ("/clients/{client_name}/events", path_param("client_name"), []),
        ("/clients/{username}", path_param("username"), []),
        (
            "/events",
            {"name": "client_id", "in": "query", "required": True, "schema": {"type": "integer"}},
            [
                [
                    "#/paths/~1clients/get",
                    "200",
                    {
                        "operationRef": "#/paths/~1events/get",
                        "x-schemathesis": {"is_inferred": True},
                        "parameters": {"query.client_id": "$response.body#/*/id"},
                    },
                ]
            ],
        ),
    ],
    ids=["query-name", "path-name", "path-concatenated-name", "query-identifier"],
)
def test_name_parameter_does_not_take_identifier(ctx, consumer, parameter, expected):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation(
                "get",
                "/clients",
                "200",
                {
                    "type": "array",
                    "items": {"type": "object", "properties": {"id": {"type": "integer"}, "mac": {"type": "string"}}},
                },
            ),
            **operation("get", consumer, "200", parameters=[parameter]),
        },
    )

    assert inferred_links(graph) == expected


@pytest.mark.parametrize(
    ("location", "parameter", "item_fields", "returns_item", "source"),
    [
        ("query", "track_name", ["id", "name"], False, None),
        ("query", "track_name", ["id", "track_name"], False, "track_name"),
        ("query", "track_name", ["id", "name"], True, None),
        ("header", "track_name", ["id", "name"], False, None),
        ("header", "track_name", ["id", "track_name"], False, "track_name"),
        ("header", "X-File-Name", ["id", "name"], False, "name"),
        ("header", "X-Registry-Name", ["id", "name"], True, "name"),
    ],
    ids=[
        "query-other-name-field",
        "query-own-name-field",
        "query-other-name-field-of-returned-item",
        "header-other-name-field",
        "header-own-name-field",
        "header-prefixed-resource-name",
        "header-name-of-returned-item",
    ],
)
def test_name_parameter_takes_only_field_of_same_name(ctx, location, parameter, item_fields, returns_item, source):
    item = {"type": "object", "properties": {field: {"type": "string"} for field in item_fields}}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", "/files", "200", item),
            **operation(
                "patch",
                "/files/{fileId}",
                "200",
                item if returns_item else None,
                parameters=[
                    path_param("fileId"),
                    ctx.openapi.parameter(location, parameter, {"type": "string"}, required=False),
                ],
            ),
        },
    )

    parameters = {"path.fileId": "$response.body#/id"}
    if source is not None:
        parameters[f"{location}.{parameter}"] = f"$response.body#/{source}"
    assert inferred_links(graph) == [
        [
            "#/paths/~1files/post",
            "200",
            {
                "operationRef": "#/paths/~1files~1{fileId}/patch",
                "x-schemathesis": {"is_inferred": True},
                "parameters": parameters,
            },
        ]
    ]


def test_name_query_parameter_takes_name_of_resource_it_abbreviates(ctx):
    run = {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", "/check-runs", "201", run),
            **operation(
                "get",
                "/commits/{ref}/check-runs",
                "200",
                parameters=[
                    path_param("ref"),
                    ctx.openapi.parameter("query", "check_name", {"type": "string"}, required=False),
                ],
            ),
        },
    )

    assert inferred_links(graph) == [
        [
            "#/paths/~1check-runs/post",
            "201",
            {
                "operationRef": "#/paths/~1commits~1{ref}~1check-runs/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"query.check_name": "$response.body#/name"},
            },
        ]
    ]


def test_name_parameter_takes_name_of_role_it_names(ctx):
    owned = {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "orderer": component_ref("Contact"),
            "contact": component_ref("Contact"),
        },
    }
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", "/tasks", "200", owned),
            **operation(
                "patch",
                "/tasks/{id}",
                "200",
                parameters=[
                    path_param("id"),
                    ctx.openapi.parameter("query", "order__orderer__name", {"type": "string"}, required=False),
                ],
            ),
        },
        components={
            "schemas": {
                "Contact": {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
            }
        },
    )

    assert inferred_links(graph) == [
        [
            "#/paths/~1tasks/post",
            "200",
            {
                "operationRef": "#/paths/~1tasks~1{id}/patch",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.id": "$response.body#/id"},
            },
        ],
        [
            "#/paths/~1tasks/post",
            "200",
            {
                "operationRef": "#/paths/~1tasks~1{id}/patch",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"query.order__orderer__name": "$response.body#/orderer/name"},
            },
        ],
    ]


@pytest.mark.parametrize("created", ["integer", "string"])
@pytest.mark.parametrize(
    "consumer",
    [
        operation(
            "get",
            "/roles",
            "200",
            parameters=[{"name": "permission_name", "in": "query", "required": True, "schema": {"type": "string"}}],
        ),
        operation(
            "get",
            "/roles",
            "200",
            parameters=[{"name": "permission_name", "in": "header", "required": True, "schema": {"type": "string"}}],
        ),
        operation_with_body(
            "post", "/roles", "201", {"type": "object", "properties": {"permission_name": {"type": "string"}}}
        ),
    ],
    ids=["query", "header", "body"],
)
def test_created_bare_identifier_does_not_fill_name_parameter(ctx, created, consumer):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", "/permissions", "201", {"type": created}),
            **operation(
                "get",
                "/grants",
                "200",
                parameters=[ctx.openapi.parameter("query", "permission_id", {"type": created})],
            ),
            **consumer,
        },
    )

    assert inferred_links(graph) == [
        [
            "#/paths/~1permissions/post",
            "201",
            {
                "operationRef": "#/paths/~1grants/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"query.permission_id": "$response.body#"},
            },
        ],
    ]


@pytest.mark.parametrize(
    ("producer", "consumer", "parameters"),
    [
        ("/tags", "/tags/{tagName}", []),
        ("/tags", "/tags/{tagName}/colors", []),
        ("/tag", "/tags/{tagName}", []),
        ("/orgs/{orgId}/tags", "/orgs/{org_id}/tags/{tagName}", [path_param("orgId")]),
    ],
    ids=["item", "sub-resource", "singular-collection", "renamed-parent"],
)
def test_created_bare_value_fills_name_key_of_its_own_collection(ctx, producer, consumer, parameters):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", producer, "201", {"type": "string"}, parameters),
            **operation(
                "get",
                consumer,
                "200",
                parameters=[path_param(name) for name in ("org_id", "tagName") if f"{{{name}}}" in consumer],
            ),
        },
    )

    assert inferred_links(graph) == [
        [
            f"#/paths/{producer.replace('/', '~1')}/post",
            "201",
            {
                "operationRef": f"#/paths/{consumer.replace('/', '~1')}/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.tagName": "$response.body#"},
            },
        ],
    ]


def test_listed_bare_values_fill_name_filter(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("get", "/tags", "200", {"type": "array", "items": {"type": "string"}}),
            **operation(
                "get",
                "/posts",
                "200",
                parameters=[ctx.openapi.parameter("query", "tag_name", {"type": "string"})],
            ),
        },
    )

    assert inferred_links(graph) == [
        [
            "#/paths/~1tags/get",
            "200",
            {
                "operationRef": "#/paths/~1posts/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"query.tag_name": "$response.body#/*"},
            },
        ],
    ]


def test_created_bare_value_does_not_fill_name_key_of_another_item(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation(
                "post",
                "/agents/{agentNum}/add/{ip}",
                "200",
                {"type": "string"},
                [path_param("agentNum"), path_param("ip")],
            ),
            **operation(
                "post",
                "/agents/{agentNum}/users/add/{userName}",
                "200",
                parameters=[path_param("agentNum"), path_param("userName")],
            ),
        },
    )

    assert inferred_links(graph) == []


def name_filter_link(producer, target, parameter, field):
    return [
        f"#/paths/{producer}/get",
        "200",
        {
            "operationRef": f"#/paths/{target}/get",
            "x-schemathesis": {"is_inferred": True},
            "parameters": {f"query.{parameter}": f"$response.body#/{field}"},
        },
    ]


NAME_FILTER_PRODUCER = "~1shipment-templates~1{id}"


@pytest.mark.parametrize(
    ("component", "fields", "parameter", "path", "listed", "expected"),
    [
        ("ShipmentTemplate", ["Id", "Name", "TemplateName"], "template_name", "/events", False, []),
        (
            "ShipmentTemplate",
            ["Id", "TemplateName"],
            "template_name",
            "/events",
            False,
            [name_filter_link(NAME_FILTER_PRODUCER, "~1events", "template_name", "TemplateName")],
        ),
        (
            "ShipmentTemplate",
            ["Id", "Name", "TemplateName"],
            "template_name",
            "/shipment-templates",
            True,
            [
                name_filter_link(NAME_FILTER_PRODUCER, "~1shipment-templates", "template_name", "TemplateName"),
                [
                    "#/paths/~1shipment-templates/get",
                    "200",
                    {
                        "operationRef": f"#/paths/{NAME_FILTER_PRODUCER}/get",
                        "x-schemathesis": {"is_inferred": True},
                        "parameters": {"path.id": "$response.body#/*/Id"},
                    },
                ],
            ],
        ),
        (
            "EnvironmentDescription",
            ["EnvironmentId", "Name", "EnvironmentName"],
            "environment_name",
            "/events",
            False,
            [name_filter_link(NAME_FILTER_PRODUCER, "~1events", "environment_name", "EnvironmentName")],
        ),
    ],
    ids=["own-name", "no-own-name", "own-collection", "field-names-resource"],
)
def test_name_query_parameter_does_not_take_reference_to_another_resource(
    ctx, component, fields, parameter, path, listed, expected
):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("get", "/shipment-templates/{id}", "200", component_ref(component), [path_param("id")]),
            **operation(
                "get",
                path,
                "200",
                {"type": "array", "items": component_ref(component)} if listed else None,
                parameters=[ctx.openapi.parameter("query", parameter, {"type": "string"}, required=None)],
            ),
        },
        components={
            "schemas": {component: {"type": "object", "properties": {field: {"type": "string"} for field in fields}}}
        },
    )

    assert inferred_links(graph) == expected


@pytest.mark.parametrize("parameter", ["project_name", "projectName", "ProjectName"])
def test_name_suffixed_query_parameter_links_to_resource_name(ctx, parameter):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation(
                "get",
                "/projects/",
                "200",
                {"type": "array", "items": component_ref("Project")},
                operation_id="listProjects",
            ),
            **operation(
                "get",
                "/reports/",
                "200",
                parameters=[ctx.openapi.parameter("query", parameter, {"type": "string"})],
                operation_id="getReports",
            ),
        },
        version="3.0.3",
        components={
            "schemas": {
                "Project": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                }
            }
        },
    )

    assert inferred_links(graph) == [
        [
            "#/paths/~1projects~1/get",
            "200",
            {
                "operationRef": "#/paths/~1reports~1/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {f"query.{parameter}": "$response.body#/*/name"},
            },
        ]
    ]


def test_name_suffixed_path_parameter_keeps_create_body_forward(ctx):
    # `{domainName}` under `/domainnames` names a `DomainName`, not a `Domain`.
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation_with_body(
                "post",
                "/domainnames",
                "200",
                {"type": "object", "properties": {"domainName": {"type": "string"}}, "required": ["domainName"]},
            ),
            **operation("get", "/domainnames/{domainName}", "200", parameters=[path_param("domainName")]),
        },
    )

    assert inferred_links(graph) == [
        [
            "#/paths/~1domainnames/post",
            "200",
            {
                "operationRef": "#/paths/~1domainnames~1{domainName}/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.domainName": "$request.body#/domainName"},
            },
        ]
    ]


def test_body_name_suffix_without_path_or_schema_backing_is_dropped(ctx):
    # `_name` body fields are attributes, not FKs, when nothing in the spec backs the name.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/people": {
                "post": {
                    "operationId": "createPerson",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "first_name": {"type": "string"},
                                "last_name": {"type": "string"},
                            },
                            "required": ["first_name", "last_name"],
                        }
                    ),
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
        },
    )

    assert "First" not in graph.resources, sorted(graph.resources)
    assert "Last" not in graph.resources, sorted(graph.resources)
    bindings = {
        (slot.parameter_location.value, slot.parameter_name): (slot.resource.name, slot.resource_field)
        for slot in graph.operations["POST /people"].inputs
    }
    assert ("body", "first_name") not in bindings, bindings
    assert ("body", "last_name") not in bindings, bindings


def test_body_name_suffix_with_matching_path_keeps_slot(ctx):
    # `_name` gate must let a `file_name` body field through when `/files` exists.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/files": {
                "post": {
                    "operationId": "createFile",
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
            "/backups": {
                "post": {
                    "operationId": "createBackup",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"file_name": {"type": "string"}},
                            "required": ["file_name"],
                        }
                    ),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        },
    )

    bindings = {
        (slot.parameter_location.value, slot.parameter_name): slot.resource.name
        for slot in graph.operations["POST /backups"].inputs
    }
    assert bindings.get(("body", "file_name")) == "File", bindings


def test_body_id_suffix_without_backing_still_creates_slot(ctx):
    # The gate covers `_name` only; strong FK suffixes like `_id` keep their behavior.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"customer_id": {"type": "integer"}},
                            "required": ["customer_id"],
                        }
                    ),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        },
    )

    bindings = {
        (slot.parameter_location.value, slot.parameter_name): slot.resource.name
        for slot in graph.operations["POST /orders"].inputs
    }
    assert bindings.get(("body", "customer_id")) == "Customer", bindings


def test_body_self_fk_rebinds_to_path_parent_when_parent_has_field(ctx):
    # `spouse_id` references another Contact; the slot rebinds to the parent Contact and the ghost Spouse is dropped.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/contacts": {
                "post": {
                    "operationId": "createContact",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "spouse_id": {"type": "integer"},
                            },
                            "required": ["name"],
                        }
                    ),
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "integer"},
                                            "name": {"type": "string"},
                                            "spouse_id": {"type": "integer"},
                                        },
                                        "required": ["id"],
                                    }
                                }
                            }
                        }
                    },
                }
            },
        },
    )

    assert "Spouse" not in graph.resources, sorted(graph.resources)
    bindings = {
        (slot.parameter_location.value, slot.parameter_name): (slot.resource.name, slot.resource_field)
        for slot in graph.operations["POST /contacts"].inputs
    }
    assert bindings.get(("body", "spouse_id")) == ("Contact", "spouse_id"), bindings


def test_query_self_fk_rebinds_to_path_parent_when_parent_has_field(ctx):
    # `?sequence_id=` filters events by another event's sequence_id (a self-FK), not a Sequence resource.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/events": {
                "get": {
                    "operationId": "listEvents",
                    "parameters": [
                        ctx.openapi.parameter("query", "sequence_id", {"type": "integer"}, required=None),
                    ],
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "id": {"type": "integer"},
                                                "sequence_id": {"type": "integer"},
                                            },
                                            "required": ["id"],
                                        },
                                    }
                                }
                            }
                        }
                    },
                }
            },
        },
    )

    assert "Sequence" not in graph.resources, sorted(graph.resources)
    bindings = {
        (slot.parameter_location.value, slot.parameter_name): (slot.resource.name, slot.resource_field)
        for slot in graph.operations["GET /events"].inputs
    }
    assert bindings.get(("query", "sequence_id")) == ("Event", "sequence_id"), bindings


def _module_disambiguation_paths():
    # Two modules with same-shaped resource (Group / Group1 in different schemas).
    children_group_response = {
        "200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Group"}}}}
    }
    smallgroups_group_response = {
        "200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Group1"}}}}
    }
    return {
        "/children/groups": {
            "get": {
                "operationId": "listChildrenGroups",
                "responses": {
                    "200": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "array",
                                    "items": {"$ref": "#/components/schemas/Group"},
                                }
                            }
                        }
                    }
                },
            },
        },
        "/children/groups/{id}": {
            "get": {
                "operationId": "getChildrenGroup",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                "responses": children_group_response,
            },
        },
        "/smallgroups/groups": {
            "get": {
                "operationId": "listSmallgroupsGroups",
                "responses": {
                    "200": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "array",
                                    "items": {"$ref": "#/components/schemas/Group1"},
                                }
                            }
                        }
                    }
                },
            },
        },
        "/smallgroups/groups/{id}": {
            "get": {
                "operationId": "getSmallgroupsGroup",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                "responses": smallgroups_group_response,
            },
        },
    }


def test_path_consumer_picks_same_module_resource_variant(ctx):
    # Path-id consumers route to their own module's variant when the spec has Group / Group1.
    _, graph = analyze_dependencies(
        ctx,
        _module_disambiguation_paths(),
        components={
            "schemas": {
                "Group": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                    "required": ["id"],
                },
                "Group1": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
                    "required": ["id"],
                },
            }
        },
    )
    bindings = {
        (slot.parameter_location.value, slot.parameter_name): slot.resource.name
        for slot in graph.operations["GET /smallgroups/groups/{id}"].inputs
    }
    assert bindings.get(("path", "id")) == "Group1", bindings


def test_body_fk_picks_same_module_resource_variant(ctx):
    # Body FK fields prefer the same-module variant: `group_id` here picks Group1, not Group.
    paths = _module_disambiguation_paths()
    paths["/smallgroups/members"] = {
        "post": {
            "operationId": "createSmallgroupMember",
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"group_id": {"type": "string"}},
                    "required": ["group_id"],
                }
            ),
            "responses": {"201": {"description": "OK"}},
        }
    }
    _, graph = analyze_dependencies(
        ctx,
        paths,
        components={
            "schemas": {
                "Group": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                    "required": ["id"],
                },
                "Group1": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
                    "required": ["id"],
                },
            }
        },
    )
    bindings = {
        (slot.parameter_location.value, slot.parameter_name): slot.resource.name
        for slot in graph.operations["POST /smallgroups/members"].inputs
    }
    assert bindings.get(("body", "group_id")) == "Group1", bindings


def test_path_consumer_picks_same_module_suffix_match(ctx):
    # `/bookings/resources/{id}` infers `Resource`; of `KeyDateResource` and `ResourceItem`, the same-module one wins.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/addressbook/key_date_resources": {
                "get": {
                    "operationId": "listAddressbookKeyDateResources",
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "array",
                                        "items": {"$ref": "#/components/schemas/KeyDateResource"},
                                    }
                                }
                            }
                        }
                    },
                }
            },
            "/bookings/resources": {
                "get": {
                    "operationId": "listBookingsResources",
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "array",
                                        "items": {"$ref": "#/components/schemas/ResourceItem"},
                                    }
                                }
                            }
                        }
                    },
                }
            },
            "/bookings/resources/{id}": {
                "get": {
                    "operationId": "getBookingsResource",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {
                        "200": {
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ResourceItem"}}}
                        }
                    },
                }
            },
        },
        components={
            "schemas": {
                "KeyDateResource": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                    "required": ["id"],
                },
                "ResourceItem": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
                    "required": ["id"],
                },
            }
        },
    )
    bindings = {
        (slot.parameter_location.value, slot.parameter_name): slot.resource.name
        for slot in graph.operations["GET /bookings/resources/{id}"].inputs
    }
    assert bindings.get(("path", "id")) == "ResourceItem", bindings


@pytest.mark.parametrize(
    "consumer_path",
    [
        "/bookings/gadgets/{widgetId}",
        "/{tenant}/{widgetId}",
    ],
    ids=["path-names-another-resource", "path-has-only-parameters"],
)
def test_path_binding_from_other_module_kept_when_path_does_not_name_it(ctx, consumer_path):
    parameters = [
        ctx.openapi.parameter("path", name, {"type": "string"})
        for name in ("tenant", "widgetId")
        if "{" + name + "}" in consumer_path
    ]
    _, graph = analyze_dependencies(
        ctx,
        {
            "/catalog/widgets": {
                "post": {"responses": {"201": ctx.openapi.response({"$ref": "#/components/schemas/Widget"})}}
            },
            consumer_path: {"get": {"parameters": parameters, "responses": {"200": {"description": "OK"}}}},
        },
        components={
            "schemas": {
                "Widget": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                    "required": ["id"],
                },
            }
        },
    )
    bindings = {
        (slot.parameter_location.value, slot.parameter_name): (slot.resource.name, slot.resource_field)
        for slot in graph.operations[f"GET {consumer_path}"].inputs
    }
    assert bindings == {("path", "widgetId"): ("Widget", "id")}


def test_body_fk_inside_all_of_with_one_of_branches(ctx):
    # FK fields hidden behind allOf siblings or oneOf branches must still be discovered.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/categories": {
                "post": {
                    "operationId": "createCategory",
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
            "/brands": {
                "post": {
                    "operationId": "createBrand",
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
            "/events": {
                "post": {
                    "operationId": "createEvent",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "allOf": [
                                {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "category_id": {"type": "integer"},
                                    },
                                    "required": ["name", "category_id"],
                                },
                                {
                                    "oneOf": [
                                        {
                                            "type": "object",
                                            "properties": {"all_sites": {"type": "boolean"}},
                                            "required": ["all_sites"],
                                        },
                                        {
                                            "type": "object",
                                            "properties": {"brand_id": {"type": "integer"}},
                                            "required": ["brand_id"],
                                        },
                                    ]
                                },
                            ]
                        }
                    ),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        },
    )

    bindings = {
        (slot.parameter_location.value, slot.parameter_name): (slot.resource.name, slot.resource_field)
        for slot in graph.operations["POST /events"].inputs
    }
    assert bindings.get(("body", "category_id")) == ("Category", "id"), bindings
    assert bindings.get(("body", "brand_id")) == ("Brand", "id"), bindings


def test_list_items_behind_nested_all_of_keep_their_fields(ctx):
    # List items composed with `allOf` must expose their fields, or the resource degrades to a path-parameter stub.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/volumes": {
                "get": {
                    "operationId": "listVolumes",
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "allOf": [
                                            {
                                                "type": "object",
                                                "properties": {
                                                    "volumes": {
                                                        "type": "array",
                                                        "items": {
                                                            "allOf": [
                                                                {
                                                                    "type": "object",
                                                                    "properties": {
                                                                        "id": {"type": "string"},
                                                                        "name": {"type": "string"},
                                                                    },
                                                                },
                                                                {
                                                                    "type": "object",
                                                                    "properties": {"region": {"type": "string"}},
                                                                },
                                                            ]
                                                        },
                                                    }
                                                },
                                            },
                                            {"type": "object", "properties": {"meta": {"type": "object"}}},
                                        ]
                                    }
                                }
                            }
                        }
                    },
                }
            },
            "/volumes/{volume_id}": {
                "get": {
                    "operationId": "getVolume",
                    "parameters": [path_param("volume_id")],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    )

    assert graph.resources["Volume"].fields == ["id", "name", "region"]


def test_externally_tagged_items_behind_one_of_keep_their_fields(ctx):
    # List items that tag their payload with `oneOf` must expose its fields, or the resource degrades to a stub.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/playlists/{playlist_id}/tracks": {
                "get": {
                    "operationId": "listPlaylistTracks",
                    "parameters": [path_param("playlist_id")],
                    "responses": {"200": {"content": {"application/json": {"schema": component_ref("TrackPage")}}}},
                }
            },
            "/tracks/{id}": {
                "get": {
                    "operationId": "getTrack",
                    "parameters": [path_param("id")],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
        components={
            "schemas": {
                "Page": {
                    "type": "object",
                    "properties": {"href": {"type": "string"}, "total": {"type": "integer"}},
                    "required": ["href", "items", "total"],
                },
                "TrackPage": {
                    "type": "object",
                    "allOf": [
                        component_ref("Page"),
                        {
                            "type": "object",
                            "properties": {"items": {"type": "array", "items": component_ref("TrackEntry")}},
                        },
                    ],
                },
                "TrackEntry": {
                    "type": "object",
                    "properties": {
                        "added_at": {"type": "string"},
                        "track": {"oneOf": [component_ref("Track"), component_ref("Episode")]},
                    },
                },
                "Track": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "album_id": {"type": "string"},
                    },
                },
                "Episode": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "show_id": {"type": "string"}},
                    "required": ["id", "show_id"],
                },
            }
        },
    )

    output = graph.operations["GET /playlists/{playlist_id}/tracks"].outputs[0]
    assert output.pointer == "/items/*/track"
    assert output.resource.fields == ["album_id", "id", "name"]


def test_paginated_list_of_externally_tagged_items_links_every_item_to_read(ctx):
    paths = {
        **operation("post", "/tracks", "201", component_ref("Track"), operation_id="createTrack"),
        **operation(
            "get",
            "/playlists/{playlist_id}/tracks",
            "200",
            component_ref("TrackPage"),
            [path_param("playlist_id")],
            "listPlaylistTracks",
        ),
        **operation("get", "/tracks/{track_id}", "200", parameters=[path_param("track_id")], operation_id="getTrack"),
    }
    components = {
        "schemas": {
            "TrackPage": {
                "type": "object",
                "properties": {
                    "total": {"type": "integer"},
                    "items": {"type": "array", "items": component_ref("TrackEntry")},
                },
            },
            "TrackEntry": {
                "type": "object",
                "properties": {"added_at": {"type": "string"}, "track": component_ref("Track")},
            },
            "Track": {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}},
        }
    }
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1tracks/post",
            "201",
            {
                "operationRef": "#/paths/~1tracks~1{track_id}/get",
                "parameters": {"path.track_id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1playlists~1{playlist_id}~1tracks/get",
            "200",
            {
                "operationRef": "#/paths/~1tracks~1{track_id}/get",
                "parameters": {"path.track_id": "$response.body#/items/*/track/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
    ]


def test_paginated_list_of_items_tagged_after_response_schema_links_every_item_to_read(ctx):
    paths = {
        **operation("get", "/feed", "200", component_ref("Activity"), operation_id="getFeed"),
        **operation(
            "get",
            "/activities/{activity_id}",
            "200",
            parameters=[path_param("activity_id")],
            operation_id="getActivity",
        ),
    }
    components = {
        "schemas": {
            "Activity": {
                "type": "object",
                "properties": {
                    "has_more": {"type": "boolean"},
                    "data": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "seen": {"type": "boolean"},
                                "activity": component_ref("Event"),
                            },
                        },
                    },
                },
            },
            "Event": {"type": "object", "properties": {"id": {"type": "string"}, "kind": {"type": "string"}}},
        }
    }
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1feed/get",
            "200",
            {
                "operationRef": "#/paths/~1activities~1{activity_id}/get",
                "parameters": {"path.activity_id": "$response.body#/data/*/activity/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_nested_list_wrapper_without_resource_items_is_not_descended_into(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/things": {
                "get": {
                    "operationId": "listThings",
                    "responses": {"200": {"content": {"application/json": {"schema": component_ref("ThingEnvelope")}}}},
                }
            },
            "/gadgets": {
                "get": {
                    "operationId": "listGadgets",
                    "responses": {
                        "200": {"content": {"application/json": {"schema": component_ref("GadgetEnvelope")}}}
                    },
                }
            },
        },
        components={
            "schemas": {
                "ThingEnvelope": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "response": component_ref("ThingBody")},
                },
                "ThingBody": {
                    "type": "object",
                    "properties": {"content": component_ref("Matrix"), "total": {"type": "integer"}},
                },
                "Matrix": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                "GadgetEnvelope": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "response": component_ref("GadgetBody")},
                },
                "GadgetBody": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "array",
                            "items": {"type": "object", "properties": {"id": {"type": "string"}}},
                        },
                        "total": {"type": "integer"},
                    },
                },
            }
        },
    )

    assert [(output.resource.name, output.pointer) for output in graph.operations["GET /things"].outputs] == [
        ("ThingEnvelope", "/"),
        ("ThingBody", "/response"),
    ]
    assert [(output.resource.name, output.pointer) for output in graph.operations["GET /gadgets"].outputs] == [
        ("GadgetEnvelope", "/"),
        ("GadgetBody", "/response"),
        ("GadgetBody", "/response/content"),
    ]


def test_all_of_branches_merge_same_named_object_property(ctx):
    # `allOf` branches defining one object property merge its sub-fields, so an FK in the overriding branch is found.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/videos/{id}": {
                "get": {
                    "operationId": "getVideo",
                    "parameters": [path_param("id")],
                    "responses": {"200": {"content": {"application/json": {"schema": component_ref("VideoDetails")}}}},
                }
            },
            "/users/{id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [path_param("id")],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
        components={
            "schemas": {
                "AccountSummary": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                },
                "Account": {
                    "type": "object",
                    "properties": {"displayName": {"type": "string"}, "userId": {"type": "string"}},
                },
                "Video": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "account": component_ref("AccountSummary")},
                },
                "VideoDetails": {
                    "allOf": [
                        component_ref("Video"),
                        {"type": "object", "properties": {"account": component_ref("Account")}},
                    ]
                },
            }
        },
    )

    nested = [(fk.pointer, fk.target_resource) for fk in graph.resources["VideoDetails"].nested_fk_fields]
    assert ("/account/userId", "User") in nested, nested


def test_all_of_base_branch_does_not_shadow_specialized_property(ctx):
    # A bare `{"type": "object"}` base branch must not hide the specialized branch's fields, even behind a list.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/stations": {
                "get": {
                    "operationId": "listStations",
                    "responses": {
                        "200": {"content": {"application/json": {"schema": component_ref("StationListDocument")}}}
                    },
                }
            },
            "/stations/{station_id}": {
                "get": {
                    "operationId": "getStation",
                    "parameters": [path_param("station_id")],
                    "responses": {
                        "200": {"content": {"application/json": {"schema": component_ref("StationDocument")}}}
                    },
                }
            },
            "/orgs/{id}": {
                "get": {
                    "operationId": "getOrg",
                    "parameters": [path_param("id")],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
        components={
            "schemas": {
                "CollectionDocument": {
                    "properties": {
                        "attributes": {"type": "object"},
                        "items": {"type": "array", "items": {"type": "object"}},
                        "version": {"type": "string"},
                    },
                    "required": ["attributes", "items", "version"],
                },
                "StationData": {
                    "properties": {"guid": {"type": "string"}, "orgId": {"type": "string"}},
                    "required": ["guid", "orgId"],
                },
                "StationDocument": {
                    "allOf": [
                        component_ref("CollectionDocument"),
                        {
                            "properties": {
                                "attributes": {"$ref": "#/components/schemas/StationData", "description": "Metadata"}
                            }
                        },
                    ]
                },
                "StationListDocument": {
                    "allOf": [
                        component_ref("CollectionDocument"),
                        {"properties": {"items": {"type": "array", "items": component_ref("StationDocument")}}},
                    ]
                },
            }
        },
    )

    nested = [(fk.pointer, fk.target_resource) for fk in graph.resources["StationDocument"].nested_fk_fields]
    assert ("/attributes/orgId", "Org") in nested, nested


def test_all_of_base_branch_does_not_shadow_specialized_array_items(ctx):
    # A base branch with `items` of bare objects must not hide the element schema of the specialized branch.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/organizations/{org_id}/recommendations": {
                "get": {
                    "operationId": "getOverview",
                    "parameters": [path_param("org_id")],
                    "responses": {
                        "200": {"content": {"application/json": {"schema": component_ref("OverviewDocument")}}}
                    },
                }
            },
            "/media/{id}": {
                "get": {
                    "operationId": "getMedia",
                    "parameters": [path_param("id")],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
        components={
            "schemas": {
                "CollectionDocument": {
                    "properties": {
                        "attributes": {"type": "object"},
                        "items": {"type": "array", "items": {"type": "object"}},
                        "version": {"type": "string"},
                    },
                    "required": ["attributes", "items", "version"],
                },
                "AudioData": {"properties": {"mediaId": {"type": "string"}, "title": {"type": "string"}}},
                "CategoryData": {"properties": {"title": {"type": "string"}}},
                "OverviewData": {"properties": {"name": {"type": "string"}}},
                "AudioItemDocument": {
                    "allOf": [
                        component_ref("CollectionDocument"),
                        {"properties": {"attributes": {"$ref": "#/components/schemas/AudioData", "description": "A"}}},
                    ]
                },
                "CategoryListDocument": {
                    "allOf": [
                        component_ref("CollectionDocument"),
                        {
                            "properties": {
                                "attributes": {"$ref": "#/components/schemas/CategoryData", "description": "C"},
                                "items": {"type": "array", "items": component_ref("AudioItemDocument")},
                            }
                        },
                    ]
                },
                "OverviewDocument": {
                    "allOf": [
                        component_ref("CollectionDocument"),
                        {
                            "properties": {
                                "attributes": {"$ref": "#/components/schemas/OverviewData", "description": "O"},
                                "items": {"type": "array", "items": component_ref("CategoryListDocument")},
                            }
                        },
                    ]
                },
            }
        },
    )

    nested = [(fk.pointer, fk.target_resource) for fk in graph.resources["CategoryListDocument"].nested_fk_fields]
    assert ("/items/*/attributes/mediaId", "Media") in nested, nested


def test_body_composition_with_boolean_branch_does_not_crash(ctx):
    # Boolean schemas (`true`/`false`) inside allOf are spec-legal and must not break traversal.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/categories": {
                "post": {
                    "operationId": "createCategory",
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
            "/events": {
                "post": {
                    "operationId": "createEvent",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "allOf": [
                                True,
                                {
                                    "type": "object",
                                    "properties": {"category_id": {"type": "integer"}},
                                    "required": ["category_id"],
                                },
                            ]
                        }
                    ),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        },
    )

    bindings = {
        (slot.parameter_location.value, slot.parameter_name): (slot.resource.name, slot.resource_field)
        for slot in graph.operations["POST /events"].inputs
    }
    assert bindings.get(("body", "category_id")) == ("Category", "id"), bindings


USER_ID_LINK = [
    "#/paths/~1users/post",
    "201",
    {
        "operationRef": "#/paths/~1users~1{id}/get",
        "x-schemathesis": {"is_inferred": True},
        "parameters": {"path.id": "$response.body#/id"},
    },
]


@pytest.mark.parametrize(
    ("response_schema", "expected"),
    [
        ({"type": "object", "properties": 1}, [USER_ID_LINK]),
        ({"type": "object", "properties": {"id": None}}, [USER_ID_LINK]),
        ({"allOf": [{"type": "object", "properties": 1}]}, [USER_ID_LINK]),
        ({"type": "object", "properties": {"data": 1}}, [USER_ID_LINK]),
        ({"type": "object", "properties": {"data": True}}, []),
        ({"type": None, "properties": {}}, [USER_ID_LINK]),
        ({"type": "object", "properties": {"id": {"type": 1}}}, [USER_ID_LINK]),
    ],
    ids=[
        "properties-integer",
        "property-null",
        "all-of-properties-integer",
        "envelope-field-integer",
        "envelope-field-boolean",
        "type-null",
        "property-type-integer",
    ],
)
def test_response_schema_with_non_mapping_keyword(ctx, response_schema, expected):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/users": {
                "post": {
                    "responses": {"201": {"content": {"application/json": {"schema": response_schema}}}},
                }
            },
            "/users/{id}": {
                "get": {
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    )
    assert inferred_links(graph) == expected


def item_link(pointer):
    return [
        "#/paths/~1items/post",
        "201",
        {
            "operationRef": "#/paths/~1items~1{id}/get",
            "x-schemathesis": {"is_inferred": True},
            "parameters": {"path.id": f"$response.body#{pointer}"},
        },
    ]


ITEMS_WITH_ID = {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}


@pytest.mark.parametrize(
    ("response_schema", "expected"),
    [
        ({"allOf": [{"type": "object", "properties": {"items": None}}]}, [item_link("/items/id")]),
        ({"allOf": [{"type": "object", "properties": {"items": []}}]}, [item_link("/items/id")]),
        ({"allOf": [{"type": "object", "properties": {"items": {"type": "array", "items": None}}}]}, []),
        (
            {"allOf": [{"properties": 1}, {"type": "object", "properties": {"items": ITEMS_WITH_ID}}]},
            [item_link("/items/*/id")],
        ),
        ({"allOf": [1, {"type": "object", "properties": {"items": None}}]}, [item_link("/items/id")]),
    ],
    ids=["property-null", "property-array", "property-items-null", "branch-properties-integer", "branch-integer"],
)
def test_response_all_of_with_non_mapping_wrapper_property(ctx, response_schema, expected):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/items": {
                "post": {
                    "responses": {"201": {"content": {"application/json": {"schema": response_schema}}}},
                }
            },
            "/items/{id}": {
                "get": {
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    )
    assert inferred_links(graph) == expected


@pytest.mark.parametrize(
    ["composition", "boolean_schema"],
    [
        pytest.param("anyOf", True, id="anyOf-true"),
        pytest.param("anyOf", False, id="anyOf-false"),
        pytest.param("oneOf", True, id="oneOf-true"),
        pytest.param("oneOf", False, id="oneOf-false"),
    ],
)
def test_response_composition_with_boolean_branch_infers_link(ctx, composition, boolean_schema):
    schema = ctx.openapi.load_schema(
        {
            **operation(
                "post",
                "/items",
                "201",
                {
                    composition: [
                        boolean_schema,
                        {"type": "object", "properties": {"id": {"type": "string"}}},
                    ]
                },
            ),
            **operation("get", "/items/{id}", "200", parameters=[path_param("id")]),
        },
        version="3.1.0",
    )

    schema.as_state_machine()

    assert schema.raw_schema["paths"]["/items"]["post"]["responses"]["201"]["links"] == {
        "GetItem": {
            "operationRef": "#/paths/~1items~1{id}/get",
            "parameters": {"path.id": "$response.body#/id"},
            "x-schemathesis": {"is_inferred": True},
        }
    }


@pytest.mark.parametrize(
    ["schemas", "expected"],
    [
        (
            {
                "OrderBase": {
                    "type": "object",
                    "properties": {"customer_id": {"type": "string"}},
                    "required": ["customer_id"],
                },
                "OrderCreate": {
                    "allOf": [
                        component_ref("OrderBase"),
                        {"type": "object", "properties": {"total": {"type": "number"}}},
                    ]
                },
            },
            {"customer_id": "$response.body#/id"},
        ),
        (
            {
                "Shipping": {"type": "object", "properties": {"customer_id": {"type": "string"}}},
                "OrderCreate": {"type": "object", "properties": {"shipping": component_ref("Shipping")}},
            },
            {"shipping": {"customer_id": "$response.body#/id"}},
        ),
    ],
    ids=["all-of-reference", "nested-reference"],
)
def test_body_fields_behind_references_link_from_producer(ctx, schemas, expected):
    paths = {
        **operation("post", "/customers", "201", component_ref("Customer"), operation_id="createCustomer"),
        **operation_with_body("post", "/orders", "201", component_ref("OrderCreate"), operation_id="createOrder"),
    }
    components = {"schemas": {"Customer": SCHEMA_WITH_ID, **schemas}}
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1customers/post",
            "201",
            {
                "operationRef": "#/paths/~1orders/post",
                "requestBody": expected,
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


def test_nested_body_fk_inside_composition_branch(ctx):
    # Composition keywords inside nested objects must still be traversed for FK fields.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/warehouses": {
                "post": {
                    "operationId": "createWarehouse",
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
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "shipping": {
                                    "allOf": [
                                        {
                                            "type": "object",
                                            "properties": {"warehouse_id": {"type": "integer"}},
                                        }
                                    ]
                                }
                            },
                        }
                    ),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        },
    )

    nested_slot = next(
        (
            slot
            for operation in graph.operations.values()
            for slot in operation.inputs
            if slot.parameter_name == "shipping/warehouse_id"
        ),
        None,
    )
    assert nested_slot is not None, "nested warehouse_id behind allOf was not discovered"
    assert (nested_slot.resource.name, nested_slot.resource_field) == ("Warehouse", "id")


def test_nested_body_fk_on_update_keeps_its_target(ctx):
    # A nested `recipient.clientId` on `PUT /devices/{device_id}` names a client, not the device being updated.
    device = {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "recipient": {"type": "object", "properties": {"clientId": {"type": "string"}}},
        },
    }
    _, graph = analyze_dependencies(
        ctx,
        {
            "/clients": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "clientId", {"type": "string"}, required=None)],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/devices": {
                "post": {
                    "requestBody": ctx.openapi.request_body(device, required=None),
                    "responses": {"201": {"content": {"application/json": {"schema": device}}}},
                }
            },
            "/devices/{device_id}": {
                "put": {
                    "parameters": [ctx.openapi.parameter("path", "device_id", {"type": "string"})],
                    "requestBody": ctx.openapi.request_body(device, required=None),
                    "responses": {"200": {"content": {"application/json": {"schema": device}}}},
                }
            },
        },
    )

    assert [
        (operation, slot.resource.name, slot.resource_field)
        for operation, node in graph.operations.items()
        for slot in node.inputs
        if slot.parameter_name == "recipient/clientId"
    ] == [("POST /devices", "Client", "id"), ("PUT /devices/{device_id}", "Client", "id")]


def test_body_plural_id_array_field_produces_input_slot(ctx):
    # Plural FK array fields like `site_ids` are FKs to Site.id.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/sites": {
                "post": {
                    "operationId": "createSite",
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
            "/events": {
                "post": {
                    "operationId": "createEvent",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "site_ids": {"type": "array", "items": {"type": "integer"}},
                            },
                            "required": ["name", "site_ids"],
                        }
                    ),
                    "responses": {"201": {"description": "OK"}},
                }
            },
        },
    )

    bindings = {
        (slot.parameter_location.value, slot.parameter_name): (slot.resource.name, slot.resource_field)
        for slot in graph.operations["POST /events"].inputs
    }
    assert bindings.get(("body", "site_ids")) == ("Site", "id"), bindings


@pytest.mark.parametrize(
    ["paths", "kwargs", "version"],
    [
        (
            {
                "/test": {
                    "put": {
                        "responses": {
                            "201": {
                                "schema": {
                                    "$ref": "#/definitions/WebService",
                                }
                            }
                        }
                    }
                }
            },
            {
                "definitions": {
                    "WebService": {
                        "allOf": [],
                        "properties": {
                            "key1": {
                                "$ref": "#/definitions/WebServiceProperties",
                            }
                        },
                    },
                    "WebServiceProperties": {
                        "properties": {
                            "key2": {
                                "$ref": "",
                            }
                        }
                    },
                }
            },
            "2.0",
        ),
        (
            operation("get", "/test", "200", component_ref("EmployeesResponse")),
            {"components": {"schemas": {"EmployeesResponse": {"allOf": [{"$ref": ""}]}}}},
            "3.0.0",
        ),
    ],
)
def test_recursion(ctx, paths, kwargs, version, snapshot_json):
    _, graph = analyze_dependencies(ctx, paths, **kwargs, version=version)
    assert graph.serialize() == snapshot_json


@pytest.mark.parametrize(
    ["path", "expected"],
    [
        pytest.param("/users", "User", id="simple-plural"),
        pytest.param("/posts", "Post", id="simple-plural-posts"),
        pytest.param("/user", "User", id="already-singular"),
        pytest.param("/users/{id}", "User", id="with-path-param"),
        pytest.param("/users/{userId}", "User", id="with-named-param"),
        pytest.param("/posts/{postId}", "Post", id="posts-with-param"),
        pytest.param("/api/users", "User", id="api-prefix"),
        pytest.param("/v1/users", "User", id="version-prefix"),
        pytest.param("/api/v1/users", "User", id="api-and-version"),
        pytest.param("/api/v2/posts", "Post", id="api-v2-posts"),
        pytest.param("/users/{userId}/posts", "Post", id="nested-resource"),
        pytest.param("/users/{userId}/posts/{postId}", "Post", id="nested-with-params"),
        pytest.param("/organizations/{orgId}/teams/{teamId}/members", "Member", id="deeply-nested"),
        pytest.param("/user-profiles", "UserProfile", id="kebab-case"),
        pytest.param("/user_profiles", "UserProfile", id="snake-case"),
        pytest.param("/api-keys", "ApiKey", id="kebab-case-api-keys"),
        pytest.param("/categories", "Category", id="ies-to-y"),
        pytest.param("/statuses", "Status", id="es-to-empty"),
        pytest.param("/addresses", "Address", id="es-address"),
        pytest.param("/users/", "User", id="trailing-slash"),
        pytest.param("/api/v1/posts/", "Post", id="trailing-slash-with-prefix"),
        pytest.param("", None, id="empty path"),
    ],
)
def test_resource_name_from_path(path, expected):
    assert naming.resource_name_from_path(path) == expected


@pytest.mark.parametrize(
    ["path", "expected"],
    [
        pytest.param("/v1/users/{id}", "/users/{id}", id="v1-prefix"),
        pytest.param("/v2/orders", "/orders", id="v2-prefix"),
        pytest.param("/v10/items", "/items", id="v10-prefix"),
        pytest.param("/api/v3/items", "/items", id="api-plus-v3"),
        pytest.param("/api/users", "/users", id="api-only"),
        pytest.param("/users/{id}", "/users/{id}", id="no-prefix-unchanged"),
        pytest.param("/oauth2/files/{id}", "/oauth2/files/{id}", id="oauth2-not-stripped"),
        pytest.param("/giving/tags/{id}", "/giving/tags/{id}", id="giving-not-stripped"),
        pytest.param("/smallgroups/groups", "/smallgroups/groups", id="smallgroups-not-stripped"),
        pytest.param("/v1/", "/", id="v1-only-trailing-slash"),
        pytest.param("/v1", "/", id="v1-no-trailing"),
        pytest.param("/", "/", id="root-unchanged"),
        pytest.param("", "", id="empty-unchanged"),
    ],
)
def test_strip_version_prefix(path, expected):
    assert naming.strip_version_prefix(path) == expected


@pytest.mark.parametrize(
    ["path", "param_name", "expected"],
    [
        pytest.param("/channels/{channel_id}/notes/{id}", "id", "Note", id="id-refers-to-notes"),
        pytest.param("/channels/{channel_id}/notes/{id}", "channel_id", "Channel", id="channel_id-refers-to-channels"),
        pytest.param("/users/{user_id}/posts/{post_id}/comments/{id}", "id", "Comment", id="deeply-nested-id"),
        pytest.param(
            "/users/{user_id}/posts/{post_id}/comments/{id}", "post_id", "Post", id="deeply-nested-middle-param"
        ),
        pytest.param(
            "/organizations/{org_id}/members", "org_id", "Organization", id="param-without-following-resource"
        ),
        pytest.param("/users/{id}", "id", "User", id="simple-path-with-id"),
        pytest.param("/users/{id}/posts", None, "Post", id="no-param-name-fallback"),
        pytest.param("/users/{id}/posts/{id}", "nonexistent", "Post", id="param-not-found-fallback"),
    ],
)
def test_resource_name_from_path_with_param(path, param_name, expected):
    assert naming.resource_name_from_path(path, param_name) == expected


def test_schema_inference_discovers_state_corruption(cli, snapshot_cli, ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/products": {
                "post": {
                    "operationId": "createProduct",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "name": {"enum": ["Product"]},
                                "price": {
                                    "type": "number",
                                },
                            },
                            "required": ["name", "price"],
                        }
                    ),
                    "responses": {"201": ctx.openapi.response(PRODUCT_WITH_PRICE, description="Product created")},
                }
            },
            "/products/{productId}": {
                "get": {
                    "operationId": "getProduct",
                    "parameters": [ctx.openapi.parameter("path", "productId", {"type": "string"})],
                    "responses": {
                        "200": ctx.openapi.response(PRODUCT_WITH_PRICE, description="Product details"),
                        "404": {"description": "Not found"},
                    },
                },
                "patch": {
                    "operationId": "updateProduct",
                    "parameters": [ctx.openapi.parameter("path", "productId", {"type": "string"})],
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
                        }
                    ),
                    "responses": {"204": {"description": "Updated"}, "404": {"description": "Not found"}},
                },
            },
        }
    )

    products = {}
    next_id = 1

    @app.route("/products", methods=["POST"])
    def create_product():
        nonlocal next_id
        data = request.get_json() or {}
        if not isinstance(data, dict):
            return {"error": "Invalid input"}, 400
        if not isinstance(data.get("price", 0), ((int, float))):
            return {"error": "Invalid price"}, 400

        product_id = str(next_id)
        next_id += 1

        products[product_id] = {
            "id": product_id,
            "name": str(data.get("name", "Product")),
            "price": float(data.get("price", 9.99)),
            "corrupted": False,
        }

        return jsonify(
            {
                "id": product_id,
                "name": products[product_id]["name"],
                "price": products[product_id]["price"],
            }
        ), 201

    @app.route("/products/<product_id>", methods=["GET"])
    def get_product(product_id):
        if product_id not in products:
            return "", 404

        product = products[product_id]

        # Corrupted products return null price (violates schema)
        if product.get("corrupted"):
            return jsonify(
                {
                    "id": "1",
                    "name": product["name"],
                    "price": None,  # Schema requires number, not null
                }
            ), 200

        return jsonify({"id": product_id, "name": product["name"], "price": product["price"]}), 200

    @app.route("/products/<product_id>", methods=["PATCH"])
    def update_product(product_id):
        if product_id not in products:
            return "", 404

        data = request.get_json() or {}
        if not isinstance(data, dict):
            return {"error": "Invalid input"}, 400

        # PATCH with empty body corrupts internal state
        if not data.get("name") and not data.get("price"):
            products[product_id]["corrupted"] = True
        else:
            if "name" in data:
                products[product_id]["name"] = str(data["name"])
            if "price" in data:
                products[product_id]["price"] = float(data["price"])

        return "", 204

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "-c response_schema_conformance",
            "--mode=positive",
            "--phases=stateful",
        )
        == snapshot_cli
    )


def test_stateful_discovers_bug_with_no_body_producer_with_explicit_links_mixed_with_others(cli, snapshot_cli, ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/sessions": {
                "post": {
                    "operationId": "createSession",
                    "responses": {
                        "201": {
                            "description": "Session created",
                            "content": {"application/json": {"schema": SCHEMA_WITH_ID}},
                            "links": {
                                "GetSession": {
                                    "operationId": "getSession",
                                    "parameters": {"sessionId": "$response.body#/id"},
                                }
                            },
                        }
                    },
                }
            },
            "/sessions/{sessionId}": {
                "get": {
                    "operationId": "getSession",
                    "parameters": [ctx.openapi.parameter("path", "sessionId", {"type": "string"})],
                    "responses": {
                        "200": {
                            "content": {"application/json": {"schema": SCHEMA_WITH_ID}},
                        },
                        "404": {"description": "Not found"},
                    },
                }
            },
            "/workspaces": {
                "post": {
                    "operationId": "createWorkspace",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        }
                    ),
                    "responses": {
                        "201": {
                            "content": {"application/json": {"schema": SCHEMA_WITH_ID}},
                            "links": {
                                "GetWorkspace": {
                                    "operationId": "getWorkspace",
                                    "parameters": {"workspaceId": "$response.body#/id"},
                                }
                            },
                        }
                    },
                }
            },
            "/workspaces/{workspaceId}": {
                "get": {
                    "operationId": "getWorkspace",
                    "parameters": [ctx.openapi.parameter("path", "workspaceId", {"type": "string"})],
                    "responses": {
                        "200": {
                            "content": {"application/json": {"schema": SCHEMA_WITH_ID}},
                        },
                        "404": {"description": "Not found"},
                    },
                }
            },
        }
    )

    sessions = {}

    @app.route("/sessions", methods=["POST"])
    def create_session():
        session_id = str(uuid.uuid4())
        sessions[session_id] = {"id": session_id}
        return jsonify({"id": session_id}), 201

    @app.route("/sessions/<session_id>", methods=["GET"])
    def get_session(session_id):
        if session_id not in sessions:
            return "", 404
        # Always fails with 500 for valid sessions
        return jsonify({"error": "Internal error"}), 500

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "-c not_a_server_error",
            "--phases=stateful",
        )
        == snapshot_cli
    )


def _customer_order_app(ctx, create_customer_body, create_order):
    order_response_schema = {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "customer_id": {"type": "string"},
            "total": {"type": "number"},
        },
        "required": ["id", "customer_id", "total"],
    }

    app = ctx.openapi.make_flask_app(
        {
            "/customers": {
                "post": {
                    "operationId": "createCustomer",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        }
                    ),
                    "responses": {"201": ctx.openapi.response(SCHEMA_WITH_ID, description="Customer created")},
                }
            },
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "requestBody": ctx.openapi.request_body(ORDER_REQUEST_WITH_CUSTOMER),
                    "responses": {"201": ctx.openapi.response(order_response_schema, description="Order created")},
                }
            },
        }
    )

    customers: set[str] = set()

    @app.route("/customers", methods=["POST"])
    def create_customer():
        if not isinstance(request.get_json() or {}, dict):
            return {"error": "Invalid input"}
        customers.add("customer-1")
        return jsonify(create_customer_body), 201

    @app.route("/orders", methods=["POST"])
    def orders():
        data = request.get_json() or {}
        if not isinstance(data, dict):
            return {"error": "Invalid input"}
        return create_order(data.get("customer_id"), customers)

    return app


def test_stateful_discovers_requestbody_dependency_bug(cli, snapshot_cli, ctx):
    def create_order(customer_id, customers):
        if not isinstance(customer_id, (str, int)):
            return jsonify({"detail": "Invalid customer_id"}), 400
        if customer_id in customers:
            # Bug: server returns `total` as a string while the response schema declares it a number.
            return jsonify({"id": "order-1", "customer_id": customer_id, "total": "0"}), 201
        return jsonify({"detail": "Customer does not exist"}), 404

    app = _customer_order_app(ctx, {"id": "customer-1"}, create_order)
    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "-c response_schema_conformance",
            "--phases=stateful",
        )
        == snapshot_cli
    )


def test_stateful_discovers_invalid_resource_id_bug(cli, snapshot_cli, ctx):
    def create_order(customer_id, customers):
        if customer_id not in customers:
            # Bug: response missing required `customer_id` field.
            return jsonify({"id": "order-1", "total": 0}), 201
        return jsonify({"id": "order-1", "customer_id": customer_id, "total": 0}), 201

    app = _customer_order_app(ctx, {"id": "customer-1"}, create_order)
    # Only an occasional fresh `customer_id` hits the bug, so the run needs many scenarios to find it.
    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=100",
            "-c response_schema_conformance",
            "--phases=stateful",
        )
        == snapshot_cli
    )


def test_schema_inference_link_extraction_fails_due_to_producer_missing_id(cli, snapshot_cli, ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/products": {
                "post": {
                    "operationId": "createProduct",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "name": {"enum": ["Product"]},
                                "price": {"type": "number"},
                            },
                            "required": ["name", "price"],
                        }
                    ),
                    "responses": {"201": ctx.openapi.response(PRODUCT_WITH_PRICE, description="Product created")},
                }
            },
            "/products/{productId}": {
                "get": {
                    "operationId": "getProduct",
                    "parameters": [ctx.openapi.parameter("path", "productId", {"type": "string"})],
                    "responses": {
                        "200": ctx.openapi.response(PRODUCT_WITH_PRICE, description="Product details"),
                        "404": {"description": "Not found"},
                    },
                }
            },
        }
    )

    products = {}
    next_id = 1

    @app.route("/products", methods=["POST"])
    def create_product():
        nonlocal next_id
        data = request.get_json() or {}

        if not isinstance(data, dict):
            return {"error": "Invalid input"}
        product_id = str(next_id)
        next_id += 1

        products[product_id] = {
            "id": product_id,
            "name": str(data.get("name", "Product")),
            "price": float(data.get("price", 9.99)),
        }

        # Producer response is missing the expected 'id' field, so link extraction fails
        return jsonify({"name": products[product_id]["name"], "price": products[product_id]["price"]}), 201

    @app.route("/products/<product_id>", methods=["GET"])
    def get_product(product_id):
        if product_id not in products:
            return "", 404
        p = products[product_id]
        return jsonify({"id": p["id"], "name": p["name"], "price": p["price"]}), 200

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "-c not_a_server_error",
            "--mode=positive",
            "--phases=stateful",
        )
        == snapshot_cli
    )


def test_stateful_discovers_requestbody_dependency_bug_producer_missing_field(cli, snapshot_cli, ctx):
    def create_order(customer_id, customers):
        if not isinstance(customer_id, str):
            return {"error": "Invalid input"}
        if customer_id in customers:
            return jsonify({"id": "order-1", "customer_id": customer_id, "total": "0"}), 201
        return jsonify({"detail": "Customer does not exist"}), 404

    app = _customer_order_app(ctx, {}, create_order)
    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "-c not_a_server_error",
            "--phases=stateful",
        )
        == snapshot_cli
    )


def test_schemathesis_stateful_finds_checksum_match_bug(ctx, cli, snapshot_cli):
    openapi = {
        "openapi": "3.0.0",
        "info": {"title": "Minimal Blog", "version": "1.0.0"},
        "paths": {
            "/posts": {
                "post": {
                    "operationId": "createPost",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"body": {"type": "string"}},
                            "required": ["body"],
                        }
                    ),
                    "responses": {
                        "201": ctx.openapi.response(
                            {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "checksum": {"type": "string"},
                                    "body": {"type": "string"},
                                },
                                "required": ["id", "checksum", "body"],
                            },
                            description="Created post",
                        )
                    },
                }
            },
            "/posts/{postId}": {
                "put": {
                    "operationId": "updatePost",
                    "parameters": [ctx.openapi.parameter("path", "postId", {"type": "string"})],
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "checksum": {"type": "string"},
                                "body": {"type": "string"},
                            },
                            "required": ["checksum", "body"],
                        }
                    ),
                    "responses": {
                        "204": {"description": "Updated"},
                        "500": {"description": "Found checksum match"},
                        "404": {"description": "Not found"},
                    },
                }
            },
        },
    }

    app = ctx.openapi.make_flask_app_from_schema(openapi)
    posts = {}
    next_id = 1

    def make_checksum():
        # deterministic simple checksum for stable snapshots
        return "fixed-checksum"

    @app.route("/posts", methods=["POST"])
    def create_post():
        nonlocal next_id
        data = request.get_json() or {}
        if not isinstance(data, dict):
            return {"error": "Invalid input"}

        post_id = str(next_id)
        next_id += 1
        checksum = make_checksum()
        posts[post_id] = {"id": post_id, "body": data.get("body", ""), "checksum": checksum}
        return jsonify({"id": post_id, "checksum": checksum, "body": posts[post_id]["body"]}), 201

    @app.route("/posts/<post_id>", methods=["PUT"])
    def update_post(post_id):
        if post_id not in posts:
            return jsonify({"detail": "not found"}), 404
        payload = request.get_json() or {}
        if not isinstance(payload, dict):
            return {"error": "Invalid input"}

        stored = posts[post_id]
        # Planted bug: return 500 when checksums match
        if payload.get("checksum") == stored.get("checksum"):
            return jsonify({"detail": "Found checksum match"}), 500
        stored["body"] = payload.get("body", stored["body"])
        return "", 204

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "--mode=positive",
            "-c not_a_server_error",
            "--phases=stateful",
        )
        == snapshot_cli
    )


VERSIONED_ITEM = {
    "type": "object",
    "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "version": {"type": "string"}},
}


def versioned_item_reading(version):
    return {"type": "object", "properties": {**VERSIONED_ITEM["properties"], "version": version}}


def enveloped_item_reading(version):
    return {"type": "object", "properties": {"data": versioned_item_reading(version)}}


def versioned_item_paths(*, create=True, read=VERSIONED_ITEM, version=None, label=None):
    update_properties = {"name": {"type": "string"}, "version": {"type": "string"} if version is None else version}
    if label is not None:
        update_properties["label"] = label
    item = {
        "parameters": [path_param("itemId", "integer")],
        "put": {
            "requestBody": {
                "content": {"application/json": {"schema": {"type": "object", "properties": update_properties}}}
            },
            "responses": {"204": {"description": "Updated"}},
        },
    }
    if read is not None:
        item["get"] = json_response("200", read)
    paths = {"/items/{itemId}": item}
    if create:
        paths["/items"] = {
            "post": {
                "requestBody": {
                    "content": {
                        "application/json": {"schema": {"type": "object", "properties": {"name": {"type": "string"}}}}
                    }
                },
                **json_response(
                    "201", {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}
                ),
            }
        }
    return paths


READ_TO_UPDATE = [
    "#/paths/~1items~1{itemId}/get",
    "200",
    {
        "operationRef": "#/paths/~1items~1{itemId}/put",
        "parameters": {"path.itemId": "$response.body#/id"},
        "x-schemathesis": {"is_inferred": True},
    },
]
READ_TO_UPDATE_ECHOING_VERSION = [
    "#/paths/~1items~1{itemId}/get",
    "200",
    {
        "operationRef": "#/paths/~1items~1{itemId}/put",
        "parameters": {"path.itemId": "$request.path.itemId"},
        "requestBody": {"version": "$response.body#/version"},
        "x-schemathesis": {"is_inferred": True, "merge_body": True},
    },
]
ENVELOPED_READ_TO_UPDATE = [
    "#/paths/~1items~1{itemId}/get",
    "200",
    {
        "operationRef": "#/paths/~1items~1{itemId}/put",
        "parameters": {"path.itemId": "$response.body#/data/id"},
        "x-schemathesis": {"is_inferred": True},
    },
]
ENVELOPED_READ_TO_UPDATE_ECHOING_VERSION = [
    "#/paths/~1items~1{itemId}/get",
    "200",
    {
        "operationRef": "#/paths/~1items~1{itemId}/put",
        "parameters": {"path.itemId": "$request.path.itemId"},
        "requestBody": {"version": "$response.body#/data/version"},
        "x-schemathesis": {"is_inferred": True, "merge_body": True},
    },
]
CREATE_TO_UPDATE = [
    "#/paths/~1items/post",
    "201",
    {
        "operationRef": "#/paths/~1items~1{itemId}/put",
        "parameters": {"path.itemId": "$response.body#/id"},
        "x-schemathesis": {"is_inferred": True},
    },
]
CREATE_TO_READ = [
    "#/paths/~1items/post",
    "201",
    {
        "operationRef": "#/paths/~1items~1{itemId}/get",
        "parameters": {"path.itemId": "$response.body#/id"},
        "x-schemathesis": {"is_inferred": True},
    },
]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ]),
        ({"version": {"type": "string", "readOnly": True}}, [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ]),
        ({"version": {}}, [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ]),
        (
            {"version": {"type": "string", "enum": ["queued", "success", "failed"]}},
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success", "failed"]},
                "read": versioned_item_reading({"type": "string", "enum": ["queued", "success"]}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success", "failed"]},
                "read": versioned_item_reading({"type": "string", "enum": ["queued", "running", "success"]}),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success", "failed"]},
                "read": versioned_item_reading(component_ref("RunState")),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success", "failed"]},
                "read": versioned_item_reading({"allOf": [component_ref("RunState")]}),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "allOf": [{"enum": ["queued", "success"]}]},
                "read": versioned_item_reading({"type": "string", "enum": ["queued", "running"]}),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success"]},
                "read": versioned_item_reading({"type": "string", "const": "running"}),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success"]},
                "read": versioned_item_reading(
                    {"type": "string", "enum": ["queued", "success", None], "nullable": True}
                ),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success", None], "nullable": True},
                "read": versioned_item_reading(
                    {"type": "string", "enum": ["queued", "success", None], "nullable": True}
                ),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": versioned_item_reading(
                    {"type": "string", "enum": ["queued", None], "allOf": [{"type": "string", "nullable": True}]}
                ),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": versioned_item_reading(
                    {"type": "string", "nullable": True, "enum": ["queued", None], "allOf": [{"type": "string"}]}
                ),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": versioned_item_reading(
                    {"type": "string", "nullable": True, **component_ref("ReadStateWithNull")}
                ),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": versioned_item_reading({"type": "string", **component_ref("ReadStateWithNull")}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "number", "enum": [1.0, 2.0]},
                "read": versioned_item_reading({"type": "number", "enum": [1, 2]}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success"]},
                "read": versioned_item_reading({"type": "string", "enum": ["queued", "success", False]}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "integer", "enum": [1, 2]},
                "read": versioned_item_reading({"type": "integer", "enum": [1, True]}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success"]},
                "read": versioned_item_reading(
                    {"type": "string", "enum": ["queued", "success", None], "x-nullable": True}
                ),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "success"]},
                "read": versioned_item_reading({"type": "string", "enum": ["queued", "success"], "nullable": True}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": versioned_item_reading({"type": "string", "enum": ["queued"], "x-nullable": True}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "integer", "enum": [1, 2], "allOf": [{"type": "number"}]},
                "read": versioned_item_reading({"type": "integer", "enum": [1]}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        ({"read": None}, [CREATE_TO_UPDATE]),
        ({"read": {"type": "object"}}, [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ]),
        (
            {
                "label": {"type": "string"},
                "read": {
                    "type": "object",
                    "properties": {
                        **VERSIONED_ITEM["properties"],
                        "tags": {"type": "array", "items": component_ref("Tag")},
                    },
                },
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {"create": False},
            [
                [
                    "#/paths/~1items~1{itemId}/put",
                    "204",
                    {
                        "operationRef": "#/paths/~1items~1{itemId}/get",
                        "parameters": {"path.itemId": "$request.path.itemId"},
                        "x-schemathesis": {"is_inferred": True},
                    },
                ],
                READ_TO_UPDATE,
            ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": enveloped_item_reading({"type": "string", "enum": ["queued", "running"]}),
            },
            [ENVELOPED_READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued", "running"]},
                "read": enveloped_item_reading({"type": "string", "enum": ["queued"]}),
            },
            [ENVELOPED_READ_TO_UPDATE, ENVELOPED_READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {"version": {"type": "string", "enum": ["queued"]}, "read": versioned_item_reading(True)},
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "allOf": [component_ref("RunState")]},
                "read": versioned_item_reading({"type": "string", "enum": ["running"]}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": versioned_item_reading({"enum": ["queued", "running"]}),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": versioned_item_reading(
                    {"type": "string", "enum": ["queued", "running"], "allOf": [{"type": "string"}]}
                ),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "number", "enum": [1.0]},
                "read": versioned_item_reading({"type": "number", "enum": [1], "allOf": [{"type": "integer"}]}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "integer", "enum": [1]},
                "read": versioned_item_reading({"type": "integer", "enum": [1, 1.5]}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": versioned_item_reading({"type": "string", "allOf": [component_ref("Missing")]}),
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "version": {"type": "string", "enum": ["queued"]},
                "read": versioned_item_reading(component_ref("NestedState")),
            },
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
    ],
    ids=[
        "echoed",
        "read-only-in-update",
        "untyped-in-update",
        "enum-in-update-only",
        "read-enum-accepted-by-update",
        "read-enum-rejected-by-update",
        "referenced-read-enum-rejected-by-update",
        "all-of-referenced-read-enum-rejected-by-update",
        "read-enum-rejected-by-all-of-update-enum",
        "read-const-rejected-by-update",
        "nullable-read-enum-rejected-by-update",
        "read-null-accepted-by-nullable-update",
        "read-null-outside-type-under-nullable-branch-ignored",
        "read-null-through-nullable-parent-rejected-by-update",
        "read-null-through-nullable-next-to-reference-rejected-by-update",
        "read-null-outside-referenced-type-ignored",
        "integer-read-enum-accepted-by-float-update-enum",
        "read-enum-value-outside-type-ignored",
        "read-boolean-outside-integer-type-ignored",
        "swagger-nullable-read-enum-rejected-by-update",
        "nullable-read-enum-without-null-accepted-by-update",
        "swagger-nullable-read-enum-without-null-accepted-by-update",
        "integer-update-enum-under-number-all-of",
        "no-item-read",
        "item-read-declares-no-fields",
        "nested-list-field-not-echoed",
        "no-create",
        "read-enum-in-envelope-rejected-by-update",
        "read-enum-in-envelope-accepted-by-update",
        "read-field-without-schema-echoed",
        "update-enum-behind-reference-echoed",
        "untyped-read-enum-rejected-by-update",
        "same-type-all-of-read-enum-rejected-by-update",
        "number-read-enum-under-integer-all-of-accepted",
        "read-fraction-outside-integer-type-ignored",
        "unresolvable-read-reference-echoed",
        "recursive-read-enum-rejected-by-update",
    ],
)
def test_update_echoes_values_only_item_read_returns(ctx, kwargs, expected):
    _, graph = analyze_dependencies(
        ctx,
        versioned_item_paths(**kwargs),
        components={
            "schemas": {
                "Tag": {"type": "object", "properties": {"id": {"type": "integer"}, "label": {"type": "string"}}},
                "RunState": {"type": "string", "enum": ["queued", "running", "success", "failed"]},
                "ReadStateWithNull": {"type": "string", "enum": ["queued", None]},
                "NestedState": {
                    "type": "string",
                    "enum": ["queued", "running"],
                    "allOf": [component_ref("NestedState")],
                },
            }
        },
    )
    assert inferred_links(graph) == expected


@pytest.mark.parametrize(
    ("version", "update_version"),
    [
        ("3.0.2", {"type": "string", "allOf": [component_ref("UpdateState")]}),
        ("3.1.0", {"type": "string", **component_ref("UpdateState")}),
    ],
    ids=["all-of", "sibling"],
)
@pytest.mark.parametrize(
    ("read_version", "expected"),
    [
        ({"type": "string", "enum": ["queued", "running"]}, [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ]),
        (
            {"type": "string", "enum": ["queued", "success", "failed"]},
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
    ],
    ids=["read-enum-rejected-by-update", "equal-enums-echoed"],
)
def test_update_echo_checks_update_enum_behind_reference(ctx, version, update_version, read_version, expected):
    _, graph = analyze_dependencies(
        ctx,
        versioned_item_paths(version=update_version, read=versioned_item_reading(read_version)),
        version=version,
        components={"schemas": {"UpdateState": {"type": "string", "enum": ["queued", "success", "failed"]}}},
    )
    assert inferred_links(graph) == expected


def test_update_does_not_echo_read_values_outside_enum_next_to_reference(ctx):
    state = {"type": "string", **component_ref("State")}
    _, graph = analyze_dependencies(
        ctx,
        versioned_item_paths(
            version={**state, "enum": ["queued"]}, read=versioned_item_reading({**state, "enum": ["queued", "running"]})
        ),
        version="3.1.0",
        components={"schemas": {"State": {"description": "Current state"}}},
    )
    assert inferred_links(graph) == [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ]


@pytest.mark.parametrize(
    ("update_version", "expected"),
    [
        (
            {"type": "string", "enum": ["queued", "success", None], "allOf": [{"type": "string", "nullable": True}]},
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {"type": "string", "enum": ["queued", "success", None], "allOf": [component_ref("NullableString")]},
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {"type": "string", "enum": ["queued", "success", None], "allOf": [component_ref("NullableValue")]},
            [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {
                "type": "string",
                "nullable": True,
                "enum": ["queued", "success", None],
                "allOf": [component_ref("NullableString")],
            },
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        (
            {"type": "string", "nullable": True, "enum": ["queued", "success", None], "allOf": [{"type": "string"}]},
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
        ({"type": "string", **component_ref("StateWithNull")}, [READ_TO_UPDATE, CREATE_TO_UPDATE, CREATE_TO_READ]),
        (
            {"type": "string", "nullable": True, **component_ref("StateWithNull")},
            [READ_TO_UPDATE, READ_TO_UPDATE_ECHOING_VERSION, CREATE_TO_UPDATE, CREATE_TO_READ],
        ),
    ],
    ids=[
        "nullable-branch-under-non-null-update",
        "referenced-nullable-branch-under-non-null-update",
        "referenced-untyped-nullable-branch-under-non-null-update",
        "nullable-update-with-nullable-branch-echoed",
        "nullable-update-with-non-null-branch-echoed",
        "update-reference-enum-null-outside-type",
        "nullable-next-to-update-reference-echoed",
    ],
)
def test_update_echo_accepts_null_only_where_every_all_of_branch_does(ctx, update_version, expected):
    _, graph = analyze_dependencies(
        ctx,
        versioned_item_paths(
            version=update_version,
            read=versioned_item_reading({"type": "string", "enum": ["queued", None], "nullable": True}),
        ),
        components={
            "schemas": {
                "NullableString": {"type": "string", "nullable": True},
                "NullableValue": {"nullable": True},
                "StateWithNull": {"type": "string", "enum": ["queued", "success", None]},
            }
        },
    )
    assert inferred_links(graph) == expected


def test_echoed_update_field_in_dependency_graph(ctx, snapshot_json):
    _, graph = analyze_dependencies(ctx, versioned_item_paths())
    assert graph.serialize() == snapshot_json


# Only the item GET returns the version, under a different model than creation returns.
def test_stateful_echoes_version_returned_only_by_item_get(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/NewItem"}),
                    "responses": {
                        "201": ctx.openapi.response({"$ref": "#/components/schemas/NewItem"}, description="Created")
                    },
                }
            },
            "/items/{itemId}": {
                "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "integer"})],
                "get": {
                    "responses": {
                        "200": ctx.openapi.response({"$ref": "#/components/schemas/Item"}),
                        "404": {"description": "Not found"},
                    }
                },
                "put": {
                    "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Item"}),
                    "responses": {"204": {"description": "Updated"}, "404": {"description": "Not found"}},
                },
            },
        },
        components={
            "schemas": {
                "NewItem": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                    "required": ["name"],
                },
                "Item": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        "version": {"type": "string"},
                    },
                    "required": ["name"],
                },
            }
        },
    )
    items = {}

    @app.route("/items", methods=["POST"])
    def create_item():
        data = request.get_json()
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            return jsonify({"detail": "invalid"}), 400
        item_id = len(items) + 1
        items[item_id] = {"id": item_id, "name": data["name"], "version": "v-3f9a1"}
        return jsonify({"id": item_id, "name": data["name"]}), 201

    @app.route("/items/<int:item_id>", methods=["GET"])
    def get_item(item_id):
        if item_id not in items:
            return jsonify({"detail": "not found"}), 404
        return jsonify(items[item_id]), 200

    @app.route("/items/<int:item_id>", methods=["PUT"])
    def update_item(item_id):
        if item_id not in items:
            return jsonify({"detail": "not found"}), 404
        data = request.get_json()
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            return jsonify({"detail": "invalid"}), 400
        if data.get("version") == items[item_id]["version"]:
            return jsonify({"detail": "conflict handling crashed"}), 500
        return "", 204

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "--mode=positive",
            "-c not_a_server_error",
            "--phases=stateful",
        )
        == snapshot_cli
    )


def test_stateful_bug_when_link_always_used(cli, snapshot_cli, ctx):
    item_schema = {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "name": {"type": "string"},
        },
        "required": ["id", "name"],
    }

    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        }
                    ),
                    "responses": {
                        "201": {
                            "description": "Item created",
                            "content": {"application/json": {"schema": item_schema}},
                            "links": {
                                "GetItem": {
                                    "operationId": "getItem",
                                    "parameters": {
                                        "id": "$response.body#/id",
                                        # Link always provides json
                                        "format": "json",
                                    },
                                }
                            },
                        }
                    },
                }
            },
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [
                        ctx.openapi.parameter("path", "id", {"type": "string"}),
                        ctx.openapi.parameter(
                            "query", "format", {"type": "string", "enum": ["json", "xml"]}, required=False
                        ),
                    ],
                    "responses": {
                        "200": ctx.openapi.response(item_schema, description="Item details"),
                        "404": {"description": "Not found"},
                    },
                }
            },
        }
    )

    items = {}
    next_id = 1

    @app.route("/items", methods=["POST"])
    def create_item():
        nonlocal next_id
        data = request.get_json() or {}

        if not isinstance(data, dict):
            return {"error": "Invalid input"}

        item_id = str(next_id)
        next_id += 1

        items[item_id] = {
            "id": item_id,
            "name": data.get("name", "Item"),
        }

        return jsonify({"id": item_id, "name": items[item_id]["name"]}), 201

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        if item_id not in items:
            return "", 404

        format_param = request.args.get("format", "json")
        if format_param != "json":
            return {"error": "xml format not implemented"}, 500

        item = items[item_id]
        return jsonify({"id": item["id"], "name": item["name"]}), 200

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "--seed=1",
            "-c not_a_server_error",
            "--phases=stateful",
        )
        == snapshot_cli
    )


def customer_post(*, operation_id="createCustomer", response_schema=None, links=None):
    endpoint = {
        "post": {
            "operationId": operation_id,
            "responses": {
                "201": {
                    "description": "Created",
                    "content": {"application/json": {"schema": response_schema or SCHEMA_WITH_ID}},
                }
            },
        }
    }
    if links:
        endpoint["post"]["responses"]["201"]["links"] = links
    return {"/customers": endpoint}


def order_post(
    *, operation_id="createOrder", parameter_name="customer_id", parameter_in="path", use_request_body=False
):
    endpoint = {
        "post": {
            "operationId": operation_id,
            "responses": {
                "201": {
                    "description": "Created",
                    "content": {"application/json": {"schema": ORDER_RESPONSE if use_request_body else SCHEMA_WITH_ID}},
                }
            },
        }
    }

    if use_request_body:
        endpoint["post"]["requestBody"] = {
            "content": {"application/json": {"schema": ORDER_REQUEST_WITH_CUSTOMER}},
            "required": True,
        }
    else:
        endpoint["post"]["parameters"] = [
            {"name": parameter_name, "in": parameter_in, "required": True, "schema": {"type": "string"}}
        ]

    return {"/orders": endpoint}


def customer_get(*, operation_id="getCustomer", parameter_name="customer_id"):
    return {
        f"/customers/{{{parameter_name}}}": {
            "get": {
                "operationId": operation_id,
                "parameters": [{"name": parameter_name, "in": "path", "required": True, "schema": {"type": "string"}}],
                "responses": {
                    "200": {
                        "description": "OK",
                        "content": {"application/json": {"schema": SCHEMA_WITH_ID}},
                    }
                },
            }
        }
    }


def link(target_operation, parameters=None, request_body=None, use_ref=False):
    if use_ref:
        link_def = {"operationRef": target_operation}
    else:
        link_def = {"operationId": target_operation}

    if parameters:
        link_def["parameters"] = parameters
    if request_body:
        link_def["requestBody"] = request_body

    return link_def


@pytest.mark.parametrize(
    ["schema", "expected"],
    [
        pytest.param(
            {
                **customer_post(
                    links={"CreateOrder": link("createOrder", parameters={"customer_id": "$response.body#/id"})}
                ),
                **order_post(),
            },
            0,
            id="duplicate-link-with-operationid",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "CreateOrder": link(
                            "#/paths/~1orders/post",
                            parameters={"customer_id": "$response.body#/id"},
                            use_ref=True,
                        )
                    }
                ),
                **order_post(),
            },
            0,
            id="duplicate-link-with-operationref",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "CreateOrder": link(
                            "#/paths/~1orders/post",
                            parameters={"path.customer_id": "$response.body#/id"},
                            use_ref=True,
                        )
                    }
                ),
                **order_post(),
            },
            0,
            id="duplicate-link-with-operationref-already-normalized",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "PostCustomer": link(
                            "#/paths/~1customers/post",
                            parameters={"query.something-else": "$response.body#/id"},
                            use_ref=True,
                        )
                    }
                ),
                **order_post(),
            },
            1,
            id="existing-link-name",
        ),
        pytest.param(
            {
                **customer_post(
                    links={"CreateOrder": link("createOrder", parameters={"user_id": "$response.body#/id"})}
                ),
                **order_post(),
            },
            1,
            id="different-parameter-name",
        ),
        pytest.param(
            {
                **customer_post(
                    links={"GetCustomer": link("getCustomer", parameters={"customer_id": "$response.body#/id"})}
                ),
                **customer_get(),
                **order_post(),
            },
            2,
            id="different-target-operation",
        ),
        pytest.param(
            {
                **customer_post(
                    links={"CreateOrder": link("createOrder", request_body={"customer_id": "$response.body#/id"})}
                ),
                **order_post(use_request_body=True),
            },
            0,
            id="duplicate-link-with-requestbody",
        ),
        pytest.param(
            {
                **customer_post(),
                **order_post(),
            },
            1,
            id="no-existing-links",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "CreateOrder": link(
                            "createOrder",
                            request_body={
                                "customer_id": "$response.body#/id",
                                "order_type": "standard",
                            },
                        )
                    }
                ),
                **order_post(use_request_body=True),
            },
            0,
            id="inferred-subset-of-explicit-link",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "CreateOrder": link(
                            "createOrder",
                            parameters={
                                "customer_id": "$response.body#/id",
                                "priority": "high",
                            },
                        )
                    }
                ),
                # Inference would only find customer_id
                **order_post(parameter_in="query"),
            },
            0,
            id="inferred-parameter-subset-of-explicit",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "CreateOrder": link(
                            "createOrder",
                            parameters={"customer_id": "$response.body#/id"},
                        )
                    }
                ),
                **order_post(parameter_name="customer_id", parameter_in="query"),
            },
            0,
            id="inferred-equals-explicit-parameters",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "CreateOrder": link(
                            "createOrder",
                            parameters={"customer_id": "$response.body#/id"},
                            request_body={"order_type": "standard"},
                        )
                    }
                ),
                **order_post(parameter_name="customer_id", parameter_in="query"),
            },
            0,
            id="empty-inferred-body-is-subset",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "CreateOrder": link(
                            "createOrder",
                            request_body="$response.body#/customer_data",
                        )
                    }
                ),
                **order_post(use_request_body=True),
            },
            1,
            id="body-type-mismatch-string-vs-dict",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "CreateOrder": link(
                            "createOrder",
                            parameters={"customer_id": "$response.body#/id"},
                        )
                    }
                ),
                **order_post(use_request_body=True),
            },
            1,
            id="inferred-body-not-subset-of-empty",
        ),
        pytest.param(
            {
                **customer_post(
                    links={
                        "CreateOrder": link(
                            "createOrder",
                            request_body={"customer_id": "$response.body#/name"},
                        )
                    }
                ),
                **order_post(use_request_body=True),
            },
            1,
            id="body-field-value-mismatch",
        ),
    ],
)
def test_inject_links_deduplication(ctx, schema, expected):
    schema = ctx.openapi.load_schema(schema)
    assert dependencies.inject_links(schema) == expected


def test_inject_links_skips_link_missing_operation_ref_and_id(ctx):
    schema_dict = {
        "/users": {
            "post": {
                "operationId": "createUser",
                "responses": {
                    "201": {
                        "description": "Created",
                        "content": {"application/json": {"schema": SCHEMA_WITH_ID}},
                        "links": {"InvalidLink": {}},
                    }
                },
            }
        },
        "/users/{id}": {
            "get": {
                "operationId": "getUser",
                "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                "responses": {"200": {"description": "OK"}},
            }
        },
    }

    schema = ctx.openapi.load_schema(schema_dict)

    assert dependencies.inject_links(schema) == 1
    assert schema.raw_schema["paths"]["/users"]["post"]["responses"]["201"]["links"] == {
        "InvalidLink": {},
        "GetUser": {
            "operationRef": "#/paths/~1users~1{id}/get",
            "parameters": {"path.id": "$response.body#/id"},
            "x-schemathesis": {"is_inferred": True},
        },
    }


def test_inject_links_with_reference_to_components(ctx):
    schema_dict = {
        "/users": {
            "post": {
                "operationId": "createUser",
                "responses": {
                    "201": {
                        "description": "Created",
                        "content": {"application/json": {"schema": SCHEMA_WITH_ID}},
                        "links": {"InvalidLink": {"$ref": "#/components/links/ExampleLink"}},
                    }
                },
            }
        },
        "/users/{id}": {
            "get": {
                "operationId": "getUser",
                "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                "responses": {"200": {"description": "OK"}},
            }
        },
    }

    schema = ctx.openapi.load_schema(
        schema_dict,
        components={
            "links": {
                "ExampleLink": {
                    "operationId": "getUser",
                }
            }
        },
    )

    assert dependencies.inject_links(schema) == 1


def test_paginated_list_links_to_detail_through_identifier(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/v1/images/": {
                "get": {
                    "operationId": "listImages",
                    "responses": {"200": ctx.openapi.response({"$ref": "#/components/schemas/PaginatedImageList"})},
                }
            },
            "/v1/images/{identifier}/": {
                "get": {
                    "operationId": "getImage",
                    "parameters": [ctx.openapi.parameter("path", "identifier", {"type": "string"})],
                    "responses": {"200": ctx.openapi.response({"$ref": "#/components/schemas/Image"})},
                }
            },
        },
        components={
            "schemas": {
                "Image": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}},
                    "required": ["id"],
                },
                "PaginatedImageList": {
                    "type": "object",
                    "properties": {
                        "results": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/Image"},
                        }
                    },
                    "required": ["results"],
                },
            }
        },
    )
    requested_identifiers = []

    @app.route("/v1/images/", methods=["GET"])
    def list_images():
        return jsonify({"results": [{"id": "openverse-image-id"}]})

    @app.route("/v1/images/<identifier>/", methods=["GET"])
    def get_image(identifier):
        requested_identifiers.append(identifier)
        return jsonify({"id": identifier})

    schema = schemathesis.openapi.from_wsgi("/openapi.json", app=app)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])

    assert dependencies.inject_links(schema) == 1
    assert schema.raw_schema["paths"]["/v1/images/"]["get"]["responses"]["200"]["links"] == {
        "GetImage": {
            "operationRef": "#/paths/~1v1~1images~1{identifier}~1/get",
            "parameters": {"path.identifier": "$response.body#/results/*/id"},
            "x-schemathesis": {"is_inferred": True},
        }
    }

    schema.as_state_machine().run(
        settings=settings(
            max_examples=1,
            stateful_step_count=2,
            deadline=None,
            derandomize=True,
            phases=[Phase.generate],
            suppress_health_check=list(HealthCheck),
        )
    )

    assert requested_identifiers == ["openverse-image-id"]


def test_iter_links_with_nested_refs(ctx):
    # See GH-3394
    schema_dict = {
        "/foo": {
            "get": {
                "responses": {
                    "200": {
                        "description": "",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"id": {"type": "integer"}},
                                }
                            }
                        },
                        "links": {
                            "Top": {"$ref": "#/components/links/Middle"},
                        },
                    }
                }
            }
        },
        "/foo/{id}": {
            "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"}, required=None)],
            "get": {
                "operationId": "get-by-id",
                "responses": {"200": {"description": "OK"}},
            },
        },
    }

    schema = ctx.openapi.load_schema(
        schema_dict,
        version="3.1.0",
        components={
            "links": {
                "Bottom": {
                    "operationId": "get-by-id",
                    "parameters": {"id": "$response.body#/id"},
                },
                "Middle": {"$ref": "#/components/links/Bottom"},
            }
        },
    )

    for result in schema.get_all_operations():
        if isinstance(result, schemathesis.core.result.Ok):
            operation = result.ok()
            for _, response in operation.responses.items():
                for name, link in response.iter_links():
                    assert "operationId" in link or "operationRef" in link, (
                        f"Link '{name}' was not fully resolved: {link}"
                    )


def test_iter_links_with_circular_refs(ctx):
    schema_dict = {
        "/foo": {
            "get": {
                "responses": {
                    "200": {
                        "description": "OK",
                        "links": {
                            "Circular": {"$ref": "#/components/links/A"},
                        },
                    }
                }
            }
        },
    }

    schema = ctx.openapi.load_schema(
        schema_dict,
        version="3.1.0",
        components={
            "links": {
                "A": {"$ref": "#/components/links/B"},
                "B": {"$ref": "#/components/links/A"},
            }
        },
    )

    for result in schema.get_all_operations():
        if isinstance(result, schemathesis.core.result.Ok):
            operation = result.ok()
            for _, response in operation.responses.items():
                for _, link in response.iter_links():
                    # A circular ref stays unresolved.
                    assert "$ref" in link


def test_stateful_discovers_bug_with_custom_deserializer(cli, snapshot_cli, ctx):
    @schemathesis.deserializer("application/vnd.custom")
    def deserialize_custom(ctx, response):
        text = response.content.decode(response.encoding or "utf-8")
        result = {}
        # Values are percent-encoded, so no generated string can pass for a null, which is a key without a value
        for line in text.strip().split("\n"):
            if "=" in line:
                key, value = line.split("=", 1)
                result[key] = unquote(value, errors="surrogatepass")
            else:
                result[line] = None
        return result

    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"first_name": {"type": "string"}, "last_name": {"type": "string"}},
                            "required": ["first_name", "last_name"],
                        }
                    ),
                    "responses": {
                        "201": ctx.openapi.response(
                            {
                                "type": "object",
                                "properties": {"id": {"type": "string"}},
                                "required": ["id"],
                            },
                            description="User created",
                            media_type="application/vnd.custom",
                        )
                    },
                }
            },
            "/users/{user_id}": {
                "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "string"})],
                "get": {
                    "operationId": "getUser",
                    "responses": {
                        "200": {
                            "content": {
                                "application/vnd.custom": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"id": {"type": "string"}, "full_name": {"type": "string"}},
                                        "required": ["id", "full_name"],
                                    }
                                }
                            },
                        },
                        "404": {"description": "Not found"},
                    },
                },
                "patch": {
                    "operationId": "updateUser",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "first_name": {"type": "string"},
                                "last_name": {"type": "string"},
                            },
                        }
                    ),
                    "responses": {
                        "200": {
                            "content": {
                                "application/vnd.custom": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "first_name": {"type": "string"},
                                            "last_name": {"type": "string"},
                                        },
                                        "required": ["id"],
                                    }
                                }
                            },
                        },
                        "404": {"description": "Not found"},
                    },
                },
            },
        }
    )

    users = {}

    @app.route("/users", methods=["POST"])
    def create_user():
        data = request.get_json() or {}
        if not isinstance(data, dict):
            return {"error": "Invalid input"}, 400

        user_id = "1"
        users[user_id] = {
            "id": user_id,
            "first_name": str(data.get("first_name", "")),
            "last_name": str(data.get("last_name", "")),
            "corrupted": False,
        }

        return f"id={user_id}", 201, {"Content-Type": "application/vnd.custom"}

    @app.route("/users/<user_id>", methods=["GET"])
    def get_user(user_id):
        if user_id not in users:
            return "", 404

        user = users[user_id]

        # If user is corrupted, return None for full_name (violates schema expecting string)
        if user.get("corrupted"):
            return f"id={user['id']}\nfull_name", 200, {"Content-Type": "application/vnd.custom"}

        full_name = quote(user["first_name"] + " " + user["last_name"], safe="", errors="surrogatepass")
        return f"id={user['id']}\nfull_name={full_name}", 200, {"Content-Type": "application/vnd.custom"}

    @app.route("/users/<user_id>", methods=["PATCH"])
    def update_user(user_id):
        if user_id not in users:
            return "", 404

        data = request.get_json() or {}
        if not isinstance(data, dict):
            return {"error": "Invalid input"}, 400

        user = users[user_id]

        # Planted bug: a PATCH with an empty body corrupts internal state.
        if not data.get("first_name") and not data.get("last_name"):
            user["corrupted"] = True
        else:
            if "first_name" in data:
                user["first_name"] = str(data["first_name"])
            if "last_name" in data:
                user["last_name"] = str(data["last_name"])

        # Always return success (bug hidden in response)
        response_first = quote(user["first_name"], safe="", errors="surrogatepass")
        response_last = quote(user["last_name"], safe="", errors="surrogatepass")
        return (
            f"id={user['id']}\nfirst_name={response_first}\nlast_name={response_last}",
            200,
            {"Content-Type": "application/vnd.custom"},
        )

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "-c response_schema_conformance",
            "--mode=positive",
            "--phases=stateful",
        )
        == snapshot_cli
    )


def test_canonicalize_with_merged_returning_none(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": ctx.openapi.response(
                            {
                                "allOf": [
                                    {"$ref": "#/components/schemas/integration"},
                                    {"properties": {"webhook_secret": {"nullable": True, "": ""}}},
                                ]
                            },
                            description="Created",
                        )
                    },
                }
            }
        },
        version="3.0.3",
        components={
            "schemas": {
                "integration": {"properties": {"webhook_secret": {"": "a", "nullable": True}}},
            }
        },
    )
    analyze(schema)


def test_merged_returning_none_with_anyof_schema(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": ctx.openapi.response(
                            {
                                "allOf": [
                                    {"$ref": "#/components/schemas/Base"},
                                    {
                                        "type": "object",
                                        "properties": {
                                            "field": {
                                                "anyOf": [
                                                    {"type": "string", "const": "value_a"},
                                                    {"type": "null"},
                                                ]
                                            }
                                        },
                                    },
                                ]
                            },
                            description="Created",
                        )
                    },
                }
            }
        },
        version="3.1.0",
        components={
            "schemas": {
                "Base": {
                    "type": "object",
                    "properties": {
                        "field": {
                            "anyOf": [
                                {"type": "string", "const": "value_b"},  # Different const!
                                {"type": "null"},
                            ]
                        }
                    },
                }
            }
        },
    )
    analyze(schema)


def test_content_wrapper_unwrapped_around_single_object(ctx):
    # A single-property `content` wrapper unwraps, so the link reads `/content/id` instead of the unresolvable `/id`.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/albums": {
                "post": {
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "content": {
                                                "type": "object",
                                                "properties": {"id": {"type": "integer"}},
                                                "required": ["id"],
                                            }
                                        },
                                    }
                                }
                            }
                        }
                    },
                }
            }
        },
    )
    [output] = graph.operations["POST /albums"].outputs
    assert (output.resource.name, output.pointer, output.cardinality.value) == ("Album", "/content", "ONE")


def envelope(result):
    # An envelope holding the resource under `result`, next to scalar request metadata.
    return {
        "type": "object",
        "properties": {"result": result, "status": {"type": "string"}, "time": {"type": "number"}},
    }


def test_envelope_with_metadata_siblings_unwrapped(ctx):
    album = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", "/albums", "201", envelope(album)),
            **operation("get", "/albums/{album_id}", "200", envelope(album), [path_param("album_id")]),
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1albums/post",
            "201",
            {
                "operationRef": "#/paths/~1albums~1{album_id}/get",
                "parameters": {"path.album_id": "$response.body#/result/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_envelope_around_list_links_into_item(ctx):
    point = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("get", "/points", "200", envelope({"type": "array", "items": point})),
            **operation("get", "/points/{id}", "200", envelope(point), [path_param("id")]),
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1points/get",
            "200",
            {
                "operationRef": "#/paths/~1points~1{id}/get",
                "parameters": {"path.id": "$response.body#/result/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


@pytest.mark.parametrize(
    "data",
    [
        {"type": "object"},
        {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "string"}}},
    ],
    ids=["free-form", "map"],
)
def test_envelope_around_object_without_properties_kept_whole(ctx, data):
    # Unwrapping into an object that declares no properties would leave a resource with no fields at all.
    _, graph = analyze_dependencies(
        ctx,
        operation(
            "post",
            "/reports",
            "201",
            {"type": "object", "properties": {"data": data, "success": {"type": "boolean"}}},
        ),
    )
    assert [(resource.name, resource.fields) for resource in graph.resources.values()] == [
        ("Report", ["data", "success"])
    ]


TAGS_MAP = {"type": "object", "additionalProperties": {"type": "string"}}
TAG_SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
    "required": ["id"],
}


@pytest.mark.parametrize(
    "tags",
    [TAGS_MAP, component_ref("Tags"), {"allOf": [component_ref("Tags")]}],
    ids=["inline", "ref", "all-of"],
)
def test_map_named_after_path_segment_is_not_an_envelope(ctx, tags):
    order = {"type": "object", "properties": {"id": {"type": "string"}, "tags": tags}, "required": ["id"]}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("patch", "/orders/{order_id}/tags", "200", component_ref("Order"), [path_param("order_id")]),
            **operation("get", "/orders/{order_id}", "200", component_ref("Order"), [path_param("order_id")]),
        },
        components={"schemas": {"Order": order, "Tags": TAGS_MAP}},
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders~1{order_id}~1tags/patch",
            "200",
            {
                "operationRef": "#/paths/~1orders~1{order_id}/get",
                "parameters": {"path.order_id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1orders~1{order_id}/get",
            "200",
            {
                "operationRef": "#/paths/~1orders~1{order_id}~1tags/patch",
                "parameters": {"path.order_id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
    ]


@pytest.mark.parametrize(
    "tag",
    [
        TAG_SCHEMA,
        {**TAG_SCHEMA, "additionalProperties": False},
        component_ref("Tag"),
        {"allOf": [component_ref("Tag")]},
    ],
    ids=["inline", "closed", "ref", "all-of"],
)
def test_resource_named_after_path_segment_is_an_envelope(ctx, tag):
    tagged = {"type": "object", "properties": {"tag": tag}}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", "/tags", "201", tagged),
            **operation("get", "/tags/{tag_id}", "200", tagged, [path_param("tag_id")]),
        },
        components={"schemas": {"Tag": TAG_SCHEMA}},
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1tags/post",
            "201",
            {
                "operationRef": "#/paths/~1tags~1{tag_id}/get",
                "parameters": {"path.tag_id": "$response.body#/tag/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_fk_link_requires_field_in_producer_response(ctx):
    # The create response returns only `id`, so a link reading `customer_id` from it would resolve to nothing.
    order = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "customer_id": {"type": "string"}},
        "required": ["id", "customer_id"],
    }
    created = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("get", "/orders/{id}", "200", component_ref("Order"), [path_param("id")]),
            **operation("post", "/orders", "201", created),
            **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id")]),
        },
        components={"schemas": {"Order": order, "Customer": SCHEMA_WITH_ID}},
    )
    assert [
        (producer, consumer["parameters"])
        for producer, _, consumer in inferred_links(graph)
        if consumer["operationRef"] == "#/paths/~1customers~1{id}/get"
    ] == [("#/paths/~1orders~1{id}/get", {"path.id": "$response.body#/customer_id"})]


def test_paginated_list_next_to_metadata_links_into_item(ctx):
    # `{data: [...], meta: {...}}` is a paginated list, not an envelope around one resource.
    requirement = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation(
                "get",
                "/requirements",
                "200",
                {
                    "type": "object",
                    "properties": {
                        "data": component_ref("RequirementList"),
                        "meta": {"type": "object", "properties": {"total": {"type": "integer"}}},
                    },
                },
            ),
            **operation("get", "/requirements/{id}", "200", requirement, [path_param("id")]),
        },
        components={
            "schemas": {
                "Requirement": requirement,
                "RequirementList": {"type": "array", "items": component_ref("Requirement")},
            }
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1requirements/get",
            "200",
            {
                "operationRef": "#/paths/~1requirements~1{id}/get",
                "parameters": {"path.id": "$response.body#/data/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_put_creates_resource_keyed_by_path_param_without_post(ctx):
    # The only way to create a collection is `PUT /collections/{collection_name}`.
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation(
                "put",
                "/collections/{collection_name}",
                "200",
                envelope({"type": "boolean"}),
                [path_param("collection_name")],
            ),
            **operation(
                "get",
                "/collections/{collection_name}/points",
                "200",
                envelope({"type": "array", "items": {"type": "object"}}),
                [path_param("collection_name")],
            ),
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1collections~1{collection_name}/put",
            "200",
            {
                "operationRef": "#/paths/~1collections~1{collection_name}~1points/get",
                "parameters": {"path.collection_name": "$request.path.collection_name"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_put_with_post_creator_stays_an_updater(ctx):
    user = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("post", "/users", "201", user),
            **operation("put", "/users/{user_id}", "200", {"type": "boolean"}, [path_param("user_id")]),
            **operation("get", "/users/{user_id}/orders", "200", {"type": "array"}, [path_param("user_id")]),
        },
    )
    assert [(producer, consumer["operationRef"]) for producer, _, consumer in inferred_links(graph)] == [
        ("#/paths/~1users/post", "#/paths/~1users~1{user_id}/put"),
        ("#/paths/~1users/post", "#/paths/~1users~1{user_id}~1orders/get"),
    ]


ORDER_TOTAL = {"type": "object", "properties": {"total": {"type": "integer"}}}
ORDER_WITH_TOTAL = {"type": "object", "properties": {"id": {"type": "string"}, "total": {"type": "integer"}}}
ORDERS_COLLECTION = operation_with_body("post", "/orders", "201", ORDER_TOTAL, ORDER_WITH_TOTAL)["/orders"]
ORDERS_LIST = operation("get", "/orders", "200", {"type": "array", "items": ORDER_WITH_TOTAL})["/orders"]
ORDER_ITEM = {
    **operation_with_body("put", "/orders/{orderId}", "204", ORDER_TOTAL, parameters=[path_param("orderId")])[
        "/orders/{orderId}"
    ],
    **operation("get", "/orders/{orderId}", "200", ORDER_WITH_TOTAL, [path_param("orderId")])["/orders/{orderId}"],
}


def update_order_link(pointer):
    return {
        "operationRef": "#/paths/~1orders~1{orderId}/put",
        "parameters": {"path.orderId": f"$response.body#{pointer}"},
        "x-schemathesis": {"is_inferred": True},
    }


@pytest.mark.parametrize(
    ("path", "collection", "components"),
    [
        ("/orders", ORDERS_COLLECTION, {}),
        ("/orders/", ORDERS_COLLECTION, {}),
        ("/orders", ref("#/components/pathItems/Orders"), {"pathItems": {"Orders": ORDERS_COLLECTION}}),
        ("/orders", ref("paths.json#/orders"), {}),
    ],
    ids=["inline", "trailing-slash", "components-path-item", "external-path-item"],
)
def test_put_with_referenced_post_creator_stays_an_updater(ctx, path, collection, components):
    ctx.makefile({"orders": ORDERS_COLLECTION}, filename="paths")
    root = ctx.openapi.write_schema(
        {path: collection, "/orders/{orderId}": ORDER_ITEM}, version="3.1.0", components=components
    )
    create_order = f"#/paths/{path.replace('/', '~1')}/post"
    assert inferred_links(analyze(schemathesis.openapi.from_path(str(root)))) == [
        [create_order, "201", update_order_link("/id")],
        [create_order, "201", read_order_link("/id")],
        ["#/paths/~1orders~1{orderId}/get", "200", update_order_link("/id")],
    ]


@pytest.mark.parametrize(
    ("collection", "components"),
    [
        (ORDERS_LIST, {}),
        (ref("#/components/pathItems/Orders"), {"pathItems": {"Orders": ORDERS_LIST}}),
    ],
    ids=["inline", "components-path-item"],
)
def test_put_creates_resource_when_referenced_collection_has_no_post(ctx, collection, components):
    _, graph = analyze_dependencies(
        ctx, {"/orders": collection, "/orders/{orderId}": ORDER_ITEM}, version="3.1.0", components=components
    )
    assert inferred_links(graph) == [
        ["#/paths/~1orders/get", "200", update_order_link("/*/id")],
        ["#/paths/~1orders/get", "200", read_order_link("/*/id")],
        [
            "#/paths/~1orders~1{orderId}/put",
            "204",
            {
                "operationRef": "#/paths/~1orders~1{orderId}/get",
                "parameters": {"path.orderId": "$request.path.orderId"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        ["#/paths/~1orders~1{orderId}/get", "200", update_order_link("/id")],
    ]


def test_self_referencing_component_terminates(ctx):
    # A component that refers to itself must not send reference resolution into infinite recursion.
    node = {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "children": {"type": "array", "items": component_ref("Node")},
        },
        "required": ["id"],
    }
    # `allOf` is what routes the response schema through `canonicalize`.
    node_envelope = {"allOf": [component_ref("Node")]}
    paths = {
        "/nodes": {
            "post": {
                "operationId": "createNode",
                "responses": {"201": {"content": {"application/json": {"schema": node_envelope}}}},
            }
        },
        "/nodes/{node_id}": {
            "get": {
                "operationId": "getNode",
                "parameters": [path_param("node_id")],
                "responses": {"200": {"content": {"application/json": {"schema": node_envelope}}}},
            }
        },
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Node": node}})

    assert [entry.producer_operation_ref for entry in graph.iter_links()] == ["#/paths/~1nodes/post"]


def test_scalar_body_field_named_after_collection_links_to_its_producer(ctx):
    # `country` has no identifier suffix, but its collection's 200 lists the values the field accepts.
    paths = {
        "/countries": {
            "get": {
                "operationId": "listCountries",
                "responses": {
                    "200": {"content": {"application/json": {"schema": {"type": "array", "items": {"type": "string"}}}}}
                },
            }
        },
        "/news": {
            "post": {
                "operationId": "createNews",
                "requestBody": ctx.openapi.request_body(
                    {
                        "type": "object",
                        "properties": {"country": {"type": "string"}, "text": {"type": "string"}},
                        "required": ["country"],
                    },
                    required=None,
                ),
                "responses": {"201": {"description": "Created"}},
            }
        },
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        [
            "#/paths/~1countries/get",
            "200",
            {
                "operationRef": "#/paths/~1news/post",
                "requestBody": {"country": "$response.body#/*"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


NEWS_FORM_FIELDS = {
    "type": "object",
    "properties": {"country": {"type": "string"}, "text": {"type": "string"}},
    "required": ["country"],
}


@pytest.mark.parametrize(
    ["create_news", "version"],
    [
        pytest.param(
            {"requestBody": {"content": {"application/x-www-form-urlencoded": {"schema": NEWS_FORM_FIELDS}}}},
            "3.0.2",
            id="urlencoded",
        ),
        pytest.param(
            {"requestBody": {"content": {"multipart/form-data": {"schema": NEWS_FORM_FIELDS}}}},
            "3.0.2",
            id="multipart",
        ),
        pytest.param(
            {
                "consumes": ["application/x-www-form-urlencoded"],
                "parameters": [
                    {"name": "country", "in": "formData", "type": "string", "required": True},
                    {"name": "text", "in": "formData", "type": "string"},
                ],
            },
            "2.0",
            id="swagger-form-data",
        ),
    ],
)
def test_form_body_field_links_to_its_producer(ctx, create_news, version):
    list_countries = {"type": "array", "items": {"type": "string"}}
    if version == "2.0":
        countries_response = {"description": "OK", "schema": list_countries}
    else:
        countries_response = ctx.openapi.response(list_countries)
    paths = {
        "/countries": {"get": {"operationId": "listCountries", "responses": {"200": countries_response}}},
        "/news": {"post": {"operationId": "createNews", **create_news, "responses": {"201": {"description": "OK"}}}},
    }
    _, graph = analyze_dependencies(ctx, paths, version=version)
    assert inferred_links(graph) == [
        [
            "#/paths/~1countries/get",
            "200",
            {
                "operationRef": "#/paths/~1news/post",
                "requestBody": {"country": "$response.body#/*"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


# The token form takes over the credentials that only the registration response contains.
@pytest.mark.parametrize(
    ("application_field", "token_field"),
    [
        ({"msg": {"type": "string"}}, {"grant_type": {"type": "string", "enum": ["client_credentials"]}}),
        ({}, {"name": {"type": "string"}}),
    ],
    ids=["unique-producer", "field-without-resource-prefix"],
)
def test_form_body_credentials_link_to_their_only_producer(ctx, application_field, token_field):
    credentials = {"client_id": {"type": "string"}, "client_secret": {"type": "string"}}
    application = {**credentials, "name": {"type": "string"}, **application_field}
    token_request = {**credentials, **token_field}
    components = {
        "schemas": {
            "OAuth2Application": {"type": "object", "properties": application, "required": list(application)},
            "OAuth2TokenRequest": {"type": "object", "properties": token_request, "required": list(token_request)},
        }
    }
    paths = {
        **operation(
            "post",
            "/v1/auth_tokens/register/",
            "201",
            component_ref("OAuth2Application"),
            operation_id="register",
        ),
        "/v1/auth_tokens/token/": {
            "post": {
                "operationId": "token",
                "requestBody": ctx.openapi.request_body(
                    component_ref("OAuth2TokenRequest"), media_type="application/x-www-form-urlencoded"
                ),
                "responses": {"200": {"description": "OK"}},
            }
        },
    }

    _, graph = analyze_dependencies(ctx, paths, components=components)

    assert inferred_links(graph) == [
        [
            "#/paths/~1v1~1auth_tokens~1register~1/post",
            "201",
            {
                "operationRef": "#/paths/~1v1~1auth_tokens~1token~1/post",
                "requestBody": {
                    "client_id": "$response.body#/client_id",
                    "client_secret": "$response.body#/client_secret",
                },
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


def test_all_of_response_with_boolean_schema_keywords(ctx):
    base = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    user = {
        "allOf": [
            component_ref("Base"),
            {
                "type": "object",
                "properties": {
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "flags": {"type": "array", "items": True},
                },
                "additionalProperties": False,
            },
        ]
    }
    paths = {
        **operation("post", "/users", "201", component_ref("User"), operation_id="createUser"),
        **operation("get", "/users/{id}", "200", None, parameters=[path_param("id")], operation_id="getUser"),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"User": user, "Base": base}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1users/post",
            "201",
            {
                "operationRef": "#/paths/~1users~1{id}/get",
                "parameters": {"path.id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_body_field_does_not_link_when_multiple_responses_produce_it(ctx):
    credential = {
        "type": "object",
        "properties": {"client_id": {"type": "string"}},
        "required": ["client_id"],
    }
    paths = {
        **operation("post", "/applications", "201", credential, operation_id="createApplication"),
        **operation("post", "/sessions", "201", credential, operation_id="createSession"),
        **operation_with_body("post", "/tokens", "200", credential, operation_id="createToken"),
    }

    _, graph = analyze_dependencies(ctx, paths)

    assert inferred_links(graph) == []


def test_body_field_does_not_link_from_response_that_requires_the_same_field(ctx):
    credential = {
        "type": "object",
        "properties": {"client_id": {"type": "string"}},
        "required": ["client_id"],
    }
    paths = {
        **operation_with_body("post", "/lookup", "200", credential, credential, operation_id="lookupApplication"),
        **operation_with_body("post", "/tokens", "200", credential, operation_id="createToken"),
    }

    _, graph = analyze_dependencies(ctx, paths)

    assert inferred_links(graph) == []


LANGUAGE_ITEM = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "code": {"type": "string"}, "longCode": {"type": "string"}},
    "required": ["name", "code", "longCode"],
}
LINK_FROM_LANGUAGES = [
    [
        "#/paths/~1languages/get",
        "200",
        {
            "operationRef": "#/paths/~1check/post",
            "requestBody": {"language": "$response.body#/*/code"},
            "x-schemathesis": {"is_inferred": True, "merge_body": True},
        },
    ]
]


@pytest.mark.parametrize(
    ["item", "language", "expected"],
    [
        pytest.param(LANGUAGE_ITEM, {"type": "string"}, LINK_FROM_LANGUAGES, id="code-keyed-items"),
        pytest.param(
            {
                "type": "object",
                "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                "required": ["id", "name"],
            },
            {"type": "string"},
            [],
            id="id-keyed-items",
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"code": {"type": "integer"}, "name": {"type": "string"}},
                "required": ["code", "name"],
            },
            {"type": "string"},
            [],
            id="code-type-mismatch",
        ),
        pytest.param(LANGUAGE_ITEM, {"type": "string", "format": "uri"}, [], id="formatted-field"),
        pytest.param(LANGUAGE_ITEM, {}, [], id="untyped-field"),
    ],
)
def test_scalar_body_field_named_after_object_collection(ctx, item, language, expected):
    paths = {
        **operation("get", "/languages", "200", {"type": "array", "items": item}, operation_id="listLanguages"),
        **operation_with_body(
            "post",
            "/check",
            "200",
            {
                "type": "object",
                "properties": {"language": language, "text": {"type": "string"}},
                "required": ["language"],
            },
            operation_id="check",
        ),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == expected


def object_with_key(**fields):
    return {"type": "object", "properties": {"pk": {"type": "integer", "readOnly": True}, **fields}}


NAMED = object_with_key(name={"type": "string"})
PART_DETAIL = {"allOf": [component_ref("PartBrief")], "readOnly": True}


@pytest.mark.parametrize(
    ["collections", "consumer", "body", "created", "expected"],
    [
        pytest.param(
            {"Part": NAMED, "SupplierPart": NAMED},
            "/stock",
            {"part": INTEGER, "quantity": INTEGER},
            object_with_key(part=INTEGER, part_detail=PART_DETAIL),
            [("parts", "part")],
            id="detail-object-picks-collection",
        ),
        pytest.param(
            {"LabelTemplate": NAMED, "ParameterTemplate": NAMED},
            "/parameters",
            {"template": INTEGER},
            object_with_key(),
            [("parametertemplates", "template")],
            id="path-picks-collection",
        ),
        pytest.param(
            {"LabelTemplate": NAMED, "ParameterTemplate": NAMED},
            "/labels/parameters",
            {"template": INTEGER},
            object_with_key(),
            [],
            id="path-names-several",
        ),
        pytest.param(
            {"LabelTemplate": NAMED}, "/stock", {"template": INTEGER}, object_with_key(), [], id="path-names-none"
        ),
        pytest.param(
            {"LabelTemplate": NAMED, "ReportTemplate": NAMED},
            "/labels/print",
            {"template": INTEGER},
            object_with_key(template=INTEGER),
            [("labeltemplates", "template")],
            id="path-picks-a-field-it-echoes",
        ),
        pytest.param(
            {"EventType": NAMED, "OperationType": NAMED},
            "/eventlog",
            {"type": INTEGER},
            object_with_key(),
            [],
            id="path-word-not-substring",
        ),
        pytest.param(
            {"Role": NAMED, "DeviceRole": NAMED},
            "/virtual-machines",
            {"role": INTEGER},
            object_with_key(role=component_ref("NestedDeviceRole")),
            [("deviceroles", "role")],
            id="response-picks-collection",
        ),
        pytest.param(
            {"Role": NAMED, "DeviceRole": NAMED},
            "/virtual-machines",
            {"role": INTEGER},
            object_with_key(role=component_ref("DeviceRole")),
            [("deviceroles", "role")],
            id="response-returns-the-collection",
        ),
        pytest.param(
            {"Part": NAMED, "SupplierPart": NAMED},
            "/order-lines",
            {"part": {"type": "integer", "title": "Supplier Part"}},
            object_with_key(),
            [("supplierparts", "part")],
            id="title-picks-collection",
        ),
        pytest.param(
            {"Part": NAMED, "SupplierPart": NAMED},
            "/price-breaks",
            {"part": INTEGER},
            object_with_key(part=INTEGER),
            [],
            id="nothing-picks-among-several",
        ),
        pytest.param(
            {"Part": NAMED, "SupplierPart": NAMED},
            "/price-breaks",
            {"part": {"type": "integer", "title": "Part"}},
            object_with_key(),
            [],
            id="title-repeats-the-name",
        ),
        pytest.param(
            {"Part": NAMED, "SupplierPart": NAMED},
            "/price-breaks",
            {"part": {"type": "integer", "title": "Base Part"}},
            object_with_key(),
            [],
            id="title-names-no-collection",
        ),
        pytest.param(
            {"Version": NAMED}, "/documents", {"version": INTEGER}, object_with_key(version=INTEGER), [], id="bare-name"
        ),
        pytest.param(
            {"Part": NAMED, "ManufacturerPart": NAMED},
            "/manufacturer-parts",
            {"part": INTEGER},
            component_ref("ManufacturerPart"),
            [],
            id="not-its-own-collection",
        ),
        pytest.param(
            {"Part": NAMED},
            "/stock",
            {"part": {"type": "string"}},
            object_with_key(part_detail=PART_DETAIL),
            [],
            id="string-field",
        ),
        pytest.param(
            {"Part": NAMED},
            "/stock",
            {"part": {"type": "integer", "enum": [1, 2]}},
            object_with_key(part_detail=PART_DETAIL),
            [],
            id="enum-field",
        ),
        pytest.param(
            {"Part": {"type": "object", "properties": {"id": {"type": "string"}}}},
            "/stock",
            {"part": INTEGER},
            object_with_key(part_detail=PART_DETAIL),
            [],
            id="string-key",
        ),
        pytest.param({"Template": NAMED}, "/stock", {"part": INTEGER}, object_with_key(), [], id="unlisted-name"),
    ],
)
@pytest.mark.parametrize("statuses", [["201"], ["200", "201"]], ids=["one-success", "two-successes"])
def test_integer_body_field_named_after_collection_takes_its_key(
    ctx, statuses, collections, consumer, body, created, expected
):
    # Django REST Framework writes a reference as the bare `pk` of the object, under the name of its model.
    paths = {}
    for name in collections:
        paths.update(operation("get", f"/{name.lower()}s", "200", {"type": "array", "items": component_ref(name)}))
    create = operation_with_body("post", consumer, "201", {"type": "object", "properties": body})
    create[consumer]["post"]["responses"] = {status: ctx.openapi.response(created) for status in statuses}
    paths.update(create)
    schemas = {
        **collections,
        "NestedDeviceRole": object_with_key(),
        "PartBrief": NAMED,
        "ManufacturerPart": object_with_key(part=INTEGER),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})

    assert [
        (link[0], link[2]["requestBody"]) for link in inferred_links(graph) if link[2]["operationRef"].endswith("/post")
    ] == [(f"#/paths/~1{listing}/get", {field: "$response.body#/*/pk"}) for listing, field in expected]


@pytest.mark.parametrize(
    "created",
    [component_ref("Missing"), {"type": "array", "items": component_ref("Missing")}],
    ids=["object", "list-items"],
)
def test_integer_body_field_named_after_collection_takes_its_key_when_response_does_not_resolve(ctx, created):
    paths = {
        **operation("get", "/parts", "200", {"type": "array", "items": component_ref("Part")}),
        **operation("get", "/supplierparts", "200", {"type": "array", "items": component_ref("SupplierPart")}),
        **operation_with_body(
            "post",
            "/order-lines/{id}",
            "201",
            {"type": "object", "properties": {"part": {"type": "integer", "title": "Supplier Part"}}},
            created,
            parameters=[path_param("id")],
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Part": NAMED, "SupplierPart": NAMED}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1supplierparts/get",
            "200",
            {
                "operationRef": "#/paths/~1order-lines~1{id}/post",
                "requestBody": {"part": "$response.body#/*/pk"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


def issue_and_pull_paths(field):
    # Issues and pull requests share `{index}` by name, but an issue's index is not a pull request's.
    repository = [path_param("owner"), path_param("repo")]
    item = [*repository, path_param("index", "integer")]
    return {
        **operation(
            "get",
            "/repos/{owner}/{repo}/milestones",
            "200",
            {"type": "array", "items": component_ref("Milestone")},
            repository,
        ),
        **operation("get", "/repos/{owner}/{repo}/issues/{index}", "200", component_ref("Issue"), item),
        **operation_with_body(
            "patch",
            "/repos/{owner}/{repo}/pulls/{index}",
            "200",
            {"type": "object", "properties": {field: INTEGER}},
            component_ref("PullRequest"),
            parameters=item,
        ),
    }


ISSUE_AND_PULL_SCHEMAS = {
    "Milestone": {"type": "object", "properties": {"id": INTEGER, "title": {"type": "string"}}},
    "Issue": {"type": "object", "properties": {"number": INTEGER, "milestone": component_ref("Milestone")}},
    "PullRequest": {"type": "object", "properties": {"number": INTEGER, "milestone": component_ref("Milestone")}},
}


def test_field_named_after_collection_forwards_only_keys_under_the_same_parents(ctx):
    _, graph = analyze_dependencies(
        ctx, issue_and_pull_paths("milestone"), components={"schemas": ISSUE_AND_PULL_SCHEMAS}
    )

    repository = {"path.owner": "$request.path.owner", "path.repo": "$request.path.repo"}
    assert [(link[0], link[2]["parameters"], link[2]["requestBody"]) for link in inferred_links(graph)] == [
        ("#/paths/~1repos~1{owner}~1{repo}~1milestones/get", repository, {"milestone": "$response.body#/*/id"}),
        (
            "#/paths/~1repos~1{owner}~1{repo}~1issues~1{index}/get",
            repository,
            {"milestone": "$response.body#/milestone/id"},
        ),
    ]


def test_suffixed_foreign_key_keeps_forwarding_path_parameters(ctx):
    _, graph = analyze_dependencies(
        ctx, issue_and_pull_paths("milestone_id"), components={"schemas": ISSUE_AND_PULL_SCHEMAS}
    )

    repository = {"path.owner": "$request.path.owner", "path.repo": "$request.path.repo"}
    assert [(link[0], link[2]["parameters"], link[2]["requestBody"]) for link in inferred_links(graph)] == [
        ("#/paths/~1repos~1{owner}~1{repo}~1milestones/get", repository, {"milestone_id": "$response.body#/*/id"}),
        (
            "#/paths/~1repos~1{owner}~1{repo}~1issues~1{index}/get",
            {**repository, "path.index": "$request.path.index"},
            {"milestone_id": "$response.body#/milestone/id"},
        ),
    ]


@pytest.mark.parametrize(
    ["version", "part"],
    [("3.0.2", {"type": "integer", "nullable": True}), ("3.1.0", {"type": ["integer", "null"]})],
    ids=["nullable", "type-list"],
)
def test_nullable_integer_body_field_named_after_collection_takes_its_key(ctx, version, part):
    paths = {
        **operation("get", "/parts", "200", {"type": "array", "items": component_ref("Part")}),
        **operation_with_body(
            "post",
            "/stock",
            "201",
            {"type": "object", "properties": {"part": part}},
            object_with_key(part_detail=PART_DETAIL),
        ),
    }

    _, graph = analyze_dependencies(
        ctx, paths, version=version, components={"schemas": {"Part": NAMED, "PartBrief": NAMED}}
    )

    assert [(link[0], link[2]["requestBody"]) for link in inferred_links(graph)] == [
        ("#/paths/~1parts/get", {"part": "$response.body#/*/pk"})
    ]


LISTED_BUILDS = {"type": "array", "items": object_with_key(part=INTEGER)}
LINK_FROM_PARTS = [("#/paths/~1parts/get", {"query.part": "$response.body#/*/pk"})]


@pytest.mark.parametrize(
    ["location", "parameter", "responses", "expected"],
    [
        ("query", INTEGER, {"200": LISTED_BUILDS}, LINK_FROM_PARTS),
        ("query", INTEGER, {"200": LISTED_BUILDS, "206": LISTED_BUILDS}, LINK_FROM_PARTS),
        (
            "query",
            INTEGER,
            {
                "200": {"type": "object", "properties": {"count": INTEGER, "results": LISTED_BUILDS}},
                "202": object_with_key(state={"type": "string"}),
            },
            LINK_FROM_PARTS,
        ),
        ("query", {"type": "string"}, {"200": LISTED_BUILDS}, []),
        ("query", INTEGER, {"200": {"type": "array", "items": object_with_key(text={"type": "string"})}}, []),
        ("header", INTEGER, {"200": LISTED_BUILDS}, []),
    ],
    ids=[
        "query",
        "list-and-partial-list",
        "wrapped-list-and-background-job",
        "string-query",
        "filters-no-field-of-the-items",
        "header",
    ],
)
def test_integer_query_parameter_named_after_collection_takes_its_key(ctx, location, parameter, responses, expected):
    paths = {
        **operation("get", "/parts", "200", {"type": "array", "items": component_ref("Part")}),
        "/builds": {
            "get": {
                "parameters": [ctx.openapi.parameter(location, "part", parameter, required=None)],
                "responses": {status: ctx.openapi.response(schema) for status, schema in responses.items()},
            }
        },
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Part": NAMED}})

    assert [(link[0], link[2]["parameters"]) for link in inferred_links(graph)] == expected


PAGINATION_NAMES = [
    "page",
    "page_size",
    "per_page",
    "size",
    "limit",
    "offset",
    "cursor",
    "start",
    "skip",
    "top",
    "after",
    "before",
    "since",
    "count",
    "first",
    "last",
    "page_number",
    "pageIndex",
    "page_no",
    "pagenum",
]


@pytest.mark.parametrize("name", PAGINATION_NAMES)
def test_pagination_parameter_is_not_bound_to_a_same_named_collection(ctx, name):
    # The listed items may have a field of that name too (`Comment.page`); the parameter still pages.
    item = object_with_key(text={"type": "string"}, **{name: INTEGER})
    paths = {
        **operation("get", f"/{name}s", "200", {"type": "array", "items": component_ref(naming.to_pascal_case(name))}),
        **operation(
            "get",
            "/comments",
            "200",
            {"type": "object", "properties": {"count": INTEGER, "results": {"type": "array", "items": item}}},
            parameters=[ctx.openapi.parameter("query", name, INTEGER, required=None)],
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {naming.to_pascal_case(name): NAMED}})

    assert inferred_links(graph) == []


VERSIONED_DOCUMENT = {"type": "object", "properties": {"id": INTEGER, "title": {"type": "string"}, "version": INTEGER}}
DOCUMENT_ECHOES = ["#/paths/~1documents/post", "#/paths/~1documents~1{id}/get"]


@pytest.mark.parametrize(
    ["parameter", "method", "status", "returned", "expected"],
    [
        ("id", "put", "200", "Document", DOCUMENT_ECHOES),
        ("document_id", "put", "200", "Document", DOCUMENT_ECHOES),
        ("document_id", "put", "204", None, DOCUMENT_ECHOES),
        ("document_id", "patch", "200", "DocumentSummary", DOCUMENT_ECHOES),
    ],
    ids=["same-parameter", "named-parameter", "no-content", "summary"],
)
def test_lock_counter_keeps_its_echo_instead_of_a_versions_collection(
    ctx, parameter, method, status, returned, expected
):
    # `version` guards concurrent updates; the `DocumentVersion` items under the document are not what it takes.
    paths = {
        **operation_with_body(
            "post",
            "/documents",
            "201",
            {"type": "object", "properties": {"title": {"type": "string"}}},
            component_ref("Document"),
        ),
        "/documents/{id}": {
            **operation("get", "/documents/{id}", "200", component_ref("Document"), [path_param("id", "integer")])[
                "/documents/{id}"
            ],
            **operation_with_body(
                method,
                "/documents/{id}",
                status,
                {"type": "object", "properties": {"title": {"type": "string"}, "version": INTEGER}},
                component_ref(returned) if returned else None,
                parameters=[path_param("id", "integer")],
            )["/documents/{id}"],
        },
        **operation(
            "get",
            f"/documents/{{{parameter}}}/versions",
            "200",
            {"type": "array", "items": component_ref("DocumentVersion")},
            [path_param(parameter, "integer")],
        ),
    }
    schemas = {
        "Document": VERSIONED_DOCUMENT,
        "DocumentSummary": {"type": "object", "properties": {"id": INTEGER, "title": {"type": "string"}}},
        "DocumentVersion": NAMED,
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})

    assert (
        sorted(
            link[0]
            for link in inferred_links(graph)
            if link[2]["operationRef"] == f"#/paths/~1documents~1{{id}}/{method}"
            and link[2].get("requestBody", {}).get("version") == "$response.body#/version"
        )
        == expected
    )
    assert [
        link[0] for link in inferred_links(graph) if link[0] == f"#/paths/~1documents~1{{{parameter}}}~1versions/get"
    ] == []


@pytest.mark.parametrize(
    ["location", "path"],
    [("body", "/documents"), ("query", "/documents")],
    ids=["create", "filter"],
)
def test_counter_named_after_the_items_own_subcollection_is_not_bound(ctx, location, path):
    # `DocumentVersion` items live under `/documents/{id}`, so a `version` on documents themselves is a counter.
    paths = {
        **operation(
            "get",
            "/documents/{document_id}/versions",
            "200",
            {"type": "array", "items": component_ref("DocumentVersion")},
            [path_param("document_id", "integer")],
        ),
    }
    if location == "body":
        paths.update(
            operation_with_body(
                "post",
                path,
                "201",
                {"type": "object", "properties": {"title": {"type": "string"}, "version": INTEGER}},
                {"type": "object", "properties": {"id": INTEGER}},
            )
        )
    else:
        paths.update(
            operation(
                "get",
                path,
                "200",
                {"type": "array", "items": component_ref("Document")},
                parameters=[ctx.openapi.parameter("query", "version", INTEGER, required=None)],
            )
        )

    _, graph = analyze_dependencies(
        ctx, paths, components={"schemas": {"Document": VERSIONED_DOCUMENT, "DocumentVersion": NAMED}}
    )

    assert [link for link in inferred_links(graph) if link[0].endswith("~1versions/get")] == []


def test_second_consumer_of_a_foreign_key_gets_its_own_link(ctx):
    # Two reads of the same resource are distinct destinations, not one.
    order = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "customer_id": {"type": "string"}},
        "required": ["id", "customer_id"],
    }
    paths = {
        **operation("post", "/orders", "201", order, operation_id="createOrder"),
        **operation("get", "/customers/{id}", "200", parameters=[path_param("id")], operation_id="getCustomer"),
        **operation(
            "get", "/customers/{id}/invoices", "200", parameters=[path_param("id")], operation_id="listInvoices"
        ),
    }

    _, graph = analyze_dependencies(ctx, paths)

    assert sorted(
        definition.to_openapi()["operationRef"] for entry in graph.iter_links() for definition in entry.links.values()
    ) == ["#/paths/~1customers~1{id}/get", "#/paths/~1customers~1{id}~1invoices/get"]


def test_nested_collection_producer_links_into_top_level_id_consumer(ctx):
    # `POST /lessons/{lessonId}/bookmarks` is the only way to make a bookmark; `/bookmarks/{id}` is where it is read.
    bookmark = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "lessonId": {"type": "string"}},
        "required": ["id", "lessonId"],
    }
    paths = {
        **operation(
            "post",
            "/lessons/{lessonId}/bookmarks",
            "201",
            bookmark,
            parameters=[path_param("lessonId")],
            operation_id="createBookmark",
        ),
        **operation(
            "patch",
            "/bookmarks/{id}",
            "200",
            parameters=[path_param("id")],
            operation_id="updateBookmark",
        ),
    }

    _, graph = analyze_dependencies(ctx, paths)

    assert inferred_links(graph) == [
        [
            "#/paths/~1lessons~1{lessonId}~1bookmarks/post",
            "201",
            {
                "operationRef": "#/paths/~1bookmarks~1{id}/patch",
                "parameters": {"path.id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_unresolvable_response_ref_keeps_path_keyed_link(ctx):
    trigger = {"content": {"application/json": {"schema": component_ref("Missing")}}}
    paths = {
        "/triggers/{name}": {
            "post": {"parameters": [path_param("name")], "responses": {"201": trigger}},
            "get": {"parameters": [path_param("name")], "responses": {"200": trigger}},
        }
    }

    _, graph = analyze_dependencies(ctx, paths)

    assert inferred_links(graph) == [
        [
            "#/paths/~1triggers~1{name}/post",
            "201",
            {
                "operationRef": "#/paths/~1triggers~1{name}/get",
                "parameters": {"path.name": "$request.path.name"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


@pytest.mark.parametrize(
    ("items", "expected"),
    [({"type": "string"}, True), (component_ref("Trigger"), False)],
    ids=["names", "objects"],
)
def test_path_keyed_producer_feeds_array_body(ctx, items, expected):
    trigger = {"content": {"application/json": {"schema": component_ref("Missing")}}}
    paths = {
        "/triggers/{name}": {"post": {"parameters": [path_param("name")], "responses": {"201": trigger}}},
        "/triggers": {
            "put": {
                "requestBody": ctx.openapi.request_body({"type": "array", "items": items}),
                "responses": {"204": {"description": "OK"}},
            }
        },
    }
    components = {"schemas": {"Trigger": {"type": "object", "properties": {"name": {"type": "string"}}}}}

    _, graph = analyze_dependencies(ctx, paths, components=components)

    link = [
        "#/paths/~1triggers~1{name}/post",
        "201",
        {
            "operationRef": "#/paths/~1triggers/put",
            "requestBody": ["$request.path.name"],
            "x-schemathesis": {"is_inferred": True, "merge_body": True},
        },
    ]
    assert inferred_links(graph) == ([link] if expected else [])


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"title": {"type": "string"}}, False),
        ({"title": {"type": "string"}, "id": {"type": "string"}}, True),
    ],
    ids=["no-id-field", "id-field"],
)
@pytest.mark.parametrize("name", ["pk", "identifier"])
def test_bare_pk_or_identifier_parameter_links_to_id_field(ctx, name, fields, expected):
    paths = {
        **operation("post", "/items", "201", {"type": "object", "properties": fields}, operation_id="createItem"),
        **operation("get", f"/items/{{{name}}}", "200", None, parameters=[path_param(name)], operation_id="getItem"),
    }

    _, graph = analyze_dependencies(ctx, paths)

    links = [
        [
            "#/paths/~1items/post",
            "201",
            {
                "operationRef": f"#/paths/~1items~1{{{name}}}/get",
                "parameters": {f"path.{name}": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]
    assert inferred_links(graph) == (links if expected else [])


PRIMARY_KEYED_PART = {
    "type": "object",
    "properties": {"pk": {"type": "integer", "readOnly": True}, "name": {"type": "string"}},
    "required": ["pk", "name"],
}


def test_identifier_parameters_take_primary_key_field(ctx):
    # Django REST Framework serializers name the key `pk` while paths and foreign keys say `id`.
    paths = {
        **operation("post", "/parts", "201", component_ref("Part")),
        **operation("post", "/parts/{id}/copy", "200", parameters=[path_param("id", "integer")]),
        **operation_with_body(
            "post", "/stock", "201", {"type": "object", "properties": {"part_id": {"type": "integer"}}}
        ),
        **operation(
            "get",
            "/builds",
            "200",
            parameters=[ctx.openapi.parameter("query", "part_id", {"type": "integer"}, required=None)],
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Part": PRIMARY_KEYED_PART}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1parts/post",
            "201",
            {
                "operationRef": "#/paths/~1parts~1{id}~1copy/post",
                "parameters": {"path.id": "$response.body#/pk"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1parts/post",
            "201",
            {
                "operationRef": "#/paths/~1stock/post",
                "requestBody": {"part_id": "$response.body#/pk"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ],
        [
            "#/paths/~1parts/post",
            "201",
            {
                "operationRef": "#/paths/~1builds/get",
                "parameters": {"query.part_id": "$response.body#/pk"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
    ]


UUID = {"type": "string", "format": "uuid"}
UUID_IDS = {"type": "array", "items": UUID}
INTEGER_IDS = {"type": "array", "items": INTEGER}


def owner_member_id(schema):
    return {"owner": {"type": "object", "properties": {"member_id": schema}}}


def status_envelope(schema):
    return {"type": "object", "properties": {"response": schema}}


# A row declaring a type is the whole created response, e.g. a bare id, rather than the group's properties.
@pytest.mark.parametrize(
    ("component", "consumer_first"),
    [("Group", False), ("Group", True), ("UserGroup", False)],
    ids=["producer-first", "consumer-first", "suffix-named-producer"],
)
@pytest.mark.parametrize(
    ("location", "name", "path", "schema", "properties", "field"),
    [
        ("path", "id", "/groups/{id}", INTEGER, {"pk": INTEGER}, "pk"),
        ("path", "id", "/groups/{id}", UUID, {"pk": INTEGER}, None),
        ("path", "id", "/groups/{id}", UUID, {"id": INTEGER}, None),
        ("path", "id", "/groups/{id}", UUID, {"id": UUID}, "id"),
        ("path", "id", "/groups/{id}", UUID, {"id": INTEGER, "uuid": UUID}, "uuid"),
        ("path", "id", "/groups/{id}", UUID, {"pk": INTEGER, "uuid": UUID}, "uuid"),
        ("path", "groupId", "/members/{groupId}", INTEGER, {"pk": INTEGER}, "pk"),
        ("path", "groupId", "/members/{groupId}", UUID, {"pk": INTEGER}, None),
        ("path", "group_id", "/members/{group_id}", INTEGER, {"pk": INTEGER}, "pk"),
        ("path", "group_id", "/members/{group_id}", UUID, {"pk": INTEGER}, None),
        ("query", "groupId", "/members", INTEGER, {"pk": INTEGER}, "pk"),
        ("query", "groupId", "/members", UUID, {"pk": INTEGER}, None),
        ("header", "group_id", "/members", INTEGER, {"pk": INTEGER}, "pk"),
        ("header", "group_id", "/members", UUID, {"pk": INTEGER}, None),
        ("path", "uuid", "/groups/{uuid}", UUID, {"id": UUID}, "id"),
        ("path", "uuid", "/groups/{uuid}", UUID, {"id": INTEGER}, None),
        ("path", "uuid", "/groups/{uuid}", UUID, {"pk": INTEGER}, None),
        ("path", "uuid", "/groups/{uuid}", {**UUID, "pattern": "^[0-9a-f-]+$"}, {"id": INTEGER}, None),
        ("path", "uid", "/groups/{uid}", UUID, {"pk": INTEGER}, None),
        ("path", "groupUuid", "/groups/{groupUuid}", UUID, {"pk": INTEGER}, None),
        ("path", "groupGuid", "/groups/{groupGuid}", UUID, {"pk": INTEGER}, None),
        ("query", "group_id", "/members", UUID_IDS, {"id": INTEGER}, None),
        ("query", "group_id", "/members", UUID_IDS, {"id": UUID}, "id"),
        ("query", "group_id", "/members", INTEGER_IDS, {"id": INTEGER}, "id"),
        ("path", "id", "/members/{id}", UUID, {"member_id": INTEGER}, None),
        ("path", "id", "/members/{id}", UUID, {"member_id": UUID}, "member_id"),
        ("path", "id", "/members/{id}", INTEGER, {"member_id": INTEGER}, "member_id"),
        ("path", "id", "/members/{id}", UUID, owner_member_id(INTEGER), None),
        ("path", "id", "/members/{id}", UUID, owner_member_id(UUID), "owner/member_id"),
        ("path", "id", "/members/{id}", UUID, {"member_ids": INTEGER_IDS}, None),
        ("path", "id", "/members/{id}", UUID, {"member_ids": UUID_IDS}, "member_ids/*"),
        ("query", "id", "/members", UUID_IDS, {"member_id": INTEGER_IDS}, None),
        ("query", "id", "/members", UUID_IDS, {"member_id": UUID_IDS}, "member_id"),
        ("path", "id", "/groups/{id}", UUID, INTEGER, None),
        ("path", "id", "/groups/{id}", UUID, {"type": "string"}, ""),
        ("path", "id", "/groups/{id}", INTEGER, INTEGER, ""),
        ("path", "id", "/groups/{id}", UUID, status_envelope(INTEGER), None),
        ("path", "id", "/groups/{id}", UUID, status_envelope({"type": "string"}), "response"),
    ],
    ids=[
        "id-integer-pk",
        "id-uuid-integer-pk",
        "id-uuid-integer-id",
        "id-uuid-uuid-id",
        "id-uuid-integer-id-beside-uuid",
        "id-uuid-integer-pk-beside-uuid",
        "prefixed-id-integer-pk",
        "prefixed-id-uuid-integer-pk",
        "snake-id-integer-pk",
        "snake-id-uuid-integer-pk",
        "query-integer-pk",
        "query-uuid-integer-pk",
        "header-integer-pk",
        "header-uuid-integer-pk",
        "uuid-uuid-id",
        "uuid-integer-id",
        "uuid-integer-pk",
        "uuid-with-pattern-integer-id",
        "uid-integer-pk",
        "prefixed-uuid-integer-pk",
        "prefixed-guid-integer-pk",
        "query-uuid-array-integer-id",
        "query-uuid-array-uuid-id",
        "query-integer-array-integer-id",
        "foreign-key-uuid-integer",
        "foreign-key-uuid-uuid",
        "foreign-key-integer-integer",
        "nested-foreign-key-uuid-integer",
        "nested-foreign-key-uuid-uuid",
        "foreign-key-array-uuid-integer",
        "foreign-key-array-uuid-uuid",
        "foreign-key-holding-array-uuid-integer",
        "foreign-key-holding-array-uuid-uuid",
        "created-id-uuid-integer",
        "created-id-uuid-string",
        "created-id-integer-integer",
        "wrapped-created-id-uuid-integer",
        "wrapped-created-id-uuid-string",
    ],
)
def test_identifier_parameters_take_fields_their_format_accepts(
    ctx, location, name, path, schema, properties, field, component, consumer_first
):
    created = properties if "type" in properties else component_ref(component)
    producer = operation("post", "/groups", "201", created)
    consumer = operation("get", path, "200", parameters=[ctx.openapi.parameter(location, name, schema)])
    paths = {**consumer, **producer} if consumer_first else {**producer, **consumer}

    _, graph = analyze_dependencies(
        ctx, paths, components={"schemas": {component: {"type": "object", "properties": properties}}}
    )

    links = [
        [
            "#/paths/~1groups/post",
            "201",
            {
                "operationRef": f"#/paths/{path.replace('/', '~1')}/get",
                "parameters": {f"{location}.{name}": f"$response.body#/{field}" if field else "$response.body#"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]
    assert inferred_links(graph) == (links if field is not None else [])


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("owner_guid", "guid"),
        ("owner-guid", "guid"),
        ("ownerGuid", "guid"),
        ("owner_uuid", "uuid"),
        ("owner-uuid", "uuid"),
        ("ownerUuid", "uuid"),
        ("owner_slug", "slug"),
        ("owner-slug", "slug"),
        ("owner_id", "id"),
        ("owner-id", "id"),
    ],
    ids=[
        "snake-guid",
        "hyphen-guid",
        "camel-guid",
        "snake-uuid",
        "hyphen-uuid",
        "camel-uuid",
        "snake-slug",
        "hyphen-slug",
        "snake-id",
        "hyphen-id",
    ],
)
def test_path_parameter_takes_the_identifier_its_suffix_names(ctx, name, field):
    string = {"type": "string"}
    owner = {"type": "object", "properties": {"id": string, "guid": string, "uuid": string, "slug": string}}
    paths = {
        **operation("post", "/owners", "201", owner),
        **operation("get", f"/owners/{{{name}}}", "200", owner, parameters=[path_param(name)]),
    }

    _, graph = analyze_dependencies(ctx, paths)

    assert inferred_links(graph) == [
        [
            "#/paths/~1owners/post",
            "201",
            {
                "operationRef": f"#/paths/~1owners~1{{{name}}}/get",
                "parameters": {f"path.{name}": f"$response.body#/{field}"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


@pytest.mark.parametrize(
    ("items", "expected"), [(INTEGER, False), ({"type": "string"}, True)], ids=["integer", "string"]
)
def test_uuid_parameter_takes_only_listed_string_ids(ctx, items, expected):
    paths = {
        **operation("get", "/groups", "200", {"type": "array", "items": items}),
        **operation("get", "/groups/{id}", "200", parameters=[ctx.openapi.parameter("path", "id", UUID)]),
    }

    _, graph = analyze_dependencies(ctx, paths)

    links = [
        [
            "#/paths/~1groups/get",
            "200",
            {
                "operationRef": "#/paths/~1groups~1{id}/get",
                "parameters": {"path.id": "$response.body#/*"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]
    assert inferred_links(graph) == (links if expected else [])


@pytest.mark.parametrize(("key", "expected"), [(INTEGER, False), (UUID, True)], ids=["integer", "uuid"])
def test_uuid_parameter_takes_only_string_keys_a_creation_path_confirms(ctx, key, expected):
    paths = {
        **operation(
            "post",
            "/groups/{group_id}",
            "201",
            parameters=[ctx.openapi.parameter("path", "group_id", key)],
        ),
        **operation("get", "/members", "200", parameters=[ctx.openapi.parameter("query", "group_id", UUID)]),
    }

    _, graph = analyze_dependencies(ctx, paths)

    link = [
        "#/paths/~1groups~1{group_id}/post",
        "201",
        {
            "operationRef": "#/paths/~1members/get",
            "parameters": {"query.group_id": "$request.path.group_id"},
            "x-schemathesis": {"is_inferred": True},
        },
    ]
    assert inferred_links(graph) == ([link] if expected else [])


@pytest.mark.parametrize("consumer_first", [False, True], ids=["producer-first", "consumer-first"])
@pytest.mark.parametrize(("code", "expected"), [(UUID, True), (INTEGER, False)], ids=["uuid-code", "integer-code"])
def test_uuid_parameter_named_after_a_field_takes_only_that_field(ctx, code, expected, consumer_first):
    # A `code` holds a different value than the group's uuid `id`, so an integer `code` leaves `{code}` unbound.
    producer = operation("post", "/groups", "201", component_ref("Group"))
    consumer = operation("get", "/groups/{code}", "200", parameters=[ctx.openapi.parameter("path", "code", UUID)])
    paths = {**consumer, **producer} if consumer_first else {**producer, **consumer}

    _, graph = analyze_dependencies(
        ctx, paths, components={"schemas": {"Group": {"type": "object", "properties": {"id": UUID, "code": code}}}}
    )

    links = [
        [
            "#/paths/~1groups/post",
            "201",
            {
                "operationRef": "#/paths/~1groups~1{code}/get",
                "parameters": {"path.code": "$response.body#/code"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]
    assert inferred_links(graph) == (links if expected else [])


def test_primary_key_does_not_join_resources_that_share_a_word(ctx):
    # `/build/item/{id}` names a `BuildItem`; the `BomItem` registered first also ends in `Item` and declares `pk`.
    item = {
        "type": "object",
        "properties": {"pk": {"type": "integer", "readOnly": True}, "quantity": {"type": "number"}},
        "required": ["pk", "quantity"],
    }
    write = {"type": "object", "properties": {"quantity": {"type": "number"}}, "required": ["quantity"]}
    paths = {
        **operation_with_body("post", "/bom", "201", write, component_ref("BomItem")),
        **operation_with_body(
            "put", "/bom/{id}", "200", write, component_ref("BomItem"), parameters=[path_param("id", "integer")]
        ),
        **operation_with_body("post", "/build/item", "201", write, component_ref("BuildItem")),
        **operation_with_body(
            "put",
            "/build/item/{id}",
            "200",
            write,
            component_ref("BuildItem"),
            parameters=[path_param("id", "integer")],
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"BomItem": item, "BuildItem": item}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1bom/post",
            "201",
            {
                "operationRef": "#/paths/~1bom~1{id}/put",
                "parameters": {"path.id": "$response.body#/pk"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1build~1item/post",
            "201",
            {
                "operationRef": "#/paths/~1build~1item~1{id}/put",
                "parameters": {"path.id": "$response.body#/pk"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
    ]


def test_string_partition_key_is_not_an_identifier(ctx):
    # A string `pk` next to a sort key `sk` partitions a table; it is not what `{id}` takes.
    order = {
        "type": "object",
        "properties": {"pk": {"type": "string"}, "sk": {"type": "string"}, "total": {"type": "number"}},
    }
    paths = {
        **operation("post", "/orders", "201", component_ref("Order")),
        **operation("get", "/orders/{id}", "200", component_ref("Order"), parameters=[path_param("id")]),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Order": order}})

    assert inferred_links(graph) == []


def test_named_primary_key_parameter_takes_the_key_of_a_prefixed_schema(ctx):
    # Nested routers name the parent key `{part_pk}` while the serializer is `PartDetail`.
    paths = {
        **operation("post", "/parts", "201", component_ref("PartDetail")),
        **operation("get", "/parts/{part_pk}/stock", "200", parameters=[path_param("part_pk", "integer")]),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"PartDetail": PRIMARY_KEYED_PART}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1parts/post",
            "201",
            {
                "operationRef": "#/paths/~1parts~1{part_pk}~1stock/get",
                "parameters": {"path.part_pk": "$response.body#/pk"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_named_primary_key_parameter_takes_a_string_key(ctx):
    # `{part_pk}` names the key itself, so a UUID `pk` is the one it takes.
    part = {"type": "object", "properties": {"pk": {"type": "string", "format": "uuid", "readOnly": True}}}
    paths = {
        **operation("post", "/parts", "201", component_ref("PartDetail")),
        **operation("get", "/parts/{part_pk}/stock", "200", parameters=[path_param("part_pk")]),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"PartDetail": part}})

    assert [link[2]["parameters"] for link in inferred_links(graph)] == [{"path.part_pk": "$response.body#/pk"}]


def option_list(key):
    return {
        "type": "object",
        "properties": {
            key: {"type": "integer"},
            "name": {"type": "string"},
            "choices": {"type": "array", "items": component_ref("OptionEntry")},
        },
        "required": [key, "name"],
    }


OPTIONS = "#/paths/~1options/post"
OPTION = "#/paths/~1options~1{id}/get"
OPTION_ENTRIES = "#/paths/~1options~1{id}~1entry/post"
OPTION_ENTRY = "#/paths/~1options~1{id}~1entry~1{entrypk}/get"
PARENT_PK = {"path.id": "$response.body#/pk"}
PARENT_ID = {"path.id": "$response.body#/id"}
LISTED_ENTRY = {"path.entrypk": "$response.body#/choices/*/id", "path.id": "$request.path.id"}
CREATED_ENTRY = {"path.entrypk": "$response.body#/id", "path.id": "$request.path.id"}


def option_links(parent):
    return [
        [OPTIONS, "201", parent_key_link(OPTION, parent)],
        [OPTIONS, "201", parent_key_link(OPTION_ENTRIES, parent)],
        [OPTIONS, "201", parent_key_link(OPTION_ENTRY, parent)],
        [OPTIONS, "201", parent_key_link(OPTION_ENTRY, {"path.entrypk": "$response.body#/choices/*/id"})],
        [OPTION, "200", parent_key_link(OPTION_ENTRIES, parent)],
        [OPTION, "200", parent_key_link(OPTION_ENTRY, parent)],
        [OPTION, "200", parent_key_link(OPTION_ENTRY, LISTED_ENTRY)],
        [OPTION_ENTRIES, "201", parent_key_link(OPTION_ENTRY, CREATED_ENTRY)],
    ]


@pytest.mark.parametrize(
    ["option", "key", "expected"],
    [
        (option_list("pk"), "pk", option_links(PARENT_PK)),
        (component_ref("OptionList"), "pk", option_links(PARENT_PK)),
        (
            {"allOf": [component_ref("OptionList")]},
            "pk",
            [
                [OPTIONS, "201", parent_key_link(OPTION, PARENT_PK)],
                [OPTIONS, "201", parent_key_link(OPTION_ENTRIES, PARENT_PK)],
                [OPTIONS, "201", parent_key_link(OPTION_ENTRY, PARENT_PK)],
                [OPTION, "200", parent_key_link(OPTION_ENTRIES, PARENT_PK)],
                [OPTION, "200", parent_key_link(OPTION_ENTRY, PARENT_PK)],
                [OPTION_ENTRIES, "201", parent_key_link(OPTION_ENTRY, CREATED_ENTRY)],
            ],
        ),
        (component_ref("OptionList"), "id", option_links(PARENT_ID)),
    ],
    ids=["inline", "reference", "all-of", "reference-keyed-by-id"],
)
def test_parent_key_and_nested_item_key_take_their_own_resources(ctx, option, key, expected):
    # `OptionEntry` starts with `Option` too, but it is the item under `{id}`, not what `{id}` names.
    paths = {
        **operation("post", "/options", "201", option),
        **operation("get", "/options/{id}", "200", option, [path_param("id", "integer")]),
        **operation("post", "/options/{id}/entry", "201", component_ref("OptionEntry"), [path_param("id", "integer")]),
        **operation(
            "get",
            "/options/{id}/entry/{entrypk}",
            "200",
            component_ref("OptionEntry"),
            [path_param("id", "integer"), path_param("entrypk", "integer")],
        ),
    }
    entry = {"type": "object", "properties": {"id": {"type": "integer"}, "value": {"type": "string"}}}

    _, graph = analyze_dependencies(
        ctx, paths, components={"schemas": {"OptionList": option_list(key), "OptionEntry": entry}}
    )

    assert inferred_links(graph) == expected


def order_item_paths(parent, parameters, order, item):
    order_parameters = [*parameters, path_param("orderpk", "integer")]
    items = f"{parent}/orders/{{orderpk}}/items"
    return {
        **operation("post", f"{parent}/orders", "201", component_ref(order), parameters),
        **operation("get", f"{parent}/orders/{{orderpk}}", "200", component_ref(order), order_parameters),
        **operation("post", items, "201", component_ref(item), order_parameters),
        **operation(
            "get",
            f"{items}/{{itempk}}",
            "200",
            component_ref(item),
            [*order_parameters, path_param("itempk", "integer")],
        ),
    }


def store_order_paths(item):
    return {
        **operation("post", "/stores", "201", component_ref("Store")),
        **operation("get", "/stores/{id}", "200", component_ref("Store"), [path_param("id", "integer")]),
        **order_item_paths("/stores/{id}", [path_param("id", "integer")], "StoreOrder", item),
    }


STORES = "#/paths/~1stores/post"
STORE = "#/paths/~1stores~1{id}/get"
STORE_ORDERS = "#/paths/~1stores~1{id}~1orders/post"
STORE_ORDER = "#/paths/~1stores~1{id}~1orders~1{orderpk}/get"
STORE_ORDER_ITEMS = "#/paths/~1stores~1{id}~1orders~1{orderpk}~1items/post"
STORE_ORDER_ITEM = "#/paths/~1stores~1{id}~1orders~1{orderpk}~1items~1{itempk}/get"
STORE_ORDER_LINKS = [
    [STORES, "201", parent_key_link(STORE, PARENT_ID)],
    [STORES, "201", parent_key_link(STORE_ORDERS, PARENT_ID)],
    [STORES, "201", parent_key_link(STORE_ORDER, PARENT_ID)],
    [STORES, "201", parent_key_link(STORE_ORDER_ITEMS, PARENT_ID)],
    [STORES, "201", parent_key_link(STORE_ORDER_ITEM, PARENT_ID)],
    [STORE, "200", parent_key_link(STORE_ORDERS, PARENT_ID)],
    [STORE, "200", parent_key_link(STORE_ORDER, PARENT_ID)],
    [STORE, "200", parent_key_link(STORE_ORDER_ITEMS, PARENT_ID)],
    [STORE, "200", parent_key_link(STORE_ORDER_ITEM, PARENT_ID)],
    [
        STORE_ORDERS,
        "201",
        parent_key_link(STORE_ORDER, {"path.orderpk": "$response.body#/id", "path.id": "$request.path.id"}),
    ],
    [
        STORE_ORDER_ITEMS,
        "201",
        parent_key_link(
            STORE_ORDER_ITEM,
            {
                "path.itempk": "$response.body#/id",
                "path.orderpk": "$request.path.orderpk",
                "path.id": "$request.path.id",
            },
        ),
    ],
]
PK_ORDERS = "#/paths/~1orders/post"
PK_ORDER = "#/paths/~1orders~1{orderpk}/get"
PK_ORDER_ITEMS = "#/paths/~1orders~1{orderpk}~1items/post"
PK_ORDER_ITEM = "#/paths/~1orders~1{orderpk}~1items~1{itempk}/get"
PK_ORDER_KEY = {"path.orderpk": "$response.body#/id"}
PK_ORDER_ITEM_KEY = {"path.itempk": "$response.body#/id", "path.orderpk": "$request.path.orderpk"}


@pytest.mark.parametrize(
    ["paths", "schemas", "expected"],
    [
        (store_order_paths("StoreOrderItem"), ["Store", "StoreOrder", "StoreOrderItem"], STORE_ORDER_LINKS),
        (store_order_paths("StoreOrderItemDetail"), ["Store", "StoreOrder", "StoreOrderItemDetail"], STORE_ORDER_LINKS),
        (
            {
                path: item
                for path, item in order_item_paths("", [], "Order", "OrderItemDetail").items()
                if "/items" in path
            },
            ["OrderItemDetail"],
            [[PK_ORDER_ITEMS, "201", parent_key_link(PK_ORDER_ITEM, PK_ORDER_ITEM_KEY)]],
        ),
        (
            order_item_paths("", [], "Order", "OrderItem"),
            ["Order", "OrderItem"],
            [
                [PK_ORDERS, "201", parent_key_link(PK_ORDER, PK_ORDER_KEY)],
                [PK_ORDERS, "201", parent_key_link(PK_ORDER_ITEMS, PK_ORDER_KEY)],
                [PK_ORDERS, "201", parent_key_link(PK_ORDER_ITEM, PK_ORDER_KEY)],
                [PK_ORDER, "200", parent_key_link(PK_ORDER_ITEMS, PK_ORDER_KEY)],
                [PK_ORDER, "200", parent_key_link(PK_ORDER_ITEM, PK_ORDER_KEY)],
                [PK_ORDER_ITEMS, "201", parent_key_link(PK_ORDER_ITEM, PK_ORDER_ITEM_KEY)],
            ],
        ),
    ],
    ids=["under-a-parent", "item-schema-with-suffix", "without-parent-producer", "parent-named-after-its-segment"],
)
def test_concatenated_parent_key_does_not_take_nested_item_identifier(ctx, paths, schemas, expected):
    item = {"type": "object", "properties": {"id": {"type": "integer"}}}

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": dict.fromkeys(schemas, item)})

    assert inferred_links(graph) == expected


LOGS = operation("post", "/logs", "201", component_ref("LogEntry"))
ITEM_KEYED_BY_ID = {"type": "object", "properties": {"id": {"type": "integer"}}}
JOURNAL_ENTRIES = "#/paths/~1entries/get"
JOURNAL_ENTRY = "#/paths/~1entries~1{entrypk}/get"
ORDER_KEY = [path_param("orderpk", "integer")]
ORDER_ITEMS = operation("post", "/orders/{orderpk}/items", "201", component_ref("OrderItem"), ORDER_KEY)


@pytest.mark.parametrize(
    ["paths", "schemas", "expected"],
    [
        (
            {
                **LOGS,
                **operation("post", "/options", "201", component_ref("OptionList")),
                **operation("get", "/options/{id}", "200", component_ref("OptionList"), [path_param("id", "integer")]),
                **operation(
                    "get",
                    "/options/{id}/entry/{entrypk}",
                    "200",
                    component_ref("OptionEntry"),
                    [path_param("id", "integer"), path_param("entrypk", "integer")],
                ),
            },
            {"LogEntry": ITEM_KEYED_BY_ID, "OptionList": option_list("pk"), "OptionEntry": ITEM_KEYED_BY_ID},
            [
                [OPTIONS, "201", parent_key_link(OPTION, PARENT_PK)],
                [OPTIONS, "201", parent_key_link(OPTION_ENTRY, PARENT_PK)],
                [OPTIONS, "201", parent_key_link(OPTION_ENTRY, {"path.entrypk": "$response.body#/choices/*/id"})],
                [OPTION, "200", parent_key_link(OPTION_ENTRY, PARENT_PK)],
                [OPTION, "200", parent_key_link(OPTION_ENTRY, LISTED_ENTRY)],
            ],
        ),
        (
            {
                **LOGS,
                **operation("get", "/entries", "200", {"type": "array", "items": component_ref("JournalEntry")}),
                **operation(
                    "get",
                    "/entries/{entrypk}",
                    "200",
                    component_ref("JournalEntry"),
                    [path_param("entrypk", "integer")],
                ),
            },
            {"LogEntry": ITEM_KEYED_BY_ID, "JournalEntry": ITEM_KEYED_BY_ID},
            [[JOURNAL_ENTRIES, "200", parent_key_link(JOURNAL_ENTRY, {"path.entrypk": "$response.body#/*/id"})]],
        ),
        (
            {**ORDER_ITEMS, **operation("get", "/orders/{orderpk}", "200", component_ref("OrderDetail"), ORDER_KEY)},
            {"OrderItem": ITEM_KEYED_BY_ID, "OrderDetail": ITEM_KEYED_BY_ID},
            [],
        ),
        (
            {**ORDER_ITEMS, **operation("delete", "/orders/{orderpk}", "204", parameters=ORDER_KEY)},
            {"OrderItem": ITEM_KEYED_BY_ID},
            [],
        ),
        (
            {
                **ORDER_ITEMS,
                **operation(
                    "get",
                    "/orders/{orderpk}",
                    "200",
                    {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "items": {"type": "array", "items": component_ref("OrderItem")},
                        },
                    },
                    ORDER_KEY,
                ),
            },
            {"OrderItem": ITEM_KEYED_BY_ID},
            [],
        ),
        (
            {**ORDER_ITEMS, **operation("get", "/orders/{orderpk}", "200", component_ref("OrderView"), ORDER_KEY)},
            {
                "OrderItem": ITEM_KEYED_BY_ID,
                "OrderView": {
                    "type": "object",
                    "properties": {"latest": component_ref("OrderItem"), "total": {"type": "integer"}},
                },
            },
            [],
        ),
        (
            {**ORDER_ITEMS, **operation("get", "/orders/{orderpk}", "200", component_ref("Order"), ORDER_KEY)},
            {"OrderItem": ITEM_KEYED_BY_ID, "Order": ITEM_KEYED_BY_ID},
            [[PK_ORDER, "200", parent_key_link(PK_ORDER_ITEMS, PK_ORDER_KEY)]],
        ),
    ],
    ids=[
        "nested-entry",
        "listed-entry",
        "order-detail-after-items",
        "order-delete-after-items",
        "order-embedding-items",
        "order-embedding-an-item",
        "order-after-items",
    ],
)
def test_concatenated_item_key_takes_what_its_operation_returns(ctx, paths, schemas, expected):
    # `LogEntry` and `OrderItem` match `{entrypk}` and `{orderpk}` by name, yet these operations return other resources.
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})

    assert inferred_links(graph) == expected


def test_parent_key_without_parent_item_does_not_take_nested_item_identifier(ctx):
    paths = {
        **operation("post", "/options", "201", component_ref("OptionList")),
        **operation("post", "/options/{id}/entry", "201", component_ref("OptionEntry"), [path_param("id", "integer")]),
        **operation(
            "get",
            "/options/{id}/entry/{entrypk}",
            "200",
            component_ref("OptionEntry"),
            [path_param("id", "integer"), path_param("entrypk", "integer")],
        ),
    }
    entry = {"type": "object", "properties": {"id": {"type": "integer"}, "value": {"type": "string"}}}

    _, graph = analyze_dependencies(
        ctx, paths, components={"schemas": {"OptionList": option_list("pk"), "OptionEntry": entry}}
    )

    assert inferred_links(graph) == [
        [OPTIONS, "201", parent_key_link(OPTION_ENTRY, {"path.entrypk": "$response.body#/choices/*/id"})],
        [OPTION_ENTRIES, "201", parent_key_link(OPTION_ENTRY, CREATED_ENTRY)],
    ]


@pytest.mark.parametrize(
    ["collection", "segment", "schema_name"],
    [("users", "profile", "UserProfile"), ("orders", "detail", "OrderDetail"), ("jobs", "run", "JobRun")],
    ids=["profile", "detail", "run"],
)
def test_parent_key_takes_the_created_schema_named_after_a_segment_without_items(ctx, collection, segment, schema_name):
    created = f"#/paths/~1{collection}/post"
    read = f"#/paths/~1{collection}~1{{id}}~1{segment}/get"
    delete = f"#/paths/~1{collection}~1{{id}}~1{segment}/delete"
    paths = {
        **operation("post", f"/{collection}", "201", component_ref(schema_name)),
        f"/{collection}/{{id}}/{segment}": {
            "get": {**response("200", component_ref(schema_name)), "parameters": [path_param("id", "integer")]},
            "delete": {**response("204"), "parameters": [path_param("id", "integer")]},
        },
    }
    created_schema = {"type": "object", "properties": {"id": {"type": "integer"}, "email": {"type": "string"}}}

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {schema_name: created_schema}})

    assert inferred_links(graph) == [
        [created, "201", parent_key_link(read, PARENT_ID)],
        [created, "201", parent_key_link(delete, PARENT_ID)],
        [read, "200", parent_key_link(delete, PARENT_ID)],
    ]


PLANNER = {"type": "object", "properties": {"pk": {"type": "integer"}, "name": {"type": "string"}}, "required": ["pk"]}
PLANNERS = "#/paths/~1planners/post"
PLANNER_ITEM = "#/paths/~1planners~1{id}/get"
POPULATE = "#/paths/~1planners~1{id}~1populate/put"
TEAM_ITEM = "#/paths/~1teams~1{id}/get"


@pytest.mark.parametrize(
    ["extra_paths", "schemas", "expected"],
    [
        (
            {},
            {"PlannerDetail": PLANNER},
            [
                [PLANNERS, "201", parent_key_link(PLANNER_ITEM, PARENT_PK)],
                [PLANNERS, "201", parent_key_link(POPULATE, PARENT_PK)],
                [PLANNER_ITEM, "200", parent_key_link(POPULATE, PARENT_PK)],
            ],
        ),
        (
            operation("get", "/goals/{id}", "200", component_ref("Goal"), [path_param("id", "integer")]),
            {
                "PlannerDetail": PLANNER,
                "Goal": {"type": "object", "properties": {"id": {"type": "integer"}, "plannerId": {"type": "integer"}}},
            },
            [
                [PLANNERS, "201", parent_key_link(PLANNER_ITEM, PARENT_PK)],
                [
                    "#/paths/~1goals~1{id}/get",
                    "200",
                    parent_key_link(POPULATE, {"path.id": "$response.body#/plannerId"}),
                ],
            ],
        ),
        (
            {
                **operation("post", "/teams", "201", component_ref("PlannerDetail")),
                **operation("get", "/teams/{id}", "200", component_ref("PlannerDetail"), [path_param("id", "integer")]),
            },
            {"PlannerDetail": PLANNER},
            [
                [PLANNERS, "201", parent_key_link(PLANNER_ITEM, PARENT_PK)],
                [PLANNERS, "201", parent_key_link(TEAM_ITEM, PARENT_PK)],
                [PLANNER_ITEM, "200", parent_key_link(TEAM_ITEM, PARENT_PK)],
                ["#/paths/~1teams/post", "201", parent_key_link(PLANNER_ITEM, PARENT_PK)],
                ["#/paths/~1teams/post", "201", parent_key_link(TEAM_ITEM, PARENT_PK)],
                [TEAM_ITEM, "200", parent_key_link(PLANNER_ITEM, PARENT_PK)],
            ],
        ),
    ],
    ids=["parent-item", "parent-key-field", "shape-of-several-collections"],
)
def test_parent_key_takes_what_its_parent_item_takes(ctx, extra_paths, schemas, expected):
    paths = {
        **operation("post", "/planners", "201", component_ref("PlannerDetail")),
        **operation("get", "/planners/{id}", "200", component_ref("PlannerDetail"), [path_param("id", "integer")]),
        **operation("put", "/planners/{id}/populate", "204", parameters=[path_param("id", "integer")]),
        **extra_paths,
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": schemas})

    assert inferred_links(graph) == expected


def test_parent_key_keeps_the_key_its_own_creator_takes(ctx):
    created = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    paths = {
        **operation("post", "/workflows", "201", component_ref("CreateWorkflowResponse")),
        **operation("post", "/workflows/{id}", "204", parameters=[path_param("id")]),
        **operation("post", "/workflows/{id}/start", "204", parameters=[path_param("id")]),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"CreateWorkflowResponse": created}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1workflows/post",
            "201",
            parent_key_link("#/paths/~1workflows~1{id}/post", {"path.id": "$response.body#/id"}),
        ],
        [
            "#/paths/~1workflows~1{id}/post",
            "204",
            parent_key_link("#/paths/~1workflows~1{id}~1start/post", {"path.id": "$request.path.id"}),
        ],
    ]


def test_parent_key_of_a_self_nested_collection_takes_its_items(ctx):
    paths = {
        **operation("post", "/folders", "201", component_ref("SubFolder")),
        **operation(
            "get",
            "/folders/{id}/folders",
            "200",
            {"type": "array", "items": component_ref("SubFolder")},
            [path_param("id", "integer")],
        ),
    }
    folder = {"type": "object", "properties": {"id": {"type": "integer"}}}

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"SubFolder": folder}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1folders/post",
            "201",
            parent_key_link("#/paths/~1folders~1{id}~1folders/get", {"path.id": "$response.body#/id"}),
        ]
    ]


def test_body_field_ending_in_pk_is_not_a_primary_key(ctx):
    # `serverpk` holds a public key, not the key of a server.
    server = {"type": "object", "properties": {"serverid": {"type": "string"}, "serverpk": {"type": "string"}}}
    paths = {
        **operation_with_body(
            "post",
            "/servers",
            "201",
            {"type": "object", "properties": {"serverpk": {"type": "string"}}, "required": ["serverpk"]},
            component_ref("Server"),
        ),
        **operation("get", "/servers/{serverid}", "200", component_ref("Server"), [path_param("serverid")]),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Server": server}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1servers/post",
            "201",
            parent_key_link("#/paths/~1servers~1{serverid}/get", {"path.serverid": "$response.body#/serverid"}),
        ]
    ]


def test_identifier_inside_a_path_segment_takes_a_prefixed_schema(ctx):
    paths = {
        **operation("post", "/reports", "201", component_ref("ReportDetail")),
        **operation("get", "/reports/{id}.csv", "200", parameters=[path_param("id", "integer")]),
    }
    report = {"type": "object", "properties": {"id": {"type": "integer"}}}

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"ReportDetail": report}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1reports/post",
            "201",
            parent_key_link("#/paths/~1reports~1{id}.csv/get", {"path.id": "$response.body#/id"}),
        ]
    ]


@pytest.mark.parametrize(
    ["field", "identifier"],
    [
        ("productName", "product_id"),
        ("ProductName", "ProductSid"),
        ("product_name", "productId"),
        ("productName", "id"),
    ],
)
def test_name_keyed_producer_fills_only_name_parameters(ctx, field, identifier):
    # `POST /products {productName}` confirms a product by its name, which is not its identifier.
    body = {"type": "object", "properties": {field: {"type": "string"}}, "required": [field]}
    paths = {
        **operation_with_body("post", "/products", "201", body, operation_id="createProduct"),
        **operation(
            "get", "/products/{productName}", "200", parameters=[path_param("productName")], operation_id="getProduct"
        ),
        **operation(
            "get",
            f"/products/{{{identifier}}}/reviews",
            "200",
            parameters=[path_param(identifier)],
            operation_id="listReviews",
        ),
    }

    _, graph = analyze_dependencies(ctx, paths)

    assert inferred_links(graph) == [
        [
            "#/paths/~1products/post",
            "201",
            {
                "operationRef": "#/paths/~1products~1{productName}/get",
                "parameters": {"path.productName": f"$request.body#/{field}"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_path_keyed_producer_fills_only_identifier_fields(ctx):
    # The confirmed path parameter is the conversation identifier; it can't stand in for its participants.
    conversation = {
        "type": "object",
        "properties": {"convId": {"type": "string"}, "participants": {"type": "array", "items": {"type": "string"}}},
        "required": ["convId", "participants"],
    }
    participants = {
        "type": "object",
        "properties": {"participants": {"type": "array", "items": {"type": "string"}}},
        "required": ["participants"],
    }
    paths = {
        **operation(
            "get",
            "/conversations/{convId}",
            "200",
            conversation,
            parameters=[path_param("convId")],
            operation_id="getConversation",
        ),
        **operation(
            "post",
            "/conversations/moderate/{convId}",
            "200",
            parameters=[path_param("convId")],
            operation_id="moderateConversation",
        ),
        **operation_with_body(
            "post",
            "/conversations/{convId}/participants",
            "200",
            participants,
            parameters=[path_param("convId")],
            operation_id="addParticipants",
        ),
    }

    _, graph = analyze_dependencies(ctx, paths)

    assert inferred_links(graph) == [
        [
            "#/paths/~1conversations~1{convId}/get",
            "200",
            {
                "operationRef": "#/paths/~1conversations~1moderate~1{convId}/post",
                "parameters": {"path.convId": "$response.body#/convId"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1conversations~1{convId}/get",
            "200",
            {
                "operationRef": "#/paths/~1conversations~1{convId}~1participants/post",
                "parameters": {"path.convId": "$response.body#/convId"},
                "requestBody": {"participants": "$response.body#/participants"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ],
        [
            "#/paths/~1conversations~1moderate~1{convId}/post",
            "200",
            {
                "operationRef": "#/paths/~1conversations~1{convId}/get",
                "parameters": {"path.convId": "$request.path.convId"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1conversations~1moderate~1{convId}/post",
            "200",
            {
                "operationRef": "#/paths/~1conversations~1{convId}~1participants/post",
                "parameters": {"path.convId": "$request.path.convId"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
    ]


def test_name_is_copied_only_into_an_update_of_its_resource(ctx):
    # `POST /projects/user/{user_id} {name}` names the new project, not its owner.
    user = {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
        "required": ["id", "name"],
    }
    named = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
    paths = {
        "/users/{id}": {
            **operation("get", "/users/{id}", "200", user, parameters=[path_param("id", "integer")])["/users/{id}"],
            **operation_with_body("patch", "/users/{id}", "204", named, parameters=[path_param("id", "integer")])[
                "/users/{id}"
            ],
        },
        **operation_with_body(
            "post",
            "/projects/user/{user_id}",
            "201",
            named,
            parameters=[path_param("user_id", "integer")],
            operation_id="createUserProject",
        ),
    }

    _, graph = analyze_dependencies(ctx, paths)

    assert inferred_links(graph) == [
        [
            "#/paths/~1users~1{id}/get",
            "200",
            {
                "operationRef": "#/paths/~1users~1{id}/patch",
                "parameters": {"path.id": "$response.body#/id"},
                "requestBody": {"name": "$response.body#/name"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ],
        [
            "#/paths/~1users~1{id}/get",
            "200",
            {
                "operationRef": "#/paths/~1projects~1user~1{user_id}/post",
                "parameters": {"path.user_id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
    ]


DOMAIN_TYPES = ["master", "slave"]


@pytest.mark.parametrize(
    ("record_types", "copied"),
    [
        (["A", "AAAA", "CNAME"], False),
        (["master", "CNAME"], False),
        (DOMAIN_TYPES, True),
        (["master", "slave", "CNAME"], True),
    ],
    ids=["disjoint", "partial-overlap", "equal", "accepts-every-value"],
)
@pytest.mark.parametrize(
    "declare",
    [
        lambda schema, name: schema,
        lambda schema, name: component_ref(name),
        lambda schema, name: {"allOf": [schema]},
        lambda schema, name: {"allOf": [component_ref(name)]},
    ],
    ids=["inline", "reference", "all-of", "all-of-reference"],
)
@pytest.mark.parametrize(
    ("producer", "producer_ref", "item"),
    [
        (
            lambda domain: operation(
                "get", "/domains/{domain_name}", "200", domain, parameters=[path_param("domain_name")]
            ),
            "#/paths/~1domains~1{domain_name}/get",
            "",
        ),
        (
            lambda domain: operation("get", "/domains", "200", {"type": "array", "items": domain}),
            "#/paths/~1domains/get",
            "/*",
        ),
    ],
    ids=["item", "list"],
)
def test_field_copied_from_addressed_resource_only_with_values_the_body_accepts(
    ctx, record_types, copied, declare, producer, producer_ref, item
):
    # `POST /domains/{domain_name}/records {type}` must not send a domain `type` the record type enum rejects.
    domain_type = {"type": "string", "enum": DOMAIN_TYPES}
    record_type = {"type": "string", "enum": record_types}
    domain = {"type": "object", "properties": {"name": {"type": "string"}, "type": declare(domain_type, "DomainType")}}
    record = {"type": "object", "properties": {"type": declare(record_type, "RecordType")}, "required": ["type"]}
    paths = {
        **producer(domain),
        **operation_with_body(
            "post", "/domains/{domain_name}/records", "201", record, parameters=[path_param("domain_name")]
        ),
    }

    _, graph = analyze_dependencies(
        ctx, paths, components={"schemas": {"DomainType": domain_type, "RecordType": record_type}}
    )

    link = {
        "operationRef": "#/paths/~1domains~1{domain_name}~1records/post",
        "parameters": {"path.domain_name": f"$response.body#{item}/name"},
        "x-schemathesis": {"is_inferred": True},
    }
    if copied:
        link["requestBody"] = {"type": f"$response.body#{item}/type"}
        link["x-schemathesis"]["merge_body"] = True
    assert inferred_links(graph) == [[producer_ref, "200", link]]


def injected_links(schema):
    schema.as_state_machine()
    links = {}
    for path, item in schema.raw_schema["paths"].items():
        for method, definition in item.items():
            for status, response_definition in definition["responses"].items():
                if "links" in response_definition:
                    links[f"{method.upper()} {path} {status}"] = {
                        name: {key: value for key, value in link.items() if key != "x-schemathesis"}
                        for name, link in response_definition["links"].items()
                    }
    return links


ITEM_WITH_ID = {"type": "object", "properties": {"id": {"type": "string"}}}
USER_WITH_NAME = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
STRING_IDS = {"type": "array", "items": {"type": "string"}}
GET_USER = operation("get", "/users/{id}", "200", parameters=[path_param("id")])
TAG_ARRAY = {"type": "array", "items": component_ref("Tag")}
TAG = {"schemas": {"Tag": {"type": "object", "properties": {"label": {"type": "string"}}}}}


def module_disambiguation(resource_item):
    paths = {
        "/addressbook/key_date_resources": {
            "get": json_response("200", {"type": "array", "items": component_ref("KeyDateResource")})
        },
        "/bookings/resources": {"get": json_response("200", {"type": "array", "items": component_ref("ResourceItem")})},
        **operation(
            "get", "/bookings/resources/{id}", "200", component_ref("ResourceItem"), parameters=[path_param("id")]
        ),
    }
    components = {
        "schemas": {
            "KeyDateResource": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                "required": ["id"],
            },
            "ResourceItem": resource_item,
        }
    }
    return paths, components


LINK_INFERENCE_CASES = [
    (
        "primitive-array-at-root-path",
        {
            "/": {"get": json_response("200", STRING_IDS)},
            **operation("get", "/{id}", "200", parameters=[path_param("id")]),
        },
        None,
        {},
    ),
    (
        "object-array-at-root-path",
        {
            "/": {"get": json_response("200", {"type": "array", "items": ITEM_WITH_ID})},
            **operation("get", "/{id}", "200", parameters=[path_param("id")]),
        },
        None,
        {},
    ),
    (
        "primitive-array-after-object-producer",
        {"/users": {"post": json_response("201", USER_WITH_NAME), "get": json_response("200", STRING_IDS)}, **GET_USER},
        None,
        {
            "POST /users 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            },
            "GET /users 200": {
                "GetUser": {"operationRef": "#/paths/~1users~1{id}/get", "parameters": {"path.id": "$response.body#/*"}}
            },
        },
    ),
    (
        "primitive-array-after-boolean-producer",
        {"/users": {"post": json_response("201", True), "get": json_response("200", STRING_IDS)}, **GET_USER},
        None,
        {
            "POST /users 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            },
            "GET /users 200": {
                "GetUser": {"operationRef": "#/paths/~1users~1{id}/get", "parameters": {"path.id": "$response.body#/*"}}
            },
        },
    ),
    (
        "boolean-producer-after-primitive-array",
        {"/users": {"get": json_response("200", STRING_IDS), "post": json_response("201", True)}, **GET_USER},
        None,
        {
            "GET /users 200": {
                "GetUser": {"operationRef": "#/paths/~1users~1{id}/get", "parameters": {"path.id": "$response.body#/*"}}
            },
            "POST /users 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            },
        },
    ),
    (
        "primitive-create-after-object-list",
        {
            "/users": {
                "get": json_response("200", {"type": "array", "items": USER_WITH_NAME}),
                "post": json_response("201", {"type": "string"}),
            },
            **GET_USER,
        },
        None,
        {
            "GET /users 200": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/*/id"},
                }
            },
            "POST /users 201": {
                "GetUser": {"operationRef": "#/paths/~1users~1{id}/get", "parameters": {"path.id": "$response.body#"}}
            },
        },
    ),
    (
        "map-by-id-after-object-producer",
        {
            "/teams": {"post": json_response("201", USER_WITH_NAME)},
            "/teams/statuses": {
                "get": json_response("200", {"type": "object", "additionalProperties": {"type": "object"}})
            },
            **operation("get", "/teams/{id}", "200", parameters=[path_param("id")]),
        },
        None,
        {
            "POST /teams 201": {
                "GetTeam": {
                    "operationRef": "#/paths/~1teams~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            },
            "GET /teams/statuses 200": {
                "GetTeam": {
                    "operationRef": "#/paths/~1teams~1{id}/get",
                    "parameters": {"path.id": "$response.body#/*/id"},
                }
            },
        },
    ),
    (
        "envelope-inside-sub-resource",
        {
            "/orders": {"post": json_response("201", component_ref("Order"))},
            **operation("get", "/orders/{id}", "200", parameters=[path_param("id")]),
            **operation("get", "/items/{id}", "200", parameters=[path_param("id")]),
        },
        {
            "schemas": {
                "Order": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "page": component_ref("ItemPage")},
                },
                "ItemPage": {
                    "type": "object",
                    "properties": {
                        "data": {"type": "array", "items": component_ref("Item")},
                        "total": {"type": "integer"},
                    },
                },
                "Item": ITEM_WITH_ID,
            }
        },
        {
            "POST /orders 201": {
                "GetOrder": {
                    "operationRef": "#/paths/~1orders~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                },
                "GetItem": {
                    "operationRef": "#/paths/~1items~1{id}/get",
                    "parameters": {"path.id": "$response.body#/page/data/*/id"},
                },
            }
        },
    ),
    (
        "array-body-at-root-path",
        operation_with_body(
            "post",
            "/",
            "201",
            {"type": "array", "items": {"type": "object", "properties": {"x": {"type": "string"}}}},
            ITEM_WITH_ID,
        )
        | operation("get", "/{id}", "200", parameters=[path_param("id")]),
        None,
        {},
    ),
    (
        "update-body-field-type-mismatch",
        {
            "/users": {"post": json_response("201", USER_WITH_NAME)},
            "/users/{id}": {
                "get": json_response("200", USER_WITH_NAME) | {"parameters": [path_param("id")]},
                **operation_with_body(
                    "patch",
                    "/users/{id}",
                    "200",
                    {"type": "object", "properties": {"name": {"type": "integer"}}, "required": ["name"]},
                    USER_WITH_NAME,
                    parameters=[path_param("id")],
                )["/users/{id}"],
            },
        },
        None,
        {
            "POST /users 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                },
                "PatchUser": {
                    "operationRef": "#/paths/~1users~1{id}/patch",
                    "parameters": {"path.id": "$response.body#/id"},
                },
            },
            "GET /users/{id} 200": {
                "PatchUser": {
                    "operationRef": "#/paths/~1users~1{id}/patch",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            },
            "PATCH /users/{id} 200": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            },
        },
    ),
    (
        "all-of-repeats-required",
        {
            "/users": {
                "post": json_response(
                    "201",
                    {
                        "allOf": [
                            {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
                            {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["id", "name"]},
                        ]
                    },
                )
            },
            **GET_USER,
        },
        None,
        {
            "POST /users 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            }
        },
    ),
    (
        "envelope-with-untyped-items",
        {
            "/users": {
                "get": json_response(
                    "200",
                    {
                        "type": "object",
                        "properties": {"data": {"type": "array", "items": True}, "total": {"type": "integer"}},
                    },
                )
            },
            **GET_USER,
        },
        None,
        {},
    ),
    (
        "envelope-at-root-path",
        {
            "/": {
                "get": json_response(
                    "200",
                    {
                        "type": "object",
                        "properties": {
                            "things": {"type": "array", "items": ITEM_WITH_ID},
                            "a": {"type": "string"},
                            "b": {"type": "string"},
                        },
                    },
                )
            },
            **operation("get", "/{id}", "200", parameters=[path_param("id")]),
        },
        None,
        {},
    ),
    (
        "collection-named-array-beside-unrelated-fields",
        {
            "/users": {
                "get": json_response(
                    "200",
                    {
                        "type": "object",
                        "properties": {
                            "users": {"type": "array", "items": ITEM_WITH_ID},
                            "a": {"type": "string"},
                            "b": {"type": "string"},
                        },
                    },
                )
            },
            **GET_USER,
        },
        None,
        {},
    ),
    (
        "snake-and-camel-foreign-keys-to-one-resource",
        {
            "/orders": {
                "post": json_response(
                    "201",
                    {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "user_id": {"type": "string"},
                            "userId": {"type": "string"},
                        },
                    },
                )
            },
            "/users": {"post": json_response("201", USER_WITH_NAME)},
            **GET_USER,
        },
        None,
        {
            "POST /orders 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/userId"},
                }
            },
            "POST /users 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            },
        },
    ),
    (
        "foreign-key-to-three-readers",
        {
            "/orders": {
                "post": json_response(
                    "201", {"type": "object", "properties": {"id": {"type": "string"}, "user_id": {"type": "string"}}}
                )
            },
            "/users": {"post": json_response("201", USER_WITH_NAME)},
            **GET_USER,
            **operation("get", "/admin/users/{id}", "200", parameters=[path_param("id")]),
            **operation("get", "/v2/people/users/{id}", "200", parameters=[path_param("id")]),
        },
        None,
        {
            "POST /orders 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/user_id"},
                },
                "GetUser2": {
                    "operationRef": "#/paths/~1admin~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/user_id"},
                },
                "GetUser3": {
                    "operationRef": "#/paths/~1v2~1people~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/user_id"},
                },
            },
            "POST /users 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            },
        },
    ),
    (
        "nested-foreign-key-beside-untyped-array",
        {
            "/orders": {
                "post": json_response(
                    "201",
                    {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "lines": {"type": "array", "items": True},
                            "ship": {"type": "object", "properties": {"warehouse_id": {"type": "string"}}},
                        },
                    },
                )
            },
            "/warehouses": {"post": json_response("201", ITEM_WITH_ID)},
            **operation("get", "/warehouses/{id}", "200", parameters=[path_param("id")]),
        },
        None,
        {
            "POST /orders 201": {
                "GetWarehouse": {
                    "operationRef": "#/paths/~1warehouses~1{id}/get",
                    "parameters": {"path.id": "$response.body#/ship/warehouse_id"},
                }
            },
            "POST /warehouses 201": {
                "GetWarehouse": {
                    "operationRef": "#/paths/~1warehouses~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            },
        },
    ),
    (
        "camel-foreign-key-with-short-base",
        {
            "/orders": {
                "post": json_response(
                    "201", {"type": "object", "properties": {"id": {"type": "string"}, "abId": {"type": "string"}}}
                )
            },
            **operation("get", "/abs/{id}", "200", parameters=[path_param("id")]),
        },
        None,
        {},
    ),
    (
        "create-takes-array-of-other-resource",
        {**operation_with_body("post", "/users", "201", TAG_ARRAY, USER_WITH_NAME), **GET_USER},
        TAG,
        {
            "POST /users 201": {
                "GetUser": {
                    "operationRef": "#/paths/~1users~1{id}/get",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            }
        },
    ),
    (
        "update-takes-array-of-other-resource",
        {
            "/users": {"post": json_response("201", USER_WITH_NAME)},
            **operation_with_body(
                "patch", "/users/{id}", "200", TAG_ARRAY, USER_WITH_NAME, parameters=[path_param("id")]
            ),
        },
        TAG,
        {
            "POST /users 201": {
                "PatchUser": {
                    "operationRef": "#/paths/~1users~1{id}/patch",
                    "parameters": {"path.id": "$response.body#/id"},
                }
            }
        },
    ),
    (
        "same-module-resource-without-path-field",
        *module_disambiguation(
            {"type": "object", "properties": {"uuid": {"type": "string"}, "title": {"type": "string"}}}
        ),
        {},
    ),
]


@pytest.mark.parametrize(
    ("paths", "components", "expected"),
    [pytest.param(paths, components, expected, id=name) for name, paths, components, expected in LINK_INFERENCE_CASES],
)
def test_inferred_links_for_schema_shapes(ctx, paths, components, expected):
    kwargs = {"components": components} if components is not None else {}
    assert injected_links(ctx.openapi.load_schema(paths, **kwargs)) == expected


def data_envelope(schema_name):
    return {
        "type": "object",
        "properties": {"data": {"type": "array", "items": component_ref(schema_name)}},
        "required": ["data"],
    }


def input_bindings(graph, label):
    return {slot.parameter_name: slot.resource.name for slot in graph.operations[label].inputs}


PARTITION = {
    "type": "object",
    "properties": {"topic_name": {"type": "string"}, "partition_id": {"type": "integer"}},
    "required": ["topic_name", "partition_id"],
}
PARTITION_WITH_OFFSETS = {
    "type": "object",
    "properties": {
        "topic_name": {"type": "string"},
        "partition_id": {"type": "integer"},
        "latest_offset": {"type": "integer"},
    },
    "required": ["topic_name", "partition_id"],
}
BROKER_CONFIG = {
    "type": "object",
    "properties": {"broker_id": {"type": "integer"}, "name": {"type": "string"}, "value": {"type": "string"}},
    "required": ["name"],
}
CONFIG_UPDATE = {
    "requestBody": {
        "content": {"application/json": {"schema": {"type": "object", "properties": {"value": {"type": "string"}}}}}
    }
}


# A sibling response that repeats the item id (`PartitionWithOffsetsData`) must not win over the collection listing it.
@pytest.mark.parametrize("statuses", [("200",), ("200", "206")], ids=["single", "repeated"])
def test_item_path_parameter_binds_to_resource_listed_by_its_collection(ctx, statuses):
    item_parameters = [path_param("topic_name"), path_param("partition_id", "integer")]
    listing = json_response("200", data_envelope("PartitionData"))
    for status in statuses[1:]:
        listing["responses"][status] = listing["responses"]["200"]
    _, graph = analyze_dependencies(
        ctx,
        {
            "/topics/{topic_name}/partitions/{partition_id}/offset": {
                "get": {
                    "parameters": item_parameters,
                    **json_response("200", component_ref("PartitionWithOffsetsData")),
                }
            },
            "/topics/{topic_name}/partitions": {"get": {"parameters": [path_param("topic_name")], **listing}},
            "/topics/{topic_name}/partitions/{partition_id}": {
                "get": {"parameters": item_parameters, **json_response("200", component_ref("PartitionData"))}
            },
        },
        components={"schemas": {"PartitionData": PARTITION, "PartitionWithOffsetsData": PARTITION_WITH_OFFSETS}},
    )
    for label in (
        "GET /topics/{topic_name}/partitions/{partition_id}/offset",
        "GET /topics/{topic_name}/partitions/{partition_id}",
    ):
        assert input_bindings(graph, label)["partition_id"] == "PartitionData", label


# `{name}` alone names nothing; the collection it sits under (`/configs`) says which resource it is.
def test_generic_item_path_parameter_binds_to_resource_listed_by_its_collection(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/brokers/{broker_id}/configs": {
                "get": {
                    "parameters": [path_param("broker_id", "integer")],
                    **json_response("200", data_envelope("BrokerConfigData")),
                }
            },
            "/brokers/{broker_id}/configs/{name}": {
                "parameters": [path_param("broker_id", "integer"), path_param("name")],
                "get": json_response("200", component_ref("BrokerConfigData")),
                "put": {**CONFIG_UPDATE, **response("204")},
            },
        },
        components={"schemas": {"BrokerConfigData": BROKER_CONFIG}},
    )
    for label in ("GET /brokers/{broker_id}/configs/{name}", "PUT /brokers/{broker_id}/configs/{name}"):
        assert input_bindings(graph, label)["name"] == "BrokerConfigData", label


# Nothing produces `{name}`, so the collection listing it is its only source.
def test_item_path_parameter_without_producers_binds_to_resource_listed_by_its_collection(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/brokers/{broker_id}/configs": {
                "get": {
                    "parameters": [path_param("broker_id", "integer")],
                    **json_response("200", data_envelope("BrokerConfigData")),
                }
            },
            "/brokers/{broker_id}/configs/{name}": {
                "get": {
                    "parameters": [path_param("broker_id", "integer"), path_param("name")],
                    **json_response("200", component_ref("BrokerConfigData")),
                }
            },
        },
        components={"schemas": {"BrokerConfigData": BROKER_CONFIG}},
    )
    assert input_bindings(graph, "GET /brokers/{broker_id}/configs/{name}")["name"] == "BrokerConfigData"


# `POST /configs/{name}` creates the config, so it keeps feeding the read next to the listing.
def test_item_path_parameter_bound_to_collection_keeps_path_keyed_creator(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/configs": {"get": json_response("200", data_envelope("BrokerConfigData"))},
            "/configs/{name}": {
                "parameters": [path_param("name")],
                "get": json_response("200", component_ref("BrokerConfigData")),
                "post": {**CONFIG_UPDATE, **response("201")},
            },
        },
        components={"schemas": {"BrokerConfigData": BROKER_CONFIG}},
    )
    assert [link for link in inferred_links(graph) if link[2]["operationRef"] == "#/paths/~1configs~1{name}/get"] == [
        [
            "#/paths/~1configs/get",
            "200",
            {
                "operationRef": "#/paths/~1configs~1{name}/get",
                "parameters": {"path.name": "$response.body#/data/*/name"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
        [
            "#/paths/~1configs~1{name}/post",
            "201",
            {
                "operationRef": "#/paths/~1configs~1{name}/get",
                "parameters": {"path.name": "$request.path.name"},
                "x-schemathesis": {"is_inferred": True},
            },
        ],
    ]


# The create operation already provides the id; the listing must not take it over.
def test_item_path_parameter_keeps_binding_to_creating_operation(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/workflows/{workflowName}/jobs": {
                "get": {
                    "parameters": [path_param("workflowName")],
                    **json_response("200", data_envelope("JobSummary")),
                },
                "post": {
                    "parameters": [path_param("workflowName")],
                    **json_response("200", component_ref("StartMatchingJob")),
                },
            },
            "/workflows/{workflowName}/jobs/{jobId}": {
                "get": {"parameters": [path_param("workflowName"), path_param("jobId")], **response("200")}
            },
        },
        components={
            "schemas": {
                "JobSummary": {
                    "type": "object",
                    "properties": {"jobId": {"type": "string"}, "status": {"type": "string"}},
                    "required": ["jobId"],
                },
                "StartMatchingJob": {
                    "type": "object",
                    "properties": {"jobId": {"type": "string"}},
                    "required": ["jobId"],
                },
            }
        },
    )
    assert input_bindings(graph, "GET /workflows/{workflowName}/jobs/{jobId}")["jobId"] == "StartMatchingJob"


# A shape every collection lists (`{id, uri}`) says nothing about which collection an id belongs to.
def test_item_path_parameter_not_bound_to_resource_other_collections_list(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/groups": {"get": json_response("200", data_envelope("EntityUri"))},
            "/domains": {"get": json_response("200", data_envelope("EntityUri"))},
            "/groups/{id}/summary": {
                "get": {"parameters": [path_param("id")], **json_response("200", component_ref("Group"))}
            },
            "/groups/{id}/aggregated/list": {"get": {"parameters": [path_param("id")], **response("200")}},
        },
        components={
            "schemas": {
                "EntityUri": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "uri": {"type": "string"}},
                    "required": ["id"],
                },
                "Group": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                    "required": ["id"],
                },
            }
        },
    )
    assert input_bindings(graph, "GET /groups/{id}/aggregated/list")["id"] == "Group"


# `Geoblock.stream_target_id` already feeds `{id}`, so the placeholder keeps its binding.
def test_item_path_parameter_keeps_placeholder_fed_by_id_fields(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/stream_targets": {"get": json_response("200", data_envelope("index_stream_target"))},
            "/geoblocks": {"get": json_response("200", data_envelope("Geoblock"))},
            "/stream_targets/{id}": {
                "get": {"parameters": [path_param("id")], **json_response("200", component_ref("StreamTarget"))}
            },
            "/stream_targets/{id}/metrics": {"get": {"parameters": [path_param("id")], **response("200")}},
        },
        components={
            "schemas": {
                "index_stream_target": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                    "required": ["id"],
                },
                "StreamTarget": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "region": {"type": "string"}},
                    "required": ["id"],
                },
                "Geoblock": {
                    "type": "object",
                    "properties": {"stream_target_id": {"type": "string"}, "countries": {"type": "string"}},
                    "required": ["stream_target_id"],
                },
            }
        },
    )
    for label in ("GET /stream_targets/{id}", "GET /stream_targets/{id}/metrics"):
        assert input_bindings(graph, label)["id"] == "StreamTarget", label


CALL_ID_FROM_CREATED_CALL = [
    [
        "#/paths/~1calls/post",
        "201",
        {
            "operationRef": "#/paths/~1calls~1{call_id}~1accept/post",
            "x-schemathesis": {"is_inferred": True},
            "parameters": {"path.call_id": "$response.body#"},
        },
    ]
]


# A string body in a media type such as SDP or HTML is a document, not the created id.
@pytest.mark.parametrize(
    ("media_type", "expected"),
    [
        ("application/json", CALL_ID_FROM_CREATED_CALL),
        ("application/vnd.api+json; charset=utf-8", CALL_ID_FROM_CREATED_CALL),
        ("text/plain", CALL_ID_FROM_CREATED_CALL),
        ("*/*", CALL_ID_FROM_CREATED_CALL),
        ("application/sdp", []),
        ("text/html", []),
        ("json", []),
    ],
    ids=["json", "json-suffix", "plain-text", "any", "sdp", "html", "malformed"],
)
def test_created_id_from_primitive_body_needs_identifier_media_type(ctx, media_type, expected):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/calls": {"post": response("201", {"type": "string"}, media_type)},
            "/calls/{call_id}/accept": {"post": {"parameters": [path_param("call_id")], **response("200")}},
        },
    )
    assert inferred_links(graph) == expected


@pytest.mark.parametrize(
    ("operation_produces", "global_produces", "expected"),
    [
        (["text/html"], None, []),
        (None, ["text/html"], []),
        (["application/json"], None, CALL_ID_FROM_CREATED_CALL),
        (["text/html", "application/json"], None, CALL_ID_FROM_CREATED_CALL),
        (["application/json"], ["text/html"], CALL_ID_FROM_CREATED_CALL),
        (None, None, CALL_ID_FROM_CREATED_CALL),
        ([None], None, CALL_ID_FROM_CREATED_CALL),
        (5, None, CALL_ID_FROM_CREATED_CALL),
    ],
    ids=[
        "operation-html",
        "global-html",
        "json",
        "html-or-json",
        "operation-overrides-global",
        "no-produces",
        "malformed-item",
        "malformed-scalar",
    ],
)
def test_created_id_from_primitive_body_in_swagger_2(ctx, operation_produces, global_produces, expected):
    create = {"responses": {"201": {"description": "Created", "schema": {"type": "string"}}}}
    if operation_produces is not None:
        create["produces"] = operation_produces
    extra = {} if global_produces is None else {"produces": global_produces}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/calls": {"post": create},
            "/calls/{call_id}/accept": {
                "post": {
                    "parameters": [{"name": "call_id", "in": "path", "required": True, "type": "string"}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
        version="2.0",
        **extra,
    )
    assert inferred_links(graph) == expected


# Spring-style envelopes wrap a created id next to status fields: `{time, httpStatus, isSuccess, response: "<id>"}`.
def test_created_id_inside_status_envelope_links_to_item_operations(ctx):
    envelope = {
        "type": "object",
        "properties": {
            "time": {"type": "string", "format": "date-time"},
            "httpStatus": {"type": "string"},
            "isSuccess": {"type": "boolean"},
            "response": {"type": "string"},
        },
    }
    _, graph = analyze_dependencies(
        ctx,
        {
            "/airports": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"name": {"type": "string"}}}, required=None
                    ),
                    "responses": {"200": ctx.openapi.response(envelope, media_type="*/*")},
                }
            },
            "/airports/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    )
    links = {
        (response_links.producer_operation_ref, link.to_openapi()["operationRef"]): link.to_openapi()["parameters"]
        for response_links in graph.iter_links()
        for link in response_links.links.values()
    }
    assert links.get(("#/paths/~1airports/post", "#/paths/~1airports~1{id}/get")) == {
        "path.id": "$response.body#/response"
    }


def test_created_id_inside_status_envelope_without_resource_path_is_ignored(ctx):
    schema, _ = analyze_dependencies(
        ctx,
        {
            "/": {
                "post": {
                    "responses": {
                        "201": ctx.openapi.response(
                            {
                                "type": "object",
                                "properties": {
                                    "httpStatus": {"type": "integer"},
                                    "response": {"type": "string"},
                                },
                            },
                            description="Created",
                        )
                    }
                }
            }
        },
    )
    assert schema.analysis.resource_descriptors == ()


# The item operation names its resource after its own response schema (`AirportResponse`), not the path.
def test_created_id_links_to_item_operation_returning_named_schema(ctx):
    def envelope(inner):
        return {
            "type": "object",
            "properties": {"httpStatus": {"type": "string"}, "isSuccess": {"type": "boolean"}, "response": inner},
        }

    _, graph = analyze_dependencies(
        ctx,
        {
            "/airports": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"name": {"type": "string"}}}, required=None
                    ),
                    "responses": {"200": ctx.openapi.response(envelope({"type": "string"}), media_type="*/*")},
                }
            },
            "/airports/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {
                        "200": ctx.openapi.response(
                            envelope({"$ref": "#/components/schemas/AirportResponse"}), media_type="*/*"
                        )
                    },
                }
            },
        },
        components={
            "schemas": {
                "AirportResponse": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                }
            }
        },
    )
    links = {
        (response_links.producer_operation_ref, link.to_openapi()["operationRef"]): link.to_openapi()["parameters"]
        for response_links in graph.iter_links()
        for link in response_links.links.values()
    }
    assert links.get(("#/paths/~1airports/post", "#/paths/~1airports~1{id}/get")) == {
        "path.id": "$response.body#/response"
    }


# `fromAirportId` in a request is the `id` of what responses return under `fromAirport`.
def test_prefixed_id_field_binds_to_resource_returned_under_its_name(ctx):
    airport_reference = {"$ref": "#/components/schemas/AirportResponse"}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/flights": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "fromAirportId": {"type": "string"},
                                "toAirportId": {"type": "string"},
                            },
                        },
                        required=None,
                    ),
                    "responses": {"201": {"description": "Created"}},
                }
            },
            "/flights/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": ctx.openapi.response({"$ref": "#/components/schemas/FlightResponse"})},
                }
            },
        },
        components={
            "schemas": {
                "AirportResponse": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                },
                "FlightResponse": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "fromAirport": airport_reference,
                        "toAirport": airport_reference,
                    },
                },
            }
        },
    )
    bindings = {
        slot.parameter_name: (slot.resource.name, slot.resource_field)
        for slot in graph.operations["POST /flights"].inputs
    }
    assert bindings == {"fromAirportId": ("AirportResponse", "id"), "toAirportId": ("AirportResponse", "id")}


# A created id fills only the identifier; other fields of the same resource must not receive it.
def test_created_id_fills_only_the_identifier(ctx):
    envelope = {"type": "object", "properties": {"httpStatus": {"type": "string"}, "response": {"type": "string"}}}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/airports": {"post": {"responses": {"200": ctx.openapi.response(envelope, media_type="*/*")}}},
            "/airports/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": ctx.openapi.response({"$ref": "#/components/schemas/AirportResponse"})},
                },
                "put": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "required": ["name"],
                            "properties": {"name": {"type": "string"}},
                        },
                        required=None,
                    ),
                    "responses": {"200": {"description": "OK"}},
                },
            },
        },
        components={
            "schemas": {
                "AirportResponse": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                }
            }
        },
    )
    links = {
        link.to_openapi()["operationRef"]: link.to_openapi()
        for response_links in graph.iter_links()
        if response_links.producer_operation_ref == "#/paths/~1airports/post"
        for link in response_links.links.values()
    }
    put = links["#/paths/~1airports~1{id}/put"]
    assert (put["parameters"], put.get("requestBody")) == ({"path.id": "$response.body#/response"}, None)


# One generic `{id, _href}` schema behind every association says nothing about which entity an id names.
def test_prefixed_id_field_ignores_generic_association_schema(ctx):
    association = {"$ref": "#/components/schemas/EmbeddedResource"}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/accounts": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"company_stage_id": {"type": "integer"}}}, required=None
                    ),
                    "responses": {"201": {"description": "Created"}},
                }
            },
            "/cadences/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "responses": {
                        "200": ctx.openapi.response(
                            {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "integer"},
                                    "company_stage": association,
                                    "owner": association,
                                },
                            }
                        )
                    },
                }
            },
        },
        components={
            "schemas": {
                "EmbeddedResource": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}, "_href": {"type": "string"}},
                }
            }
        },
    )
    assert [(slot.resource.name, slot.resource_field) for slot in graph.operations["POST /accounts"].inputs] == [
        ("CompanyStage", "company_stage_id")
    ]


# An update returns `{result: "..."}` with a status message, not the id of anything it created.
def test_update_result_message_is_not_an_identifier(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/strategies/{strategyid}": {
                "put": {
                    "parameters": [ctx.openapi.parameter("path", "strategyid", {"type": "string"})],
                    "responses": {
                        "200": ctx.openapi.response({"type": "object", "properties": {"result": {"type": "string"}}})
                    },
                }
            },
            "/strategies/{strategyid}/signals": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "strategyid", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    )
    assert [
        link.to_openapi()["parameters"]
        for response_links in graph.iter_links()
        if response_links.producer_operation_ref == "#/paths/~1strategies~1{strategyid}/put"
        for link in response_links.links.values()
    ] == [{"path.strategyid": "$request.path.strategyid"}]


# Created ids keep feeding operations that name the resource after the path, next to the item operations.
def test_created_id_links_to_both_item_and_path_named_consumers(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/entity": {
                "get": {"responses": {"200": ctx.openapi.response({"$ref": "#/components/schemas/EntityResponse"})}},
                "post": {"responses": {"200": ctx.openapi.response({"type": "string"})}},
                "put": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "required": ["id"],
                            "properties": {"id": {"type": "string"}},
                        },
                        required=None,
                    ),
                    "responses": {"200": {"description": "OK"}},
                },
            },
            "/entity/{id}": {
                "delete": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"204": {"description": "Deleted"}},
                }
            },
        },
        components={
            "schemas": {
                "EntityResponse": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                }
            }
        },
    )
    assert {
        link.to_openapi()["operationRef"]: (link.to_openapi().get("parameters"), link.to_openapi().get("requestBody"))
        for response_links in graph.iter_links()
        if response_links.producer_operation_ref == "#/paths/~1entity/post"
        for link in response_links.links.values()
    } == {
        "#/paths/~1entity/put": (None, {"id": "$response.body#"}),
        "#/paths/~1entity~1{id}/delete": ({"path.id": "$response.body#"}, None),
    }


def test_link_body_keeps_object_under_non_ascii_digit_property(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation(
                "post",
                "/locations",
                "201",
                {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
            ),
            **operation_with_body(
                "post",
                "/foo",
                "200",
                {
                    "type": "object",
                    "required": ["²"],
                    "properties": {
                        "²": {
                            "type": "object",
                            "required": ["location_id"],
                            "properties": {"location_id": {"type": "integer"}},
                        }
                    },
                },
            ),
        },
    )
    assert [link[2].get("requestBody") for link in inferred_links(graph)] == [
        {"²": {"location_id": "$response.body#/id"}}
    ]


NUMERIC_ID_AND_STRING_UUID = {"id": {"type": "number"}, "uuid": {"type": "string"}, "slug": {"type": "integer"}}


@pytest.mark.parametrize(
    ["parameter", "parameter_schema", "properties", "field"],
    [
        ("vehicleId", {"type": "string", "format": "uuid"}, NUMERIC_ID_AND_STRING_UUID, "uuid"),
        ("vehicleId", {"type": "string"}, NUMERIC_ID_AND_STRING_UUID, "uuid"),
        ("vehicleId", {"type": "integer"}, NUMERIC_ID_AND_STRING_UUID, "id"),
        ("vehicleId", {"type": "string"}, {"id": {"type": "number"}, "vin": {"type": "string"}}, "id"),
        ("vehicleSlug", {"type": "string"}, NUMERIC_ID_AND_STRING_UUID, "slug"),
        ("vehicleUuid", {"type": "string"}, {"id": {"type": "string"}, "uuid": {"type": "string"}}, "uuid"),
        ("vehicleId", {"type": "string", "pattern": "^[0-9]+$"}, NUMERIC_ID_AND_STRING_UUID, "id"),
        ("vehicleId", {"type": "string", "format": "int64"}, NUMERIC_ID_AND_STRING_UUID, "id"),
        ("id", {"type": "string"}, NUMERIC_ID_AND_STRING_UUID, "id"),
    ],
    ids=[
        "uuid-string",
        "string",
        "integer",
        "no-string-identifier",
        "not-an-identifier",
        "compatible-match",
        "digit-pattern",
        "int64-format",
        "exact-name",
    ],
)
def test_path_param_binds_to_identifier_field_of_matching_type(ctx, parameter, parameter_schema, properties, field):
    vehicle = {"type": "object", "properties": properties}
    paths = {
        **operation("get", "/vehicles", "200", {"type": "array", "items": vehicle}, operation_id="listVehicles"),
        **operation(
            "get",
            f"/vehicles/{{{parameter}}}/location",
            "200",
            {"type": "object", "properties": {"latitude": {"type": "string"}}},
            [ctx.openapi.parameter("path", parameter, parameter_schema)],
            "getVehicleLocation",
        ),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == [
        [
            "#/paths/~1vehicles/get",
            "200",
            {
                "operationRef": f"#/paths/~1vehicles~1{{{parameter}}}~1location/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {f"path.{parameter}": f"$response.body#/*/{field}"},
            },
        ]
    ]


STATUS_RANK = {"type": "object", "properties": {"rank": {"type": "integer"}}}
STATUS_WITH_ID = {"type": "object", "properties": {"id": {"type": "string"}, "rank": {"type": "integer"}}}
TEAMS_TO_TEAM = [
    "#/paths/~1teams/get",
    "200",
    {
        "operationRef": "#/paths/~1teams~1{team_id}/get",
        "parameters": {"path.team_id": "$response.body#/*/id"},
        "x-schemathesis": {"is_inferred": True},
    },
]
STATUSES_TO_TEAM = [
    "#/paths/~1events~1{event_id}~1teams~1statuses/get",
    "200",
    {
        "operationRef": "#/paths/~1teams~1{team_id}/get",
        "parameters": {"path.team_id": "$response.body#/*/id"},
        "x-schemathesis": {"is_inferred": True},
    },
]


@pytest.mark.parametrize(
    ("status", "expected"),
    [(STATUS_RANK, [TEAMS_TO_TEAM]), (STATUS_WITH_ID, [TEAMS_TO_TEAM, STATUSES_TO_TEAM])],
    ids=["without-key", "with-key"],
)
@pytest.mark.parametrize(
    ("wrap", "extra_schemas"),
    [
        (lambda status: status, lambda status: {}),
        (lambda status: component_ref("Status"), lambda status: {"Status": status}),
    ],
    ids=["inline", "reference"],
)
def test_map_values_provide_only_the_fields_they_declare(ctx, status, expected, wrap, extra_schemas):
    # Statuses are keyed by team id; a status points at its team only when it declares `id` itself.
    team = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
    paths = {
        **operation("get", "/teams", "200", {"type": "array", "items": component_ref("Team")}),
        **operation(
            "get",
            "/events/{event_id}/teams/statuses",
            "200",
            {"type": "object", "additionalProperties": wrap(status)},
            [path_param("event_id")],
        ),
        **operation("get", "/teams/{team_id}", "200", component_ref("Team"), [path_param("team_id")]),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Team": team, **extra_schemas(status)}})

    assert inferred_links(graph) == expected


ORDER = {"type": "object", "properties": {"id": {"type": "integer"}, "total": {"type": "number"}}}
CUSTOMER = {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}


@pytest.mark.parametrize(
    ("paginated", "pointer"),
    [(False, "/*/id"), (True, "/results/*/id")],
    ids=["plain", "paginated"],
)
def test_primary_key_path_param_links_its_own_listing_to_read(ctx, paginated, pointer):
    # `{order_pk}` names orders, so the customers listing next to it must not fill it.
    def listing(name):
        items = {"type": "array", "items": component_ref(name)}
        return (
            {"type": "object", "properties": {"count": {"type": "integer"}, "results": items}} if paginated else items
        )

    paths = {
        **operation("get", "/stores/{store_id}/orders", "200", listing("Order"), [path_param("store_id")]),
        **operation("get", "/stores/{store_id}/customers", "200", listing("Customer"), [path_param("store_id")]),
        **operation(
            "get",
            "/stores/{store_id}/orders/{order_pk}",
            "200",
            component_ref("Order"),
            [path_param("store_id"), path_param("order_pk", "integer")],
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Order": ORDER, "Customer": CUSTOMER}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1stores~1{store_id}~1orders/get",
            "200",
            {
                "operationRef": "#/paths/~1stores~1{store_id}~1orders~1{order_pk}/get",
                "parameters": {
                    "path.order_pk": f"$response.body#{pointer}",
                    "path.store_id": "$request.path.store_id",
                },
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_primary_key_body_field_is_filled_from_its_resource(ctx):
    body = {"type": "object", "properties": {"order_pk": {"type": "integer"}, "note": {"type": "string"}}}
    paths = {
        **operation("post", "/orders", "201", ORDER),
        **operation_with_body("post", "/shipments", "201", body),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Order": ORDER}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/post",
            "201",
            {
                "operationRef": "#/paths/~1shipments/post",
                "requestBody": {"order_pk": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


SEQUENCED_ORDER = {
    "type": "object",
    "properties": {"id": {"type": "integer"}, "seq": {"type": "integer"}, "total": {"type": "number"}},
}


def sequenced_order_paths(parameter, paginated):
    items = {"type": "array", "items": component_ref("Order")}
    listing = {"type": "object", "properties": {"count": {"type": "integer"}, "results": items}} if paginated else items
    return {
        **operation("get", "/stores/{store_id}/orders", "200", listing, [path_param("store_id")]),
        **operation(
            "get",
            f"/stores/{{store_id}}/orders/{{{parameter}}}",
            "200",
            component_ref("Order"),
            [path_param("store_id"), path_param(parameter, "integer")],
        ),
    }


@pytest.mark.parametrize(
    ("paginated", "pointer"), [(False, "/*/seq"), (True, "/results/*/seq")], ids=["plain", "paginated"]
)
def test_path_param_named_after_resource_and_its_field_links_list_to_read(ctx, paginated, pointer):
    _, graph = analyze_dependencies(
        ctx, sequenced_order_paths("order_seq", paginated), components={"schemas": {"Order": SEQUENCED_ORDER}}
    )

    assert inferred_links(graph) == [
        [
            "#/paths/~1stores~1{store_id}~1orders/get",
            "200",
            {
                "operationRef": "#/paths/~1stores~1{store_id}~1orders~1{order_seq}/get",
                "parameters": {
                    "path.order_seq": f"$response.body#{pointer}",
                    "path.store_id": "$request.path.store_id",
                },
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_path_param_named_after_resource_and_an_undeclared_field_is_not_linked(ctx):
    # `Order` has no `ref` field, so nothing in the listing can fill `{order_ref}`.
    _, graph = analyze_dependencies(
        ctx, sequenced_order_paths("order_ref", False), components={"schemas": {"Order": SEQUENCED_ORDER}}
    )

    assert inferred_links(graph) == []


ONE_OF_CHECK = {"oneOf": [component_ref("HttpCheck"), component_ref("TcpCheck")]}
OPEN_ONE_OF_CHECK = {"oneOf": [component_ref("HttpCheck"), {"type": "object"}]}


# Only a response listing fields of its own, or with no branch that may hold any field, rules a field out.
@pytest.mark.parametrize(
    ("items", "unverifiable"),
    [
        (ONE_OF_CHECK, False),
        (component_ref("Check"), False),
        ({"allOf": [component_ref("Check")]}, False),
        ({"allOf": [component_ref("CheckBase"), component_ref("Check")]}, False),
        ({"oneOf": [component_ref("Check"), component_ref("TcpCheck")]}, False),
        ({"oneOf": [{"allOf": [component_ref("Check")]}, component_ref("TcpCheck")]}, False),
        ({**OPEN_ONE_OF_CHECK, "type": "object", "properties": {"name": {"type": "string"}}}, False),
        ({"oneOf": [component_ref("HttpCheck"), False]}, False),
        (OPEN_ONE_OF_CHECK, True),
        (
            {"oneOf": [{**OPEN_ONE_OF_CHECK, "properties": {"name": {"type": "string"}}}, component_ref("TcpCheck")]},
            True,
        ),
        ({"oneOf": [component_ref("HttpCheck"), True]}, True),
        ({"oneOf": [component_ref("HttpCheck"), component_ref("Missing")]}, True),
    ],
    ids=[
        "oneOf",
        "ref-oneOf",
        "allOf-oneOf",
        "allOf-base-oneOf",
        "nested-oneOf",
        "branch-allOf-oneOf",
        "properties-open-branch",
        "false-branch",
        "open-branch",
        "nested-open-branch",
        "true-branch",
        "dangling-branch",
    ],
)
@pytest.mark.parametrize("key", ["id", "checkID"], ids=["undeclared", "declared"])
def test_path_param_named_after_one_of_resource_links_only_a_declared_field(ctx, items, unverifiable, key):
    components = {
        "schemas": {
            "Check": ONE_OF_CHECK,
            "CheckBase": {"type": "object", "properties": {"name": {"type": "string"}}},
            "HttpCheck": {"type": "object", "properties": {key: {"type": "string"}, "url": {"type": "string"}}},
            "TcpCheck": {"type": "object", "properties": {"id": {"type": "string"}, "port": {"type": "integer"}}},
        }
    }
    listing = {"type": "object", "properties": {"checks": {"type": "array", "items": items}}}
    paths = {
        **operation("get", "/checks", "200", listing),
        **operation("delete", "/checks/{checkID}", "204", parameters=[path_param("checkID")]),
    }

    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=components)

    expected = [
        [
            "#/paths/~1checks/get",
            "200",
            {
                "operationRef": "#/paths/~1checks~1{checkID}/delete",
                "parameters": {"path.checkID": "$response.body#/checks/*/checkID"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]
    assert inferred_links(graph) == (expected if key == "checkID" or unverifiable else [])


PROJECT_MEMBER = {"type": "object", "properties": {"key": {"type": "string"}, "role": {"type": "string"}}}


@pytest.mark.parametrize(
    ("parameter", "linked"),
    [("member_key", True), ("project_member_key", True), ("project_key", False), ("ber_key", False)],
    ids=["trailing-word", "full-name", "leading-word", "partial-word"],
)
def test_path_param_field_hint_must_name_the_resource_or_its_last_word(ctx, parameter, linked):
    # `{project_key}` names a project; a member's `key` cannot fill it.
    paths = {
        **operation("get", "/project-members", "200", {"type": "array", "items": component_ref("ProjectMember")}),
        **operation(
            "get", f"/project-members/{{{parameter}}}", "200", component_ref("ProjectMember"), [path_param(parameter)]
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"ProjectMember": PROJECT_MEMBER}})

    expected = [
        [
            "#/paths/~1project-members/get",
            "200",
            {
                "operationRef": f"#/paths/~1project-members~1{{{parameter}}}/get",
                "parameters": {f"path.{parameter}": "$response.body#/*/key"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]
    assert inferred_links(graph) == (expected if linked else [])


ACCOUNT = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}


def account_link(producer, status, target, value):
    return [
        producer,
        status,
        {
            "operationRef": target,
            "parameters": {"path.accountId": value},
            "x-schemathesis": {"is_inferred": True},
        },
    ]


ACCOUNT_LINKS = [
    account_link("#/paths/~1accounts/get", "200", "#/paths/~1accounts~1{accountId}/get", "$response.body#/*/id"),
    account_link("#/paths/~1accounts/get", "200", "#/paths/~1accounts~1{accountId}/put", "$response.body#/*/id"),
    account_link(
        "#/paths/~1accounts~1{accountId}/get", "200", "#/paths/~1accounts~1{accountId}/put", "$response.body#/id"
    ),
]


def account_paths(status):
    return {
        **operation("get", "/accounts", "200", {"type": "array", "items": component_ref("Account")}),
        "/accounts/{accountId}": {
            "parameters": [path_param("accountId")],
            "get": response("200", component_ref("Account")),
            "put": response(status, component_ref("Account")),
        },
    }


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (
            "200",
            [
                *ACCOUNT_LINKS,
                account_link(
                    "#/paths/~1accounts~1{accountId}/put",
                    "200",
                    "#/paths/~1accounts~1{accountId}/get",
                    "$response.body#/id",
                ),
            ],
        ),
        ("204", ACCOUNT_LINKS),
        ("205", ACCOUNT_LINKS),
    ],
)
def test_responses_whose_status_forbids_a_body_do_not_produce_values(ctx, status, expected):
    # The update declares a body anyway; a link reading it from a 204 or 205 would always get nothing.
    _, graph = analyze_dependencies(ctx, account_paths(status), components={"schemas": {"Account": ACCOUNT}})

    assert inferred_links(graph) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (
            "200",
            [
                [
                    "#/paths/~1orders~1{orderId}/put",
                    "200",
                    {
                        "operationRef": "#/paths/~1customers~1{customerId}/get",
                        "parameters": {"path.customerId": "$response.body#/customer_id"},
                        "x-schemathesis": {"is_inferred": True},
                    },
                ]
            ],
        ),
        ("204", []),
        ("205", []),
    ],
)
def test_foreign_keys_in_a_body_the_status_forbids_are_not_followed(ctx, status, expected):
    order = {"type": "object", "properties": {"id": {"type": "string"}, "customer_id": {"type": "string"}}}
    customer = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
    paths = {
        **operation("put", "/orders/{orderId}", status, component_ref("Order"), [path_param("orderId")]),
        **operation("get", "/customers/{customerId}", "200", component_ref("Customer"), [path_param("customerId")]),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Order": order, "Customer": customer}})

    assert inferred_links(graph) == expected


def _listing(name):
    return {"type": "object", "properties": {"items": {"type": "array", "items": component_ref(name)}}}


def _link(target, parameters):
    return {"operationRef": target, "parameters": parameters, "x-schemathesis": {"is_inferred": True}}


def test_parent_key_named_after_collection_takes_listed_identifier(ctx):
    # `{warehouse}` under `/warehouses` names a listed warehouse, which `GET /warehouses` identifies by `name`.
    paths = {
        **operation("get", "/warehouses", "200", _listing("WarehouseItem")),
        **operation("get", "/warehouses/{name}", "200", component_ref("WarehouseItem"), [path_param("name")]),
        **operation("get", "/warehouses/{warehouse}/shelves", "200", _listing("ShelfItem"), [path_param("warehouse")]),
        **operation(
            "get",
            "/warehouses/{warehouse}/shelves/{name}",
            "200",
            component_ref("ShelfItem"),
            [path_param("warehouse"), path_param("name")],
        ),
    }
    named = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
    shelf = {**named, "properties": {**named["properties"], "warehouse": {"type": "string"}}}
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"WarehouseItem": named, "ShelfItem": shelf}})
    warehouses = "#/paths/~1warehouses/get"
    warehouse = "#/paths/~1warehouses~1{name}/get"
    shelves = "#/paths/~1warehouses~1{warehouse}~1shelves/get"
    shelf_item = "#/paths/~1warehouses~1{warehouse}~1shelves~1{name}/get"
    assert inferred_links(graph) == [
        [warehouses, "200", _link(warehouse, {"path.name": "$response.body#/items/*/name"})],
        [warehouses, "200", _link(shelves, {"path.warehouse": "$response.body#/items/*/name"})],
        [warehouses, "200", _link(shelf_item, {"path.warehouse": "$response.body#/items/*/name"})],
        [warehouse, "200", _link(shelves, {"path.warehouse": "$response.body#/name"})],
        [warehouse, "200", _link(shelf_item, {"path.warehouse": "$response.body#/name"})],
        [
            shelves,
            "200",
            _link(
                shelf_item, {"path.name": "$response.body#/items/*/name", "path.warehouse": "$request.path.warehouse"}
            ),
        ],
    ]


def _nested_collection(parameter_type, item):
    return {
        **operation("get", "/warehouses", "200", _listing("WarehouseItem")),
        **operation(
            "get",
            "/warehouses/{warehouse}/shelves",
            "200",
            {"type": "array", "items": {"type": "object"}},
            [{"name": "warehouse", "in": "path", "required": True, "schema": {"type": parameter_type}}],
        ),
    }, {"schemas": {"WarehouseItem": item}}


@pytest.mark.parametrize(
    ("parameter_type", "item", "expected"),
    [
        (
            "string",
            {"type": "object", "properties": {"key": {"type": "string"}, "name": {"type": "string"}}},
            "$response.body#/items/*/key",
        ),
        (
            "integer",
            {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}},
            "$response.body#/items/*/id",
        ),
        (
            "string",
            {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}},
            "$response.body#/items/*/name",
        ),
        # An ARM `id` holds the full resource path; the segment is the `name`
        (
            "string",
            {
                "type": "object",
                "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "type": {"type": "string"}},
            },
            "$response.body#/items/*/name",
        ),
    ],
    ids=[
        "key-over-name",
        "integer-parameter-takes-integer-id",
        "string-parameter-skips-integer-id",
        "arm-name-over-full-path-id",
    ],
)
def test_parent_key_named_after_collection_takes_identifier_of_its_type(ctx, parameter_type, item, expected):
    paths, components = _nested_collection(parameter_type, item)
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1warehouses/get",
            "200",
            _link("#/paths/~1warehouses~1{warehouse}~1shelves/get", {"path.warehouse": expected}),
        ]
    ]


def test_listed_identifier_ignores_same_named_collections_under_other_parents(ctx):
    # `/apis/{api}/comments` and `/domains/{domain}/comments` list different comments.
    comment = {"type": "object", "properties": {"id": {"type": "string"}}}
    listing = {"type": "array", "items": component_ref("ClosableComment")}
    paths = {
        **operation("get", "/apis/{api}/comments", "200", listing, [path_param("api")]),
        **operation("get", "/domains/{domain}/comments", "200", listing, [path_param("domain")]),
        **operation(
            "delete", "/apis/{api}/comments/{comment}", "204", None, [path_param("api"), path_param("comment")]
        ),
    }
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"ClosableComment": comment}})
    assert [link for link in inferred_links(graph) if link[0] == "#/paths/~1domains~1{domain}~1comments/get"] == []


def test_listed_identifier_does_not_forward_a_parent_key_as_a_child_key(ctx):
    # `{name}` of a warehouse is not the `{name}` of a shelf below it, wherever it sits in the path.
    named = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
    paths = {
        **operation("get", "/warehouses", "200", _listing("WarehouseItem")),
        **operation("get", "/warehouses/{name}", "200", component_ref("WarehouseItem"), [path_param("name")]),
        **operation(
            "get",
            "/warehouses/{warehouse}/shelves/{name}/bins",
            "200",
            {"type": "array", "items": {"type": "object"}},
            [path_param("warehouse"), path_param("name")],
        ),
    }
    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"WarehouseItem": named}})
    bins = "#/paths/~1warehouses~1{warehouse}~1shelves~1{name}~1bins/get"
    assert [link[2]["parameters"] for link in inferred_links(graph) if link[2]["operationRef"] == bins] == [
        {"path.warehouse": "$response.body#/items/*/name"},
        {"path.warehouse": "$response.body#/name"},
    ]


def test_generic_key_is_not_forwarded_to_another_collection(ctx):
    # A customer's `{id}` is not the `{id}` of an order, though both paths call it that.
    customer = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
    paths = {
        **operation("get", "/customers/{id}", "200", component_ref("Customer"), [path_param("id")]),
        **operation_with_body(
            "patch",
            "/orders/{id}",
            "200",
            {"type": "object", "properties": {"customer_id": {"type": "string"}}},
            parameters=[path_param("id")],
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Customer": customer}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1customers~1{id}/get",
            "200",
            {
                "operationRef": "#/paths/~1orders~1{id}/patch",
                "requestBody": {"customer_id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


def test_id_is_not_forwarded_where_it_names_another_namespace(ctx):
    # `/suppliers/parts/{id}` takes a supplier's part, which the `{id}` of `/parts/{id}` is not.
    part = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
    paths = {
        **operation("get", "/parts/{id}", "200", component_ref("Part"), [path_param("id")]),
        **operation_with_body(
            "patch",
            "/suppliers/parts/{id}",
            "200",
            {"type": "object", "properties": {"part_id": {"type": "string"}}},
            parameters=[path_param("id")],
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Part": part}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1parts~1{id}/get",
            "200",
            {
                "operationRef": "#/paths/~1suppliers~1parts~1{id}/patch",
                "requestBody": {"part_id": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
            },
        ]
    ]


@pytest.mark.parametrize(
    ["summary", "forwarded"],
    [("Patient", {"path.id": "$request.path.id"}), ("PatientSummary", {})],
    ids=["same-items", "different-items"],
)
def test_generic_key_is_forwarded_between_views_of_the_same_items(ctx, summary, forwarded):
    # `/patients_summary/{id}` takes the `{id}` of `/patients/{id}` only when it returns the same items.
    patient = {"type": "object", "properties": {"id": {"type": "integer"}, "first_name": {"type": "string"}}}
    first_name = ctx.openapi.parameter("query", "first_name", {"type": "string"}, required=None)
    paths = {
        **operation("get", "/patients/{id}", "200", component_ref("Patient"), [path_param("id", "integer")]),
        **operation("post", "/patients_summary", "201", component_ref("Patient")),
        **operation(
            "get",
            "/patients_summary/{id}",
            "200",
            component_ref(summary),
            [path_param("id", "integer"), first_name],
        ),
        **operation("get", "/reports", "200", {"type": "object", "properties": {"data": component_ref("Patient")}}),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Patient": patient, "PatientSummary": patient}})

    assert [link[2]["parameters"] for link in inferred_links(graph) if link[0] == "#/paths/~1patients~1{id}/get"] == [
        {"query.first_name": "$response.body#/first_name", **forwarded}
    ]


@pytest.mark.parametrize(
    ["producer", "consumer", "forwarded"],
    [
        (
            ["teams", "{team}", "invoices", "{id}"],
            ["{owner}", "invoices", "{id}"],
            {"path.id": "$request.path.id"},
        ),
        (
            ["sites", "{site}", "slots", "{slot}", "invoices", "{id}"],
            ["sites", "{site}", "instances", "{instance}", "invoices", "{id}"],
            {"path.site": "$request.path.site"},
        ),
        (["invoices", "{id}"], ["teams", "{team}", "invoices", "{id}"], {}),
    ],
    ids=["unlabeled-parent", "differently-labeled-parent", "extra-parent"],
)
def test_item_key_is_forwarded_under_a_parent_that_may_be_the_same(ctx, producer, consumer, forwarded):
    # A bare `{owner}` may name the team `/teams/{team}` names; `slots/{slot}` and `instances/{instance}` differ.
    invoice = {"type": "object", "properties": {"id": {"type": "string"}, "amount": INTEGER}}
    producer_path = "/" + "/".join(producer)
    consumer_path = "/" + "/".join(consumer)
    paths = {
        **operation(
            "get",
            producer_path,
            "200",
            component_ref("Invoice"),
            [path_param(segment[1:-1]) for segment in producer if segment.startswith("{")],
        ),
        **operation_with_body(
            "put",
            consumer_path,
            "200",
            {"type": "object", "properties": {"amount": INTEGER}, "required": ["amount"]},
            component_ref("Invoice"),
            parameters=[path_param(segment[1:-1]) for segment in consumer if segment.startswith("{")],
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Invoice": invoice}})

    assert [
        (link[2].get("parameters", {}), link[2]["requestBody"])
        for link in inferred_links(graph)
        if link[2]["operationRef"].endswith("/put")
    ] == [(forwarded, {"amount": "$response.body#/amount"})]


def test_generic_key_is_forwarded_within_its_collection(ctx):
    order = {"type": "object", "properties": {"id": {"type": "string"}, "total": {"type": "number"}}}
    paths = {
        **operation("post", "/stores/{name}/orders", "201", component_ref("Order"), [path_param("name")]),
        **operation(
            "get", "/stores/{name}/orders/{order_id}", "200", parameters=[path_param("name"), path_param("order_id")]
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components={"schemas": {"Order": order}})

    assert inferred_links(graph) == [
        [
            "#/paths/~1stores~1{name}~1orders/post",
            "201",
            {
                "operationRef": "#/paths/~1stores~1{name}~1orders~1{order_id}/get",
                "parameters": {"path.order_id": "$response.body#/id", "path.name": "$request.path.name"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_parent_key_named_after_collection_skips_full_path_name(ctx):
    # Next to `displayName`, an AIP `name` holds the full resource path, not the segment the path takes.
    item = {"type": "object", "properties": {"name": {"type": "string"}, "displayName": {"type": "string"}}}
    paths, components = _nested_collection("string", item)
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == []


def test_top_level_array_body_skips_read_only_fields_of_its_items(ctx):
    item = {
        "type": "object",
        "properties": {"product_id": {"type": "string", "readOnly": True}, "product_uuid": {"type": "string"}},
    }
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("get", "/products", "200", {"type": "array", "items": component_ref("Product")}),
            **operation_with_body("post", "/orders", "201", {"type": "array", "items": item}),
        },
        components={
            "schemas": {
                "Product": {"type": "object", "properties": {"id": {"type": "string"}, "uuid": {"type": "string"}}}
            }
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1products/get",
            "200",
            {
                "operationRef": "#/paths/~1orders/post",
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
                "requestBody": [{"product_uuid": "$response.body#/*/uuid"}],
            },
        ]
    ]


@pytest.mark.parametrize(
    "shipping",
    [
        {**nested_object("warehouse_id", {"type": "string"}), "readOnly": True},
        nested_object("warehouse_id", {"type": "string", "readOnly": True}),
    ],
    ids=["read-only-container", "read-only-field"],
)
def test_nested_read_only_body_fk_is_not_linked(ctx, shipping):
    body = {"type": "object", "properties": {"shipping": shipping, "note": {"type": "string"}}}
    paths = {
        **operation("post", "/warehouses", "201", SCHEMA_WITH_ID, operation_id="createWarehouse"),
        **operation_with_body("post", "/orders", "201", body, operation_id="createOrder"),
    }
    _, graph = analyze_dependencies(ctx, paths)
    assert inferred_links(graph) == []


@pytest.mark.parametrize(
    "url",
    [
        {"type": "string", "readOnly": True},
        {"allOf": [component_ref("Url")], "readOnly": True},
        component_ref("ReadOnlyUrl"),
        {"allOf": [component_ref("ReadOnlyUrl")]},
    ],
    ids=["inline", "all-of-wrapped", "reference", "all-of-reference"],
)
def test_read_only_body_field_is_not_linked(ctx, url):
    # Serializers list read-only fields as required, but clients never send them.
    item = {
        "type": "object",
        "properties": {"id": {"type": "integer", "readOnly": True}, "url": url, "name": {"type": "string"}},
        "required": ["id", "url", "name"],
    }
    components = {
        "schemas": {
            "Url": {"type": "string"},
            "ReadOnlyUrl": {"type": "string", "readOnly": True},
            "Store": item,
            "Order": item,
        }
    }
    parameters = [path_param("store_id", "integer")]
    paths = {
        **operation("get", "/stores", "200", {"type": "array", "items": component_ref("Store")}),
        **operation_with_body(
            "post",
            "/stores/{store_id}/orders",
            "201",
            component_ref("Order"),
            component_ref("Order"),
            parameters,
        ),
    }

    _, graph = analyze_dependencies(ctx, paths, components=components)

    assert inferred_links(graph) == [
        [
            "#/paths/~1stores/get",
            "200",
            {
                "operationRef": "#/paths/~1stores~1{store_id}~1orders/post",
                "parameters": {"path.store_id": "$response.body#/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


@pytest.mark.parametrize(
    "unrelated",
    [{}, operation("post", "/events/file", "200", {"type": "object"})],
    ids=["delete-response", "unrelated-same-name-producer"],
)
def test_bare_object_response_does_not_shadow_created_resource(ctx, unrelated):
    # A bare object, even one named after the path, says nothing about what `fileId` identifies.
    components = {
        "schemas": {
            "StoredFile": {
                "type": "object",
                "properties": {"id": {"type": "integer", "readOnly": True}, "label": {"type": "string"}},
            }
        }
    }
    paths = {
        **operation("post", "/files", "200", component_ref("StoredFile")),
        **unrelated,
        **operation("delete", "/files/{fileId}", "200", {"type": "object"}, [path_param("fileId", "integer")]),
    }

    _, graph = analyze_dependencies(ctx, paths, components=components)

    assert inferred_links(graph) == [
        [
            "#/paths/~1files/post",
            "200",
            {
                "operationRef": "#/paths/~1files~1{fileId}/delete",
                "parameters": {"path.fileId": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_polymorphic_listing_keeps_binding_item_parameter(ctx):
    # Variants inherit `id` from a shared base, so it does not tell which variant the item is.
    components = {
        "schemas": {
            "Base": {"type": "object", "properties": {"id": {"type": "string"}}},
            "LanService": {"allOf": [component_ref("Base"), {"properties": {"lan": {"type": "string"}}}]},
            "CloudService": {"allOf": [component_ref("Base"), {"properties": {"cloud": {"type": "string"}}}]},
            "Service": {"oneOf": [component_ref("LanService"), component_ref("CloudService")]},
        }
    }
    paths = {
        "/services": {
            "get": response("200", {"type": "array", "items": component_ref("Service")}),
            "post": response("201", component_ref("Service")),
        },
        **operation("delete", "/services/{id}", "202", component_ref("Service"), [path_param("id")]),
    }

    _, graph = analyze_dependencies(ctx, paths, components=components)

    assert inferred_links(graph) == [
        [
            "#/paths/~1services/get",
            "200",
            {
                "operationRef": "#/paths/~1services~1{id}/delete",
                "parameters": {"path.id": "$response.body#/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def created_order_components(key, other_fields, created, order_key):
    order = {"type": "object", "properties": {key: component_ref("OrderKey"), **other_fields}}
    return {"schemas": {"Order": order, "Created": created, "OrderKey": order_key}}


def created_order_paths(created_status, parameter):
    return {
        **operation("get", f"/orders/{{{parameter}}}", "200", component_ref("Order"), [path_param(parameter)]),
        **operation_with_body("post", "/orders", created_status, component_ref("Order"), component_ref("Created")),
    }


def create_to_item(status, parameter, value):
    return [
        "#/paths/~1orders/post",
        status,
        {
            "operationRef": f"#/paths/~1orders~1{{{parameter}}}/get",
            "x-schemathesis": {"is_inferred": True},
            "parameters": {f"path.{parameter}": value},
        },
    ]


def item_to_create(parameter, request_body):
    return [
        f"#/paths/~1orders~1{{{parameter}}}/get",
        "200",
        {
            "operationRef": "#/paths/~1orders/post",
            "x-schemathesis": {"is_inferred": True, "merge_body": True},
            "requestBody": request_body,
        },
    ]


CREATED_ORDER_SHAPES = [
    pytest.param(
        "id",
        {"order_id": {"type": "string"}},
        "201",
        {"type": "object", "properties": {"data": nested_object("id", {"type": "string"})}},
        "id",
        [item_to_create("id", {"order_id": "$response.body#/order_id"})],
        [
            item_to_create("id", {"id": "$response.body#/id", "order_id": "$response.body#/order_id"}),
            create_to_item("201", "id", "$request.body#/id"),
        ],
        id="enveloped-response",
    ),
    pytest.param(
        "id",
        {"vendor": nested_object("order_id", {"type": "string"})},
        "200",
        {"type": "object", "properties": {"id": {"type": "string"}, "note": {"type": "string"}}},
        "order_id",
        [item_to_create("order_id", {"vendor": {"order_id": "$response.body#/id"}})],
        [
            item_to_create("order_id", {"id": "$response.body#/id", "vendor": {"order_id": "$response.body#/id"}}),
            create_to_item("200", "order_id", "$request.body#/id"),
        ],
        id="nested-field",
    ),
    pytest.param(
        "orderId",
        {"bundle": nested_object("orderIds", {"type": "array", "items": {"type": "string"}})},
        "200",
        {"type": "object", "properties": {"name": {"type": "string"}, "done": {"type": "boolean"}}},
        "orderId",
        [],
        [
            item_to_create("orderId", {"orderId": "$response.body#/orderId"}),
            create_to_item("200", "orderId", "$request.body#/orderId"),
        ],
        id="array-field",
    ),
]


@pytest.mark.parametrize(
    ("key", "other_fields", "created_status", "created", "parameter", "expected", "_"), CREATED_ORDER_SHAPES
)
@pytest.mark.parametrize(
    "order_key",
    [{"type": "string", "readOnly": True}, {"allOf": [{"type": "string"}, {"readOnly": True}]}],
    ids=["inline", "all-of"],
)
def test_server_assigned_key_is_not_replaced_by_another_body_field(
    ctx, key, other_fields, created_status, created, parameter, expected, _, order_key
):
    # The server picks the new order's key, so another body field naming orders does not address it.
    components = created_order_components(key, other_fields, created, order_key)
    _, graph = analyze_dependencies(ctx, created_order_paths(created_status, parameter), components=components)
    assert inferred_links(graph) == expected


@pytest.mark.parametrize(
    ("key", "other_fields", "created_status", "created", "parameter", "_", "expected"), CREATED_ORDER_SHAPES
)
def test_client_chosen_key_addresses_the_created_item(
    ctx, key, other_fields, created_status, created, parameter, _, expected
):
    components = created_order_components(key, other_fields, created, {"type": "string"})
    _, graph = analyze_dependencies(ctx, created_order_paths(created_status, parameter), components=components)
    assert inferred_links(graph) == expected


def test_server_assigned_uuid_keeps_client_chosen_name_as_key(ctx):
    cluster = {
        "type": "object",
        "properties": {"clusterName": {"type": "string"}, "clusterUuid": {"type": "string", "readOnly": True}},
    }
    operation_status = {"type": "object", "properties": {"name": {"type": "string"}, "done": {"type": "boolean"}}}
    paths = {
        **operation("get", "/clusters/{clusterName}", "200", component_ref("Cluster"), [path_param("clusterName")]),
        **operation_with_body("post", "/clusters", "200", component_ref("Cluster"), component_ref("Operation")),
    }
    components = {"schemas": {"Cluster": cluster, "Operation": operation_status}}
    _, graph = analyze_dependencies(ctx, paths, components=components)
    assert inferred_links(graph) == [
        [
            "#/paths/~1clusters~1{clusterName}/get",
            "200",
            {
                "operationRef": "#/paths/~1clusters/post",
                "x-schemathesis": {"is_inferred": True, "merge_body": True},
                "requestBody": {"clusterName": "$response.body#/clusterName"},
            },
        ],
        [
            "#/paths/~1clusters/post",
            "200",
            {
                "operationRef": "#/paths/~1clusters~1{clusterName}/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.clusterName": "$request.body#/clusterName"},
            },
        ],
    ]


def test_server_assigned_key_with_boolean_body_variant(ctx):
    # Open API 3.1 allows a boolean schema for a media type next to the JSON one.
    components = created_order_components(
        "id",
        {"order_id": {"type": "string"}},
        {"type": "object", "properties": {"data": SCHEMA_WITH_ID}},
        {
            "type": "string",
            "readOnly": True,
        },
    )
    paths = created_order_paths("201", "id")
    request_body = paths["/orders"]["post"]["requestBody"]
    request_body["content"] = {"application/octet-stream": {"schema": True}, **request_body["content"]}
    _, graph = analyze_dependencies(ctx, paths, version="3.1.0", components=components)
    assert inferred_links(graph) == [item_to_create("id", {"order_id": "$response.body#/order_id"})]


def created_user_paths(response_schema):
    return {
        "/users": {
            "post": {
                "responses": {"201": {"content": {"application/json": {"schema": response_schema}}}},
            }
        },
        "/users/{id}": {
            "get": {
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                "responses": {"200": {"description": "OK"}},
            }
        },
    }


@pytest.mark.parametrize(
    ("response_schema", "pointer"),
    [
        ({"type": "object", "properties": {"id": {"type": "string"}}, "allOf": [{"$ref": 1}]}, "/id"),
        ({"allOf": [{"$ref": 1}, {"type": "object", "properties": {"id": {"type": "string"}}}]}, "/id"),
        (
            {"type": "object", "properties": {"data": {"$ref": None, **SCHEMA_WITH_ID}, "status": {"type": "string"}}},
            "/data/id",
        ),
        (
            {
                "allOf": [
                    {"type": "object", "properties": {"total": {"type": "integer"}}},
                    {
                        "type": "object",
                        "properties": {"items": {"$ref": 1, "type": "array", "items": SCHEMA_WITH_ID}},
                    },
                ]
            },
            "/items/*/id",
        ),
    ],
    ids=["all-of-sibling", "all-of-branch", "null-in-wrapper", "list-in-all-of-branch"],
)
def test_response_schema_with_non_string_ref(ctx, response_schema, pointer):
    _, graph = analyze_dependencies(ctx, created_user_paths(response_schema))
    assert inferred_links(graph) == [
        [
            "#/paths/~1users/post",
            "201",
            {
                "operationRef": "#/paths/~1users~1{id}/get",
                "x-schemathesis": {"is_inferred": True},
                "parameters": {"path.id": f"$response.body#{pointer}"},
            },
        ]
    ]


def test_response_schema_with_non_string_ref_in_only_property(ctx):
    response_schema = {"type": "object", "properties": {"data": {"$ref": 1, **SCHEMA_WITH_ID}}}
    _, graph = analyze_dependencies(ctx, created_user_paths(response_schema))
    assert inferred_links(graph) == []


ORDER_EXAMPLE = {"id": "N_1", "title": "Books"}
BARE_OBJECT = {"type": "object"}


@pytest.mark.parametrize(
    ("schema", "example", "pointer"),
    [
        (BARE_OBJECT, ORDER_EXAMPLE, "/id"),
        ({}, ORDER_EXAMPLE, "/id"),
        ({"type": "array", "items": BARE_OBJECT}, [ORDER_EXAMPLE], "/*/id"),
        ({"type": "array"}, [{"title": "Books"}, ORDER_EXAMPLE], "/*/id"),
        (component_ref("Order"), ORDER_EXAMPLE, "/id"),
        (BARE_OBJECT, {"data": ORDER_EXAMPLE}, "/data/id"),
        ({}, ["N_1", "N_2"], "/*"),
        ({"type": "object", "additionalProperties": True}, ORDER_EXAMPLE, "/id"),
        ({"type": "object", "properties": {}, "required": []}, ORDER_EXAMPLE, "/id"),
        # Declared fields win over the example.
        ({"type": "object", "properties": {"orderId": {"type": "string"}}}, ORDER_EXAMPLE, "/orderId"),
        ({"type": "array", "items": {"type": "string"}}, [ORDER_EXAMPLE], "/*"),
        # The example may leave fields out, and one of another type describes something else.
        (BARE_OBJECT, {"title": "Books"}, "/orderId"),
        (BARE_OBJECT, {"data": [{"beacon_id": "B_1"}]}, "/orderId"),
        (BARE_OBJECT, {"data": "accepted"}, "/orderId"),
        (BARE_OBJECT, [ORDER_EXAMPLE], "/orderId"),
        (BARE_OBJECT, None, "/orderId"),
        ({"type": "array", "items": BARE_OBJECT}, [], "/*/orderId"),
        ({"type": "object", "required": ["orderId"]}, ORDER_EXAMPLE, "/orderId"),
        ({"type": "object", "const": {"orderId": "N_1"}}, ORDER_EXAMPLE, "/orderId"),
    ],
    ids=[
        "object",
        "any",
        "array",
        "array-without-items",
        "reference",
        "envelope",
        "identifiers",
        "any-field-allowed",
        "empty-keywords",
        "declared-fields",
        "declared-identifiers",
        "no-identifier",
        "identifier-of-something-else",
        "scalar-in-envelope",
        "another-type",
        "null",
        "empty-list",
        "required-field",
        "constant",
    ],
)
@pytest.mark.parametrize("source", ["example", "examples", "schema"])
def test_response_without_declared_fields_links_by_field_of_its_example(ctx, schema, example, pointer, source):
    content = {"schema": schema}
    components = {"schemas": {"Order": BARE_OBJECT}}
    if source == "example":
        content["example"] = example
    elif source == "examples":
        content["examples"] = {"first": {"value": example}}
    elif "$ref" in schema:
        components = {"schemas": {"Order": {**BARE_OBJECT, "example": example}}}
    else:
        content["schema"] = {**schema, "example": example}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"get": {"responses": {"200": {"description": "OK", "content": {"application/json": content}}}}},
            **operation("get", "/orders/{orderId}", "200", parameters=[path_param("orderId")]),
        },
        components=components,
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/get",
            "200",
            {
                "operationRef": "#/paths/~1orders~1{orderId}/get",
                "parameters": {"path.orderId": f"$response.body#{pointer}"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_example_without_resource_identifier_does_not_replace_declared_resource(ctx):
    # Data about a map, listed under the key of that map, does not describe the map itself.
    map_id = [path_param("map_id")]
    beacons = {"schema": {"type": "array"}, "example": [{"beacon_id": "B_1", "device_id": "D_1"}]}
    components = {"schemas": {"map": {"type": "object", "properties": {"id": {"type": "string"}}}}}
    _, graph = analyze_dependencies(
        ctx,
        {
            **operation("get", "/maps", "200", {"type": "array", "items": component_ref("map")}),
            "/beacons/map/{map_id}": {
                "get": {
                    "parameters": map_id,
                    "responses": {"200": {"description": "OK", "content": {"application/json": beacons}}},
                }
            },
            **operation("delete", "/maps/{map_id}/image", "204", parameters=map_id),
        },
        components=components,
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1maps/get",
            "200",
            {
                "operationRef": target,
                "parameters": {"path.map_id": "$response.body#/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
        for target in ("#/paths/~1beacons~1map~1{map_id}/get", "#/paths/~1maps~1{map_id}~1image/delete")
    ]


def example_response(example):
    return {"200": {"description": "OK", "content": {"application/json": {"schema": BARE_OBJECT, "example": example}}}}


def test_example_describes_its_own_response_only(ctx):
    order = {"id": "N_1", "slug": "books", "shipping": {"warehouse_id": "W_1"}}
    warehouse = {"type": "object", "properties": {"id": {"type": "string"}}}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {
                "get": {"responses": example_response(order)},
                "post": {"responses": example_response({"id": "N_1", "shipping": {}})},
            },
            # The example of `POST /orders` leaves `slug` out, and the schema does not rule it out.
            **operation("get", "/orders/{slug}", "200", parameters=[path_param("slug")]),
            # `warehouse_id` is in the example of `GET /orders` only.
            **operation("get", "/warehouses/{warehouse_id}", "200", warehouse, parameters=[path_param("warehouse_id")]),
        },
    )
    assert inferred_links(graph) == [
        [
            f"#/paths/~1orders/{method}",
            "200",
            {
                "operationRef": f"#/paths/{target}/get",
                "parameters": {f"path.{parameter}": f"$response.body#{pointer}"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
        for method, target, parameter, pointer in [
            ("get", "~1orders~1{slug}", "slug", "/slug"),
            ("post", "~1orders~1{slug}", "slug", "/slug"),
            ("get", "~1warehouses~1{warehouse_id}", "warehouse_id", "/shipping/warehouse_id"),
        ]
    ]


@pytest.mark.parametrize(
    ("method", "path"), [("get", "/attachments/{name}"), ("post", "/attachments")], ids=["item-key", "not-a-listing"]
)
def test_list_of_strings_in_example_does_not_identify_items(ctx, method, path):
    actions = {"schema": {}, "example": ["compress", "data"]}
    name = [path_param("name")]
    _, graph = analyze_dependencies(
        ctx,
        {
            path: {
                method: {
                    "parameters": name if "{" in path else [],
                    "responses": {"200": {"description": "OK", "content": {"application/json": actions}}},
                }
            },
            **operation("post", "/attachments/{name}/compress", "200", parameters=name),
        },
    )
    assert inferred_links(graph) == [
        [
            f"#/paths/{path.replace('/', '~1')}/{method}",
            "200",
            {
                "operationRef": "#/paths/~1attachments~1{name}~1compress/post",
                "parameters": {"path.name": "$response.body#/name"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_swagger_2_response_example_names_identifier(ctx):
    responses = {"200": {"description": "OK", "schema": BARE_OBJECT, "examples": {"application/json": ORDER_EXAMPLE}}}
    order_id = {"name": "orderId", "in": "path", "required": True, "type": "string"}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"get": {"responses": responses}},
            "/orders/{orderId}": {
                "get": {"parameters": [order_id], "responses": {"200": {"description": "OK"}}},
            },
        },
        version="2.0",
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/get",
            "200",
            {
                "operationRef": "#/paths/~1orders~1{orderId}/get",
                "parameters": {"path.orderId": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


@pytest.mark.parametrize(
    ("field_type", "expected"),
    [("string", {"orderId": "$response.body#/id"}), ("integer", None)],
    ids=["same-type", "another-type"],
)
def test_example_value_fills_body_field_of_its_type(ctx, field_type, expected):
    invoice = {"type": "object", "properties": {"orderId": {"type": field_type}}, "required": ["orderId"]}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"post": {"responses": example_response(ORDER_EXAMPLE)}},
            "/invoices": {
                "post": {
                    "requestBody": {"required": True, "content": {"application/json": {"schema": invoice}}},
                    "responses": {"201": {"description": "Created"}},
                }
            },
        },
    )
    assert [link["requestBody"] for _, _, link in inferred_links(graph)] == ([] if expected is None else [expected])


def test_example_of_list_with_referenced_items_describes_referenced_resource(ctx):
    content = {"schema": {"type": "array", "items": component_ref("Purchase")}, "example": [ORDER_EXAMPLE]}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"get": {"responses": {"200": {"description": "OK", "content": {"application/json": content}}}}},
            **operation("get", "/purchases/{purchaseId}", "200", parameters=[path_param("purchaseId")]),
        },
        components={"schemas": {"Purchase": BARE_OBJECT}},
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/get",
            "200",
            {
                "operationRef": "#/paths/~1purchases~1{purchaseId}/get",
                "parameters": {"path.purchaseId": "$response.body#/*/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


@pytest.mark.parametrize("parameter", ["slug", "identifier", "uuid", "order_uuid"])
def test_example_identifier_fills_only_identifier_parameters(ctx, parameter):
    # The example may leave the field out, and `id` can hold another value: `books:N_1` next to `N_1`.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"post": {"responses": example_response(ORDER_EXAMPLE)}},
            f"/orders/{{{parameter}}}": {
                "get": {"parameters": [path_param(parameter)], "responses": example_response(ORDER_EXAMPLE)}
            },
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/post",
            "200",
            {
                "operationRef": f"#/paths/~1orders~1{{{parameter}}}/get",
                "parameters": {f"path.{parameter}": f"$response.body#/{parameter}"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_example_of_another_media_type_does_not_describe_response(ctx):
    content = {
        "application/json": {"schema": BARE_OBJECT, "example": ORDER_EXAMPLE},
        "application/hal+json": {"schema": BARE_OBJECT, "example": {"_embedded": {"orders": [ORDER_EXAMPLE]}}},
    }
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"get": {"responses": {"200": {"description": "OK", "content": content}}}},
            **operation("get", "/orders/{orderId}", "200", parameters=[path_param("orderId")]),
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/get",
            "200",
            {
                "operationRef": "#/paths/~1orders~1{orderId}/get",
                "parameters": {"path.orderId": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def nested_example(depth):
    value = {}
    for _ in range(depth):
        value = {"parent": [value]}
    return {**ORDER_EXAMPLE, **value}


@pytest.mark.parametrize(
    ("version", "response", "pointer"),
    [
        ("2.0", {"schema": BARE_OBJECT, "examples": None}, "/orderId"),
        ("2.0", {"schema": BARE_OBJECT, "examples": [ORDER_EXAMPLE]}, "/orderId"),
        (
            "2.0",
            {
                "schema": BARE_OBJECT,
                "examples": {"application/xml": {"order": ORDER_EXAMPLE}, "application/json": ORDER_EXAMPLE},
            },
            "/id",
        ),
        ("2.0", {"schema": BARE_OBJECT, "examples": {"response": ORDER_EXAMPLE}}, "/id"),
        (
            "3.0.2",
            {"content": {"application/json": {"schema": BARE_OBJECT, "example": nested_example(1000)}}},
            "/id",
        ),
    ],
    ids=["null", "list", "several-media-types", "not-a-media-type", "deeply-nested"],
)
def test_unusual_response_examples(ctx, version, response, pointer):
    order_id = {"name": "orderId", "in": "path", "required": True}
    order_id.update({"type": "string"} if version == "2.0" else {"schema": {"type": "string"}})
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"get": {"responses": {"200": {"description": "OK", **response}}}},
            "/orders/{orderId}": {"get": {"parameters": [order_id], "responses": {"200": {"description": "OK"}}}},
        },
        version=version,
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/get",
            "200",
            {
                "operationRef": "#/paths/~1orders~1{orderId}/get",
                "parameters": {"path.orderId": f"$response.body#{pointer}"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_example_field_with_lone_surrogate_is_sendable_in_links(ctx):
    order = {"id": "N_1", "\ud800": {"warehouse_id": "W_1"}}
    warehouse = {"type": "object", "properties": {"id": {"type": "string"}}}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"get": {"responses": example_response(order)}},
            **operation("get", "/warehouses/{warehouse_id}", "200", warehouse, parameters=[path_param("warehouse_id")]),
        },
    )
    assert [link["parameters"] for _, _, link in inferred_links(graph)] == [
        {"path.warehouse_id": "$response.body#/\ufffd/warehouse_id"}
    ]


def test_declared_schema_of_item_wins_over_example_of_its_collection(ctx):
    order = {"type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"}}}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"post": {"responses": example_response(ORDER_EXAMPLE)}},
            **operation("get", "/orders/{slug}", "200", order, parameters=[path_param("slug")]),
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/post",
            "200",
            {
                "operationRef": "#/paths/~1orders~1{slug}/get",
                "parameters": {"path.slug": "$response.body#/id"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


@pytest.mark.parametrize(
    ("parameter", "field"),
    [("slug", "slug"), ("uuid", "uuid"), ("order_uuid", "uuid"), ("order_slug", "slug"), ("slug", "Slug")],
)
def test_list_example_names_field_that_item_schema_leaves_out(ctx, parameter, field):
    order = {"type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"}}}
    content = {"schema": {"type": "array"}, "example": [{**ORDER_EXAMPLE, field: "books"}]}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"get": {"responses": {"200": {"description": "OK", "content": {"application/json": content}}}}},
            **operation("get", f"/orders/{{{parameter}}}", "200", order, parameters=[path_param(parameter)]),
        },
    )
    assert inferred_links(graph) == [
        [
            "#/paths/~1orders/get",
            "200",
            {
                "operationRef": f"#/paths/~1orders~1{{{parameter}}}/get",
                "parameters": {f"path.{parameter}": f"$response.body#/*/{field}"},
                "x-schemathesis": {"is_inferred": True},
            },
        ]
    ]


def test_example_identifier_does_not_fill_namesake_from_another_collection(ctx):
    # Both collections hold a `Group`, but the identifier of one means nothing to the other.
    _, graph = analyze_dependencies(
        ctx,
        {
            "/upgrades/groups": {"post": {"responses": example_response({"groupId": "G_1"})}},
            "/policies/groups": {"post": {"responses": example_response({"id": "G_2"})}},
            **operation("delete", "/upgrades/groups/{groupId}", "204", parameters=[path_param("groupId")]),
        },
    )
    assert [(producer, link["parameters"]) for producer, _, link in inferred_links(graph)] == [
        ("#/paths/~1upgrades~1groups/post", {"path.groupId": "$response.body#/groupId"}),
        ("#/paths/~1policies~1groups/post", {"path.groupId": "$response.body#/groupId"}),
    ]


def test_string_parameter_takes_string_identifier_of_example(ctx):
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"post": {"responses": example_response({"id": 1, "uuid": "d7fa4948"})}},
            **operation("get", "/orders/{order_id}", "200", parameters=[path_param("order_id")]),
        },
    )
    assert [link["parameters"] for _, _, link in inferred_links(graph)] == [{"path.order_id": "$response.body#/uuid"}]


@pytest.mark.parametrize(
    ("key", "expected"), [("TENANT_1", []), (1, [{"path.order_id": "$response.body#/*/pk"}])], ids=["string", "integer"]
)
def test_only_integer_pk_in_example_identifies_item(ctx, key, expected):
    # A string `pk` partitions a table next to a sort key.
    order = {"type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"}}}
    content = {"schema": {"type": "array"}, "example": [{"pk": key, "sk": "books"}]}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {"get": {"responses": {"200": {"description": "OK", "content": {"application/json": content}}}}},
            **operation("get", "/orders/{order_id}", "200", order, parameters=[path_param("order_id")]),
        },
    )
    assert [link["parameters"] for _, _, link in inferred_links(graph)] == expected


def test_example_describes_response_with_reference_to_boolean_schema(ctx):
    content = {"schema": component_ref("Order"), "example": ORDER_EXAMPLE}
    _, graph = analyze_dependencies(
        ctx,
        {
            "/orders": {
                "post": {"responses": {"200": {"description": "OK", "content": {"application/json": content}}}}
            },
            **operation("get", "/orders/{orderId}", "200", parameters=[path_param("orderId")]),
        },
        version="3.1.0",
        components={"schemas": {"Order": True}},
    )
    assert [link["parameters"] for _, _, link in inferred_links(graph)] == [{"path.orderId": "$response.body#/id"}]

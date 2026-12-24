import pytest

from schemathesis.core.transforms import resolve_pointer

RECURSIVE_SCHEMA = {
    "openapi": "3.0.0",
    "info": {"title": "Example API", "description": "An API to test Schemathesis", "version": "1.0.0"},
    "components": {
        "schemas": {
            "Node": {
                "type": "object",
                "required": ["child"],
                "properties": {"child": {"$ref": "#/components/schemas/Node"}},
            }
        }
    },
    "paths": {
        "/foo": {
            "post": {
                "summary": "Test",
                "description": "",
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Node"}}},
                },
                "responses": {
                    "200": {
                        "description": "OK",
                        "content": {},
                    }
                },
            }
        }
    },
}


def _resolve_pointers():
    for _ in range(100):
        resolve_pointer(RECURSIVE_SCHEMA, "/paths/~1foo/post/requestBody/content/application~1json/schema")


@pytest.mark.benchmark(group="resolve-pointers")
def test_resolve_pointers(benchmark):
    benchmark(_resolve_pointers)

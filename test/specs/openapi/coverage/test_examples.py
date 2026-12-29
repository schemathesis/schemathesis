import pytest

from schemathesis.specs.openapi.coverage._schema import push_examples_to_properties


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {
                "type": "object",
                "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
                "examples": [{"name": "John", "age": 30}, {"name": "Jane", "age": 25}],
            },
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "examples": ["John", "Jane"]},
                    "age": {"type": "integer", "examples": [30, 25]},
                },
                "examples": [{"name": "John", "age": 30}, {"name": "Jane", "age": 25}],
            },
        ),
        (
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "age": {"type": "integer"},
                    "hobbies": {"type": "array"},
                    "address": {"type": "object"},
                },
                "examples": [
                    {"name": "John", "age": 30, "hobbies": ["reading", "swimming"], "address": {"city": "New York"}},
                    {"name": "Jane", "age": 25, "hobbies": ["painting"], "address": {"city": "London"}},
                    {"name": "John", "age": 30, "hobbies": ["reading", "swimming"], "address": {"city": "New York"}},
                ],
            },
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "examples": ["John", "Jane"]},
                    "age": {"type": "integer", "examples": [30, 25]},
                    "hobbies": {"type": "array", "examples": [["reading", "swimming"], ["painting"]]},
                    "address": {"type": "object", "examples": [{"city": "New York"}, {"city": "London"}]},
                },
                "examples": [
                    {"name": "John", "age": 30, "hobbies": ["reading", "swimming"], "address": {"city": "New York"}},
                    {"name": "Jane", "age": 25, "hobbies": ["painting"], "address": {"city": "London"}},
                    {"name": "John", "age": 30, "hobbies": ["reading", "swimming"], "address": {"city": "New York"}},
                ],
            },
        ),
    ],
)
def test_push_examples_to_properties(schema, expected):
    assert push_examples_to_properties(schema) == expected

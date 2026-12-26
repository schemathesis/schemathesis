from __future__ import annotations

import graphql
import pytest

from schemathesis.specs.graphql.bundles import object_types_with_id_field


@pytest.mark.parametrize(
    ("sdl", "expected"),
    [
        (
            """
            type Book { id: ID! title: String! }
            type Query { book(id: ID!): Book }
            type Mutation { addBook(title: String!): Book! }
            """,
            {"Book"},
        ),
        (
            """
            type Author { name: String! }
            type Query { author: Author }
            type Mutation { _: Boolean }
            """,
            set(),
        ),
        (
            """
            type Book { id: ID! }
            type Author { id: ID! }
            type Query { book(id: ID!): Book author(id: ID!): Author }
            type Mutation { _: Boolean }
            """,
            {"Book", "Author"},
        ),
        (
            """
            type Book { id: ID! identifier: String! }
            type Author { name: String! identifier: String! }
            type Query { book(id: ID!): Book author: Author }
            type Mutation { _: Boolean }
            """,
            {"Book"},
        ),
        (
            """
            type Book { id: ID }
            type Query { book(id: ID!): Book }
            type Mutation { _: Boolean }
            """,
            {"Book"},
        ),
        (
            """
            interface Node { id: ID! }
            type Book implements Node { id: ID! title: String! }
            type Query { book(id: ID!): Book }
            type Mutation { _: Boolean }
            """,
            {"Book"},
        ),
    ],
    ids=[
        "single-object-with-id",
        "no-types-with-id",
        "multiple-types-with-id",
        "type-without-id-field-is-excluded",
        "nullable-id-counts",
        "interface-not-collected-only-implementer",
    ],
)
def test_object_types_with_id_field(sdl, expected):
    assert object_types_with_id_field(graphql.build_schema(sdl)) == expected


def _introspection_types_first(schema):
    introspection = graphql.introspection_from_schema(schema)
    introspection["__schema"]["types"].sort(key=lambda type_: not type_["name"].startswith("__"))
    return graphql.build_client_schema(introspection)


@pytest.mark.parametrize("load", [lambda schema: schema, _introspection_types_first], ids=["sdl", "introspection"])
def test_introspection_types_excluded(load):
    # `__Schema`, `__Type`, etc. expose `name` fields and would otherwise look like Object types.
    schema = graphql.build_schema("""
        type Book { id: ID! }
        type Query { book(id: ID!): Book }
        type Mutation { _: Boolean }
    """)
    assert object_types_with_id_field(load(schema)) == {"Book"}

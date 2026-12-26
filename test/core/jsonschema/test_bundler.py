import pytest

from schemathesis.core.errors import RefResolutionError
from schemathesis.core.jsonschema import (
    BUNDLE_STORAGE_KEY,
    Bundler,
    resolve_bundled_ref,
    resolve_ref_in_bundle_of,
    resolve_ref_keeping_bundle,
    schema_with_bundle,
)
from schemathesis.core.jsonschema.bundler import BundleError, bundle, unbundle, unbundle_path
from schemathesis.core.jsonschema.resolver import make_root_resolver

USER = {"type": "string"}
COMPANY = {"type": "object"}
DEFINITIONS = {
    "definitions": {
        "User": USER,
        "Company": COMPANY,
    }
}


@pytest.mark.parametrize(
    ["schema", "store", "expected"],
    [
        (True, {}, True),
        (False, {}, False),
        ({}, {}, {}),
        (
            {"type": "string", "minLength": 1},
            DEFINITIONS,
            {"type": "string", "minLength": 1},
        ),
        ({"$ref": "#/definitions/User"}, DEFINITIONS, USER),
        (
            {"$ref": "#/definitions/User"},
            {"definitions": {"User": True}},
            # A `true` schema equals an empty one.
            {},
        ),
        (
            {
                "$ref": "#/definitions/User",
                "description": "A user",
                "title": "User Schema",
            },
            DEFINITIONS,
            {"description": "A user", "title": "User Schema", **USER},
        ),
        (
            {
                "type": "object",
                "properties": {
                    "user": {"$ref": "#/definitions/User"},
                    "company": {"$ref": "#/definitions/Company"},
                },
            },
            DEFINITIONS,
            {
                "type": "object",
                "properties": {
                    "user": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"},
                    "company": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000002"},
                },
                BUNDLE_STORAGE_KEY: {
                    "schema000001": USER,
                    "schema000002": COMPANY,
                },
            },
        ),
        (
            {
                "type": "object",
                "properties": {
                    "user1": {"$ref": "#/definitions/User"},
                    "user2": {"$ref": "#/definitions/User"},
                },
            },
            DEFINITIONS,
            {
                "type": "object",
                "properties": {
                    "user1": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"},
                    "user2": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"},
                },
                BUNDLE_STORAGE_KEY: {"schema000001": USER},
            },
        ),
        (
            {
                "type": "array",
                "items": {"$ref": "#/definitions/User"},
            },
            DEFINITIONS,
            {
                "type": "array",
                "items": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"},
                BUNDLE_STORAGE_KEY: {"schema000001": USER},
            },
        ),
        (
            {
                "anyOf": [
                    {"$ref": "#/definitions/User"},
                    {"$ref": "#/definitions/Company"},
                ]
            },
            DEFINITIONS,
            {
                "anyOf": [
                    {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"},
                    {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000002"},
                ],
                BUNDLE_STORAGE_KEY: {
                    "schema000001": USER,
                    "schema000002": COMPANY,
                },
            },
        ),
        (
            {"$ref": "#/definitions/User"},
            {
                "definitions": {
                    "User": {
                        "type": "object",
                        "properties": {
                            "company": {"$ref": "#/definitions/Company"},
                        },
                    },
                    "Company": {"type": "string"},
                }
            },
            {
                "$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001",
                BUNDLE_STORAGE_KEY: {
                    "schema000001": {
                        "type": "object",
                        "properties": {
                            "company": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000002"},
                        },
                    },
                    "schema000002": {"type": "string"},
                },
            },
        ),
        (
            {"$ref": "#/definitions/Node"},
            {
                "definitions": {
                    "Node": {
                        "type": "object",
                        "properties": {
                            "child": {"$ref": "#/definitions/Node"},
                        },
                    }
                },
            },
            {
                "$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001",
                BUNDLE_STORAGE_KEY: {
                    "schema000001": {
                        "type": "object",
                        "properties": {"child": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"}},
                    }
                },
            },
        ),
        (
            {"$ref": "#/definitions/A"},
            {
                "definitions": {
                    "A": {
                        "type": "object",
                        "properties": {
                            "b": {"$ref": "#/definitions/B"},
                        },
                    },
                    "B": {
                        "type": "object",
                        "properties": {"a": {"$ref": "#/definitions/A"}},
                    },
                }
            },
            {
                "$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001",
                BUNDLE_STORAGE_KEY: {
                    "schema000001": {
                        "type": "object",
                        "properties": {
                            "b": {
                                "$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000002",
                            }
                        },
                    },
                    "schema000002": {
                        "type": "object",
                        "properties": {"a": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"}},
                    },
                },
            },
        ),
        (
            {
                "definitions": {
                    "schema": {
                        "properties": {
                            "key": {
                                "anyOf": [
                                    {"$ref": "#/definitions/schema"},
                                    {
                                        "items": {},
                                    },
                                ]
                            }
                        }
                    }
                }
            },
            {
                "definitions": {
                    "schema": {
                        "properties": {
                            "key": {
                                "anyOf": [
                                    {"$ref": "#/definitions/schema"},
                                    {
                                        "items": {},
                                    },
                                ]
                            }
                        }
                    }
                }
            },
            {
                "definitions": {
                    "schema": {
                        "properties": {
                            "key": {
                                "anyOf": [
                                    {
                                        "$ref": "#/x-bundled/schema000001",
                                    },
                                    {
                                        "items": {},
                                    },
                                ],
                            },
                        },
                    },
                },
                "x-bundled": {
                    "schema000001": {
                        "properties": {
                            "key": {
                                "anyOf": [
                                    {"$ref": "#/x-bundled/schema000001"},
                                    {"items": {}},
                                ],
                            },
                        },
                    },
                },
            },
        ),
        (
            {
                "definitions": {
                    "vendorExtension": {},
                    "schema": {
                        "patternProperties": {"$ref": "#/definitions/vendorExtension"},
                        "properties": {"schema": {"$ref": "#/definitions/schema"}},
                    },
                }
            },
            {
                "definitions": {
                    "vendorExtension": {},
                    "schema": {
                        "patternProperties": {"$ref": "#/definitions/vendorExtension"},
                        "properties": {"schema": {"$ref": "#/definitions/schema"}},
                    },
                }
            },
            {
                "definitions": {
                    "schema": {
                        "patternProperties": {
                            "$ref": "#/x-bundled/schema000001",
                        },
                        "properties": {
                            "schema": {
                                "$ref": "#/x-bundled/schema000002",
                            },
                        },
                    },
                    "vendorExtension": {},
                },
                "x-bundled": {
                    "schema000001": {},
                    "schema000002": {
                        "patternProperties": {
                            "$ref": "#/x-bundled/schema000001",
                        },
                        "properties": {
                            "schema": {"$ref": "#/x-bundled/schema000002"},
                        },
                    },
                },
            },
        ),
        (
            {"$ref": "#/components/schemas/Query"},
            {
                "components": {
                    "schemas": {
                        "ArrayExpression": {},
                        "Expression": {
                            "oneOf": [
                                {"$ref": "#/components/schemas/ArrayExpression"},
                                {"$ref": "#/components/schemas/MemberExpression"},
                            ]
                        },
                        "MemberExpression": {
                            "properties": {
                                "key": {"$ref": "#/components/schemas/Expression"},
                            }
                        },
                        "Query": {"$ref": "#/components/schemas/Expression"},
                    }
                }
            },
            {
                "$ref": "#/x-bundled/schema000001",
                "x-bundled": {
                    "schema000001": {
                        "$ref": "#/x-bundled/schema000002",
                    },
                    "schema000002": {
                        "oneOf": [
                            {
                                "$ref": "#/x-bundled/schema000003",
                            },
                            {
                                "$ref": "#/x-bundled/schema000004",
                            },
                        ],
                    },
                    "schema000003": {},
                    "schema000004": {
                        "properties": {
                            "key": {"$ref": "#/x-bundled/schema000002"},
                        },
                    },
                },
            },
        ),
        (
            {"$ref": "", "properties": {"x": {"$ref": "#/definitions/User"}}},
            DEFINITIONS,
            {"properties": {"x": {"$ref": "#/x-bundled/schema000001"}}, BUNDLE_STORAGE_KEY: {"schema000001": USER}},
        ),
        (
            {
                "allOf": [
                    {"$ref": "#/definitions/User"},
                    {"$ref": "#/definitions/User", "not": {"$ref": "#/definitions/Company"}},
                ]
            },
            DEFINITIONS,
            {
                "allOf": [
                    {"$ref": "#/x-bundled/schema000001"},
                    {"$ref": "#/x-bundled/schema000001", "not": {"$ref": "#/x-bundled/schema000002"}},
                ],
                BUNDLE_STORAGE_KEY: {"schema000001": USER, "schema000002": COMPANY},
            },
        ),
        (
            {"$ref": "#/definitions/Node"},
            {
                "definitions": {
                    "User": USER,
                    "Node": {
                        "properties": {
                            "next": {
                                "$ref": "#/definitions/Node",
                                "description": "next",
                                "not": {"$ref": "#/definitions/User"},
                            }
                        }
                    },
                }
            },
            {
                "$ref": "#/x-bundled/schema000001",
                BUNDLE_STORAGE_KEY: {
                    "schema000001": {
                        "properties": {
                            "next": {
                                "$ref": "#/x-bundled/schema000001",
                                "description": "next",
                                "not": {"$ref": "#/x-bundled/schema000002"},
                            }
                        }
                    },
                    "schema000002": USER,
                },
            },
        ),
    ],
    ids=[
        "true-schema",
        "false-schema",
        "empty-schema",
        "scalar-no-ref",
        "single-ref",
        "ref-to-truthy",
        "ref-with-siblings",
        "multiple-distinct-refs",
        "deduplicated-refs",
        "array-items-ref",
        "anyof-refs",
        "nested-ref-chain",
        "self-recursive",
        "mutual-recursion",
        "preserves-existing-definitions",
        "patternproperties-with-recursive-ref",
        "query-expression-deep-recursion",
        "empty-ref-beside-ref",
        "repeated-ref-with-nested-ref",
        "recursive-ref-with-nested-ref",
    ],
)
def test_bundle(schema, store, expected):
    resolver = make_root_resolver(store)
    assert Bundler().bundle(schema, resolver).schema == expected


def test_unresolvable_pointer():
    resolver = make_root_resolver({})
    with pytest.raises(RefResolutionError):
        Bundler().bundle({"$ref": "#/definitions/NonExistent"}, resolver)


@pytest.mark.parametrize(("value", "type_name"), [(None, "null"), (5, "integer")], ids=["null", "integer"])
def test_bundle_ref_resolves_to_non_schema_error_message(value, type_name):
    resolver = make_root_resolver({"definitions": {"User": value}})
    with pytest.raises(BundleError) as exc:
        Bundler().bundle({"$ref": "#/definitions/User"}, resolver)
    assert str(exc.value) == (
        f"Cannot bundle `#/definitions/User`: expected JSON Schema (object or boolean), got {type_name}"
    )


def test_bundle_non_recursive_inlined():
    schema = {"$ref": "#/definitions/User"}
    store = {
        "definitions": {
            "User": {"type": "object"},
        },
    }

    resolver = make_root_resolver(store)

    assert Bundler().bundle(schema, resolver).schema == {"type": "object"}


def test_bundle_not_inlined_when_a_sibling_also_references_the_target():
    # Inlining the root `$ref` must not strip storage a sibling reference still points at.
    schema = {"$ref": "#/definitions/User", "allOf": [{"$ref": "#/definitions/User"}]}
    store = {"definitions": {"User": {"type": "object"}}}

    resolver = make_root_resolver(store)

    assert Bundler().bundle(schema, resolver).schema == {
        "$ref": "#/x-bundled/schema000001",
        "allOf": [{"$ref": "#/x-bundled/schema000001"}],
        BUNDLE_STORAGE_KEY: {"schema000001": {"type": "object"}},
    }


def test_bundle_infinite_recursive_required_cycle_message():
    schema = {"$ref": "#/definitions/A"}
    store = {
        "definitions": {
            "A": {
                "type": "object",
                "properties": {"b": {"$ref": "#/definitions/B"}},
                "required": ["b"],  # cannot remove `b` without breaking A
            },
            "B": {
                "type": "object",
                "properties": {"c": {"$ref": "#/definitions/C"}},
                "required": ["c"],
            },
            "C": {
                "type": "object",
                "properties": {"a": {"$ref": "#/definitions/A"}},
                "required": ["a"],
            },
        }
    }

    resolver = make_root_resolver(store)

    bundled = Bundler().bundle(schema, resolver).schema

    assert bundled["$ref"] == f"#/{BUNDLE_STORAGE_KEY}/schema000001"
    assert bundled[BUNDLE_STORAGE_KEY]["schema000001"]["properties"]["b"] == {
        "$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000002"
    }


def test_bundle_keeps_self_recursion_through_pattern_properties():
    schema = {"$ref": "#/definitions/A"}
    store = {
        "definitions": {
            "A": {
                "type": "object",
                "patternProperties": {".*": {"$ref": "#/definitions/A"}},
                "additionalProperties": False,
            },
        }
    }

    resolver = make_root_resolver(store)

    assert Bundler().bundle(schema, resolver).schema == {
        "$ref": "#/x-bundled/schema000001",
        "x-bundled": {
            "schema000001": {
                "type": "object",
                "patternProperties": {".*": {"$ref": "#/x-bundled/schema000001"}},
                "additionalProperties": False,
            }
        },
    }


def test_bundle_self_cycle_through_dead_definitions_block():
    schema = {"$ref": "#/definitions/Meta"}
    store = {
        "definitions": {
            "Meta": {
                "type": "object",
                "definitions": {
                    "schemaArray": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"$ref": "#/definitions/Meta"},
                    },
                },
                "properties": {
                    "allOf": {"$ref": "#/definitions/Meta/definitions/schemaArray"},
                    "items": {"$ref": "#/definitions/Meta"},
                },
            },
        }
    }

    resolver = make_root_resolver(store)

    assert Bundler().bundle(schema, resolver).schema == {
        "$ref": "#/x-bundled/schema000001",
        "x-bundled": {
            "schema000001": {
                "type": "object",
                "definitions": {
                    "schemaArray": {"type": "array", "minItems": 1, "items": {"$ref": "#/x-bundled/schema000001"}}
                },
                "properties": {
                    "allOf": {"$ref": "#/x-bundled/schema000002"},
                    "items": {"$ref": "#/x-bundled/schema000001"},
                },
            },
            "schema000002": {"type": "array", "minItems": 1, "items": {"$ref": "#/x-bundled/schema000001"}},
        },
    }


def test_bundle_oneof_keeps_indirectly_recursive_branch():
    schema = {"$ref": "#/definitions/Types"}
    store = {
        "definitions": {
            "Types": {
                "oneOf": [
                    {"$ref": "#/definitions/PrimitiveType"},
                    {"$ref": "#/definitions/Record"},
                ]
            },
            "PrimitiveType": {"type": "string", "enum": ["int", "string"]},
            "Record": {
                "type": "object",
                "required": ["fields"],
                "properties": {
                    "fields": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"$ref": "#/definitions/Types"},
                    }
                },
            },
        }
    }

    resolver = make_root_resolver(store)

    assert Bundler().bundle(schema, resolver).schema == {
        "$ref": "#/x-bundled/schema000001",
        "x-bundled": {
            "schema000001": {"oneOf": [{"$ref": "#/x-bundled/schema000002"}, {"$ref": "#/x-bundled/schema000003"}]},
            "schema000002": {"type": "string", "enum": ["int", "string"]},
            "schema000003": {
                "type": "object",
                "required": ["fields"],
                "properties": {
                    "fields": {"type": "array", "minItems": 1, "items": {"$ref": "#/x-bundled/schema000001"}}
                },
            },
        },
    }


def test_bundle_oneof_keeps_self_ref_branch():
    schema = {"$ref": "#/definitions/configItemsType"}
    store = {
        "definitions": {
            "simpleConfigType": {"type": "string"},
            "configItemsType": {
                "type": "object",
                "required": ["type"],
                "properties": {
                    "type": {
                        "oneOf": [
                            {"$ref": "#/definitions/simpleConfigType"},
                            {"$ref": "#/definitions/configItemsType"},
                        ]
                    }
                },
            },
        }
    }

    resolver = make_root_resolver(store)

    assert Bundler().bundle(schema, resolver).schema == {
        "$ref": "#/x-bundled/schema000001",
        "x-bundled": {
            "schema000001": {
                "type": "object",
                "required": ["type"],
                "properties": {
                    "type": {"oneOf": [{"$ref": "#/x-bundled/schema000002"}, {"$ref": "#/x-bundled/schema000001"}]}
                },
            },
            "schema000002": {"type": "string"},
        },
    }


def test_bundle_allof_keeps_self_ref():
    schema = {"$ref": "#/definitions/Node"}
    store = {
        "definitions": {
            "Node": {
                "type": "object",
                "allOf": [
                    {"$ref": "#/definitions/Node"},
                    {"properties": {"name": {"type": "string"}}},
                ],
            },
        }
    }

    resolver = make_root_resolver(store)

    assert Bundler().bundle(schema, resolver).schema == {
        "$ref": "#/x-bundled/schema000001",
        "x-bundled": {
            "schema000001": {
                "type": "object",
                "allOf": [{"$ref": "#/x-bundled/schema000001"}, {"properties": {"name": {"type": "string"}}}],
            }
        },
    }


def test_bundle_keeps_mutual_cycle_through_pattern_properties():
    schema = {"$ref": "#/definitions/KitNode"}
    store = {
        "definitions": {
            "KitNode": {
                "oneOf": [
                    {"$ref": "#/definitions/KitContainer"},
                    {"$ref": "#/definitions/KitItem"},
                ]
            },
            "KitContainer": {
                "type": "object",
                "required": ["children"],
                "properties": {
                    "children": {
                        "type": "object",
                        "patternProperties": {".*": {"$ref": "#/definitions/KitNode"}},
                        "additionalProperties": False,
                    },
                },
                "additionalProperties": False,
            },
            "KitItem": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "additionalProperties": False,
            },
        }
    }

    resolver = make_root_resolver(store)

    assert Bundler().bundle(schema, resolver).schema == {
        "$ref": "#/x-bundled/schema000001",
        "x-bundled": {
            "schema000001": {"oneOf": [{"$ref": "#/x-bundled/schema000002"}, {"$ref": "#/x-bundled/schema000003"}]},
            "schema000002": {
                "type": "object",
                "required": ["children"],
                "properties": {
                    "children": {
                        "type": "object",
                        "patternProperties": {".*": {"$ref": "#/x-bundled/schema000001"}},
                        "additionalProperties": False,
                    }
                },
                "additionalProperties": False,
            },
            "schema000003": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "additionalProperties": False,
            },
        },
    }


def test_unbundle_decodes_pointer_escaping_in_definition_names():
    # A `/` in a definition name is encoded as `~1` in the fragment; unbundling recovers the original key.
    name_to_uri = {"schema000001": "#/definitions/User~1Profile"}
    bundled = {
        "$ref": "#/x-bundled/schema000001",
        BUNDLE_STORAGE_KEY: {"schema000001": {"type": "object"}},
    }
    result = unbundle(bundled, name_to_uri)
    assert result["components"]["schemas"] == {"User/Profile": {"type": "object"}}


UNBUNDLE_NAMES = {
    "schema000001": "#/components/schemas/User",
    "schema000002": "#/definitions/Pet",
    "schema000003": "file:///tmp/pet.json",
}
UNBUNDLE_DEFINITIONS = {"schema000001": {"type": "object"}, "schema000002": {"type": "integer"}, "schema000003": {}}


UNBUNDLE_SOURCE = {
    "anyOf": [{"$ref": f"#/{BUNDLE_STORAGE_KEY}/{name}"} for name in [*UNBUNDLE_NAMES, "unknown"]],
    "properties": {"$ref": {"type": "string"}},
    BUNDLE_STORAGE_KEY: UNBUNDLE_DEFINITIONS,
}
UNBUNDLE_EXPECTED = {
    "anyOf": [
        {"$ref": "#/components/schemas/User"},
        {"$ref": "#/components/schemas/Pet"},
        {"$ref": "#/components/schemas/schema000003"},
        {"$ref": f"#/{BUNDLE_STORAGE_KEY}/unknown"},
    ],
    "properties": {"$ref": {"type": "string"}},
    "components": {"schemas": {"User": {"type": "object"}, "Pet": {"type": "integer"}, "schema000003": {}}},
}


# Expanded definitions are shared between calls, so repeated and overlapping inputs must not mix.
@pytest.mark.parametrize(
    ("second", "expected"),
    [
        (None, None),
        ((UNBUNDLE_SOURCE, UNBUNDLE_NAMES), UNBUNDLE_EXPECTED),
        (
            ({BUNDLE_STORAGE_KEY: {"schema000001": {"type": "null"}}}, UNBUNDLE_NAMES),
            {"components": {"schemas": {"User": {"type": "null"}}}},
        ),
        (
            ({BUNDLE_STORAGE_KEY: UNBUNDLE_DEFINITIONS}, {"schema000001": "#/definitions/Other"}),
            {
                "components": {
                    "schemas": {"Other": {"type": "object"}, "schema000002": {"type": "integer"}, "schema000003": {}}
                }
            },
        ),
    ],
    ids=["single", "repeated", "other-bundle-same-names", "same-bundle-other-names"],
)
def test_unbundle_restores_original_references(second, expected):
    assert unbundle(UNBUNDLE_SOURCE, UNBUNDLE_NAMES) == UNBUNDLE_EXPECTED
    if second is not None:
        assert unbundle(*second) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ([BUNDLE_STORAGE_KEY, "schema000003", "type"], ["pet.json", "type"]),
        ([BUNDLE_STORAGE_KEY, "unknown", "type"], [BUNDLE_STORAGE_KEY, "unknown", "type"]),
        (
            [BUNDLE_STORAGE_KEY, "schema000001", "properties", "schema000002"],
            ["components", "schemas", "User", "properties", "schema000002"],
        ),
    ],
    ids=["whole-file", "unknown-name", "property-named-like-a-definition"],
)
def test_unbundle_path(path, expected):
    assert unbundle_path(path, UNBUNDLE_NAMES) == expected


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("file:///dir/pet.json", "pet.json"),
        ("https://example.com/schemas/", "schemas"),
        ("urn:pet", "pet"),
        ("https://example.com", "https://example.com"),
    ],
    ids=["file", "trailing-slash", "no-slash", "no-path"],
)
def test_unbundle_path_names_the_referenced_document(uri, expected):
    assert unbundle_path([BUNDLE_STORAGE_KEY, "schema000001"], {"schema000001": uri}) == [expected]


def test_bundle_writes_out_a_root_reference_beside_its_siblings():
    resolver = make_root_resolver(DEFINITIONS)
    assert bundle({"$ref": "#/definitions/User", "description": "A user"}, resolver).schema == {
        "description": "A user",
        "type": "string",
    }


def test_unbundle_path_decodes_pointer_escaping():
    # Path segments reconstructed from a URI fragment must be JSON-Pointer-decoded.
    name_to_uri = {"schema000001": "#/definitions/User~1Profile"}
    assert unbundle_path([BUNDLE_STORAGE_KEY, "schema000001", "properties", "id"], name_to_uri) == [
        "definitions",
        "User/Profile",
        "properties",
        "id",
    ]


@pytest.mark.parametrize(
    ("keyword", "name", "reference"),
    [
        ("$id", "https://example.invalid/text.json", "https://example.invalid/text.json"),
        ("id", "https://example.invalid/text.json", "https://example.invalid/text.json"),
        ("$id", "urn:text", "urn:text"),
        ("$id", "text.json", "text.json"),
        ("$id", "text.json", "./text.json"),
        ("$id", "text.json", "a/../text.json"),
        ("$id", "text.json", "../text.json"),
        ("$id", "./text.json", "text.json"),
    ],
    ids=[
        "id",
        "legacy-id",
        "urn",
        "relative-id",
        "dot-segment-reference",
        "collapsed-segment-reference",
        "parent-segment-reference",
        "dot-segment-id",
    ],
)
def test_bundle_resolves_reference_by_declared_id(keyword, name, reference):
    # A subschema that declares its own URI is reachable by that name in-document, with nothing fetched.
    resolver = make_root_resolver({"definitions": {"Text": {keyword: name, "type": "string"}}})
    assert Bundler().bundle({"$ref": reference}, resolver).schema == {"type": "string"}


@pytest.mark.parametrize(
    ("definitions", "reference"),
    [
        ({"Text": {"$id": "text.json", "type": "string"}}, "text.json"),
        ({"Text": {"$id": "schemas/text.json", "type": "string"}}, "schemas/text.json"),
        (
            {"All": {"$id": "schemas/all.json", "$defs": {"Text": {"$id": "text.json", "type": "string"}}}},
            "schemas/text.json",
        ),
        ({"Text": {"$id": "text.json", "type": "string"}, "All": {"$id": "schemas/all.json"}}, "text.json"),
    ],
    ids=["next-to-document", "subdirectory", "inside-another-resource", "beside-another-resource"],
)
def test_bundle_resolves_reference_by_relative_id_against_document_location(tmp_path, definitions, reference):
    # No file exists at the referenced location: the target is the subschema the document identifies that way.
    resolver = make_root_resolver({"definitions": definitions}, location=str(tmp_path / "openapi.json"))
    assert Bundler().bundle({"$ref": reference}, resolver).schema == {"type": "string"}


@pytest.mark.parametrize("keyword", ["$id", "id"])
def test_bundle_drops_id_from_bundled_definitions(keyword):
    # A legacy fragment-only `$id` sets a base URI that later `#/x-bundled/...` lookups cannot resolve against.
    resolver = make_root_resolver({"definitions": {"Text": {keyword: "#/definitions/text", "type": "string"}}})
    schema = {
        "type": "object",
        "properties": {"a": {"$ref": "#/definitions/Text"}, "b": {"$ref": "#/definitions/Text"}},
    }
    assert Bundler().bundle(schema, resolver).schema == {
        "type": "object",
        "properties": {
            "a": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"},
            "b": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"},
        },
        BUNDLE_STORAGE_KEY: {"schema000001": {"type": "string"}},
    }


@pytest.mark.parametrize("keyword", ["$id", "id"])
def test_bundle_drops_id_around_references_into_the_bundle(keyword):
    # References into the bundle resolve against the closest `$id` above them, and only the root holds the bundle.
    a = {keyword: "https://example.invalid/a", "properties": {"b": {"$ref": "https://example.invalid/b"}}}
    b = {keyword: "https://example.invalid/b", "type": "string"}
    schema = {keyword: "https://example.invalid/root", "properties": {"a": a, "b": b}}
    assert Bundler().bundle(schema, make_root_resolver(schema)).schema == {
        keyword: "https://example.invalid/root",
        "properties": {"a": {"properties": {"b": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"}}}, "b": b},
        BUNDLE_STORAGE_KEY: {"schema000001": {"type": "string"}},
    }


@pytest.mark.parametrize("already_bundled", [0, 5, 95])
def test_bundle_names_sort_in_creation_order(already_bundled):
    # Canonicalization orders definitions by name, so names must sort the same however much was bundled earlier.
    definitions = {
        f"D{idx}": {"type": "object", "properties": {"next": {"$ref": f"#/definitions/D{idx + 1}"}}}
        for idx in range(12)
    }
    definitions["D12"] = {"type": "string"}
    resolver = make_root_resolver({"definitions": definitions})
    bundler = Bundler()
    bundler.counter = already_bundled

    names = list(bundler.bundle({"$ref": "#/definitions/D0"}, resolver).schema[BUNDLE_STORAGE_KEY])

    assert sorted(names) == sorted(names, key=lambda name: int(name.removeprefix("schema")))


def test_reference_into_the_root_bundle_resolves_to_its_target():
    root = {BUNDLE_STORAGE_KEY: {"schema000001": {"type": "string"}}}
    assert resolve_ref_in_bundle_of({"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"}, root) == {"type": "string"}


STORED = {"schema000001": {"type": "string"}}


@pytest.mark.parametrize(
    ("schema", "root", "expected"),
    [
        ({"type": "object"}, {BUNDLE_STORAGE_KEY: STORED}, {"type": "object", BUNDLE_STORAGE_KEY: STORED}),
        (True, {BUNDLE_STORAGE_KEY: STORED}, True),
        ({"type": "object"}, {"type": "object"}, {"type": "object"}),
        ({BUNDLE_STORAGE_KEY: {}}, {BUNDLE_STORAGE_KEY: STORED}, {BUNDLE_STORAGE_KEY: {}}),
    ],
    ids=["spliced", "boolean-schema", "root-without-bundle", "own-bundle-kept"],
)
def test_schema_with_bundle(schema, root, expected):
    assert schema_with_bundle(schema, root) == expected


def test_alias_of_a_boolean_schema_resolves_to_the_alias():
    # A boolean schema has no keywords to read, so the last object in the chain is the target.
    alias = {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000002"}
    bundled = {"schema000001": alias, "schema000002": True}
    assert resolve_bundled_ref({"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001"}, bundled) == alias


def test_bundled_root_reference_keeps_the_bundle_for_nested_references():
    stored = {
        "schema000001": {"properties": {"name": {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000002"}}},
        "schema000002": {"type": "string"},
    }
    schema = {"$ref": f"#/{BUNDLE_STORAGE_KEY}/schema000001", BUNDLE_STORAGE_KEY: stored}
    assert resolve_ref_keeping_bundle(schema) == {**stored["schema000001"], BUNDLE_STORAGE_KEY: stored}

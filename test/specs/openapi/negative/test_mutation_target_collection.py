from collections import Counter

import pytest

from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY
from schemathesis.core.transforms import deepclone
from schemathesis.specs.openapi.negative.mutations import (
    MAX_WALK_DEPTH,
    MutationTargetDescriptor,
    WalkStep,
    compute_mutation_targets,
)


def test_inline_object_yields_root_plus_property_targets():
    schema = {"type": "object", "properties": {"a": {"type": "string", "pattern": "^a$"}}}
    descriptors = compute_mutation_targets(schema)
    walks = [d.walk for d in descriptors]
    assert () in walks  # root target
    assert (WalkStep("properties", "a"),) in walks


def test_nested_object_yields_one_descriptor_per_level():
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "object", "properties": {"b": {"type": "integer", "minimum": 0}}},
        },
    }
    descriptors = compute_mutation_targets(schema)
    walks = {d.walk for d in descriptors}
    assert () in walks
    assert (WalkStep("properties", "a"),) in walks
    assert (WalkStep("properties", "a"), WalkStep("properties", "b")) in walks


def test_bundled_ref_followed_via_x_bundled():
    schema = {
        "$ref": "#/x-bundled/inner",
        BUNDLE_STORAGE_KEY: {
            "inner": {"type": "object", "properties": {"x": {"type": "string", "pattern": "^x$"}}},
        },
    }
    descriptors = compute_mutation_targets(schema)
    walks = {d.walk for d in descriptors}
    assert (WalkStep("$ref", "inner"),) in walks
    assert (WalkStep("$ref", "inner"), WalkStep("properties", "x")) in walks


def test_dag_shared_target_yields_two_descriptors():
    schema = {
        "type": "object",
        "required": ["inner", "alt_inner"],
        "properties": {
            "inner": {"$ref": "#/x-bundled/shared"},
            "alt_inner": {"$ref": "#/x-bundled/shared"},
        },
        BUNDLE_STORAGE_KEY: {
            "shared": {"type": "object", "properties": {"leaf": {"type": "string"}}},
        },
    }
    descriptors = compute_mutation_targets(schema)
    walks = {d.walk for d in descriptors}
    assert (WalkStep("properties", "inner"), WalkStep("$ref", "shared")) in walks
    assert (WalkStep("properties", "alt_inner"), WalkStep("$ref", "shared")) in walks
    assert (WalkStep("properties", "inner"), WalkStep("$ref", "shared"), WalkStep("properties", "leaf")) in walks
    assert (WalkStep("properties", "alt_inner"), WalkStep("$ref", "shared"), WalkStep("properties", "leaf")) in walks


def test_oneof_branches_each_become_a_descriptor():
    schema = {"oneOf": [{"type": "string"}, {"type": "integer"}]}
    descriptors = compute_mutation_targets(schema)
    walks = {d.walk for d in descriptors}
    assert (WalkStep("oneOf", 0),) in walks
    assert (WalkStep("oneOf", 1),) in walks


def test_compute_does_not_mutate_input():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string", "pattern": "^a$"}},
    }
    snapshot = deepclone(schema)
    compute_mutation_targets(schema)
    assert schema == snapshot


def test_external_ref_yields_no_descriptor():
    # Operators cannot negate an external `$ref`, so a descriptor there would waste a primary slot.
    schema = {"$ref": "https://example.com/Schema.json"}
    assert compute_mutation_targets(schema) == ()


def test_ref_with_sibling_constraints_yields_wrapper_descriptor():
    # OpenAPI 3.1 allows keywords beside `$ref`; constraints like `minLength` there must stay mutable.
    schema = {
        "$ref": "#/x-bundled/inner",
        "minLength": 3,
        BUNDLE_STORAGE_KEY: {"inner": {"type": "string"}},
    }
    descriptors = compute_mutation_targets(schema)
    walks = {d.walk for d in descriptors}
    assert () in walks


def test_cycle_protection_via_ancestor_stack():
    # The cycle ends the walk: its `$ref`-only wrapper yields no descriptor, while the target above it does.
    schema = {
        "$ref": "#/x-bundled/node",
        BUNDLE_STORAGE_KEY: {
            "node": {"type": "object", "properties": {"child": {"$ref": "#/x-bundled/node"}}},
        },
    }
    descriptors = compute_mutation_targets(schema)
    walks = {d.walk for d in descriptors}
    assert (WalkStep("$ref", "node"),) in walks
    assert (WalkStep("$ref", "node"), WalkStep("properties", "child")) not in walks


def test_many_definitions_referring_to_each_other_yield_every_part_once():
    names = [f"node{index}" for index in range(9)]
    children = {"type": "array", "items": {"anyOf": [{"$ref": f"#/x-bundled/{name}"} for name in names]}}
    definition = {"type": "object", "properties": {"any": {"$ref": "#/x-bundled/any"}, "children": children}}
    schema = {
        "$ref": "#/x-bundled/node0",
        BUNDLE_STORAGE_KEY: {"any": True, **{name: deepclone(definition) for name in names}},
    }
    parts = Counter()
    for descriptor in compute_mutation_targets(schema):
        *_, last_reference = (index for index, step in enumerate(descriptor.walk) if step.keyword == "$ref")
        parts[descriptor.walk[last_reference:]] += 1
    properties_step = WalkStep("properties", "children")
    assert parts == {
        (WalkStep("$ref", name), *steps): 1
        for name in names
        for steps in ((), (properties_step,), (properties_step, WalkStep("items", None)))
    }


def test_walk_terminates_at_max_depth():
    # A chain longer than MAX_WALK_DEPTH must stop at the cap without a RecursionError.
    schema: dict = {"type": "object"}
    leaf = schema
    chain_length = MAX_WALK_DEPTH + 5
    for _ in range(chain_length):
        child: dict = {"type": "object"}
        leaf["properties"] = {"x": child}
        leaf = child
    descriptors = compute_mutation_targets(schema)
    deepest = max(len(d.walk) for d in descriptors)
    assert deepest == MAX_WALK_DEPTH


def test_self_referencing_schema_yields_one_descriptor():
    schema: dict = {"type": "object", "properties": {}}
    schema["properties"]["self"] = schema
    assert compute_mutation_targets(schema) == (MutationTargetDescriptor(walk=()),)


def test_tuple_items_and_any_of_branches_become_descriptors():
    schema = {"type": "array", "items": [{"type": "string"}, {"type": "integer"}], "anyOf": [{"minItems": 1}]}
    assert compute_mutation_targets(schema) == (
        MutationTargetDescriptor(walk=()),
        MutationTargetDescriptor(walk=(WalkStep("items", 0),)),
        MutationTargetDescriptor(walk=(WalkStep("items", 1),)),
        MutationTargetDescriptor(walk=(WalkStep("anyOf", 0),)),
    )


@pytest.mark.parametrize("schema", [True, False])
def test_boolean_schema_has_no_targets(schema):
    assert compute_mutation_targets(schema) == ()


def test_bundled_ref_without_bundle_keeps_wrapper_descriptor():
    assert compute_mutation_targets({"$ref": "#/x-bundled/missing", "minLength": 1}) == (
        MutationTargetDescriptor(walk=()),
    )

import pytest

from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY
from schemathesis.specs.openapi.negative.mutations import (
    PathStep,
    WalkStep,
    compute_mutation_targets,
)


def test_materialize_inline_schema_yields_resolved_parents(materialize_targets):
    schema = {"type": "object", "properties": {"x": {"type": "string", "pattern": "^a$"}}}
    descriptors = compute_mutation_targets(schema)
    targets = materialize_targets(schema, descriptors)
    by_walk = {d.walk: target for d, target in zip(descriptors, targets, strict=True)}
    leaf = by_walk[(WalkStep("properties", "x"),)]
    assert leaf.path == (PathStep(parent=schema, keyword="properties", selector="x"),)
    assert leaf.schema is schema["properties"]["x"]


def test_materialize_bundled_ref_yields_target_dict_as_schema(materialize_targets):
    schema = {
        "$ref": "#/x-bundled/inner",
        BUNDLE_STORAGE_KEY: {"inner": {"type": "object", "properties": {"x": {"type": "string"}}}},
    }
    descriptors = compute_mutation_targets(schema)
    targets = materialize_targets(schema, descriptors)
    by_walk = {d.walk: target for d, target in zip(descriptors, targets, strict=True)}
    inner_target = by_walk[(WalkStep("$ref", "inner"),)]
    assert inner_target.schema is schema[BUNDLE_STORAGE_KEY]["inner-1"]


def test_materialize_dag_yields_targets_in_separate_copies(materialize_targets):
    schema = {
        "type": "object",
        "properties": {
            "inner": {"$ref": "#/x-bundled/shared"},
            "alt_inner": {"$ref": "#/x-bundled/shared"},
        },
        BUNDLE_STORAGE_KEY: {
            "shared": {"type": "object", "properties": {"leaf": {"type": "string"}}},
        },
    }
    descriptors = compute_mutation_targets(schema)
    targets = materialize_targets(schema, descriptors)
    leaf_targets = [
        s for d, s in zip(descriptors, targets, strict=True) if d.walk and d.walk[-1] == WalkStep("properties", "leaf")
    ]
    assert len(leaf_targets) == 2
    assert leaf_targets[0].schema is not leaf_targets[1].schema
    shared = {"type": "object", "properties": {"leaf": {"type": "string"}}}
    assert schema == {
        "type": "object",
        "properties": {
            "inner": {"$ref": "#/x-bundled/shared-1"},
            "alt_inner": {"$ref": "#/x-bundled/shared-2"},
        },
        BUNDLE_STORAGE_KEY: {"shared": shared, "shared-1": shared, "shared-2": shared},
    }


def test_materialize_skips_descriptors_when_replay_schema_diverges(materialize_targets):
    # Error feedback may reshape the schema after descriptors are recorded; a walk that no longer fits is skipped.
    descriptors_schema = {
        "type": "object",
        "properties": {
            "outer": {
                "type": "object",
                "properties": {"leaf": {"type": "string", "pattern": "^a$"}},
            }
        },
    }
    descriptors = compute_mutation_targets(descriptors_schema)
    leaf_walk = (WalkStep("properties", "outer"), WalkStep("properties", "leaf"))
    assert any(d.walk == leaf_walk for d in descriptors)

    replay_schema = {
        "type": "object",
        "properties": {"outer": {"type": "object"}},
    }
    targets = materialize_targets(replay_schema, descriptors)
    target_walks = [tuple((step.keyword, step.selector) for step in s.path) for s in targets]
    assert ("properties", "outer") in [w[-1] for w in target_walks if w]
    assert all(w[-1] != ("properties", "leaf") for w in target_walks if w)


def test_materialize_ref_with_siblings_keeps_wrapper_not_target(materialize_targets):
    # A `$ref` with a sibling `minLength` materializes to the wrapper, so dereferencing must not drop the sibling.
    schema = {
        "$ref": "#/x-bundled/inner",
        "minLength": 3,
        BUNDLE_STORAGE_KEY: {"inner": {"type": "string"}},
    }
    descriptors = compute_mutation_targets(schema)
    targets = materialize_targets(schema, descriptors)
    by_walk = {d.walk: target for d, target in zip(descriptors, targets, strict=True)}
    wrapper_target = by_walk[()]
    assert wrapper_target.schema is schema


@pytest.mark.parametrize(
    "replay_schema",
    [
        {"$ref": "#/x-bundled/inner", BUNDLE_STORAGE_KEY: {}},
        {"type": "object", "properties": {"x": {"type": "string"}}},
    ],
    ids=["missing-bundle-target", "reference-replaced-by-its-definition"],
)
def test_materialize_skips_descriptors_that_lost_their_reference(materialize_targets, replay_schema):
    descriptors_schema = {
        "$ref": "#/x-bundled/inner",
        BUNDLE_STORAGE_KEY: {"inner": {"type": "object", "properties": {"x": {"type": "string"}}}},
    }
    descriptors = compute_mutation_targets(descriptors_schema)
    assert descriptors
    # Every descriptor starts at the `$ref` to `inner`, so none survive.
    assert materialize_targets(replay_schema, descriptors) == []

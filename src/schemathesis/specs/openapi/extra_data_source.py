from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeAlias

import jsonschema_rs

from schemathesis.core import NOT_SET, deserialization
from schemathesis.core.cache import MISSING, BoundedCache
from schemathesis.core.errors import InvalidSchema, MalformedMediaType
from schemathesis.core.jsonschema import BUNDLE_STORAGE_KEY, make_validator, schema_with_bundle
from schemathesis.core.jsonschema.bundler import BundleError
from schemathesis.core.jsonschema.types import JsonSchema
from schemathesis.core.parameters import ParameterLocation, plain_str_values
from schemathesis.core.transforms import UNRESOLVABLE, format_body_key, resolve_path, split_body_key
from schemathesis.core.transport import is_success_status, response_content_type
from schemathesis.generation.meta import CoverageScenario, coverage_scenario
from schemathesis.resources import ExtraDataSource, PoolDraw, PoolPick
from schemathesis.resources.repository import ResourceInstance, ResourceRepository
from schemathesis.specs.openapi.error_feedback import _walk_to_property
from schemathesis.specs.openapi.semantic_pool import SemanticValueIndex, iter_ingestion_leaves
from schemathesis.specs.openapi.stateful.dependencies.models import (
    DependencyGraph,
    InputSlot,
    build_nested_body,
    merge_request_body,
)
from schemathesis.specs.openapi.stateful.dependencies.naming import (
    normalize_for_matching,
    referenced_values,
    trailing_path_parameter,
)
from schemathesis.specs.openapi.utils import decoded_path_values, read_from_wire

if TYPE_CHECKING:
    from random import Random

    from schemathesis.core.transport import Response
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.openapi.schemas import OpenApiOperation

RequirementKey = tuple[str, ParameterLocation, str]
DedupKey: TypeAlias = tuple[type, str | int | float | bool | None]

# A variant drawn `age` steps ago weighs `age / (age + RECENCY_DECAY_FACTOR)`.
RECENCY_DECAY_FACTOR = 3.0
# Variants tracked before the oldest are evicted.
MAX_TRACKED_VARIANTS = 10000
# A variant deleted N times weighs `SUCCESSFUL_DELETE_DECAY ** N`.
SUCCESSFUL_DELETE_DECAY = 0.3

# Operation locations whose captured variants are kept between cases; each may refer to thousands of instances.
MAX_PREPARED_LOCATIONS = 32


class VariantUsageTracker:
    """Weights variants for sampling: recent draws lower a weight until it recovers, deletions lower it for good."""

    __slots__ = ("_step", "_last_drawn", "_successful_deletes", "_maxlen", "_lock")

    def __init__(self, maxlen: int = MAX_TRACKED_VARIANTS) -> None:
        self._step = 0
        self._last_drawn: dict[str, int] = {}
        self._successful_deletes: dict[str, int] = {}
        self._maxlen = maxlen
        self._lock = threading.Lock()

    def weighted_select(self, variant_keys: list[str], random: Random) -> int | None:
        """Pick a variant index by weight, or `None` without variants."""
        n = len(variant_keys)
        if n == 0:
            return None
        with self._lock:
            weights = [self._get_weight_unlocked(k) for k in variant_keys]

        total = sum(weights)
        if total == 0:
            # Every variant was just drawn
            return random.randrange(n)

        r = random.random() * total
        cumulative = 0.0
        for i, w in enumerate(weights):
            cumulative += w
            if r < cumulative:
                return i

        return n - 1

    def get_weight(self, variant_key: str) -> float:
        """Return the current selection weight for a variant."""
        with self._lock:
            return self._get_weight_unlocked(variant_key)

    def _get_weight_unlocked(self, variant_key: str) -> float:
        """The caller must hold the lock."""
        last_step = self._last_drawn.get(variant_key)
        if last_step is None:
            recency_weight = 1.0
        else:
            age = self._step - last_step
            recency_weight = age / (age + RECENCY_DECAY_FACTOR)

        successful_deletes = self._successful_deletes.get(variant_key, 0)
        delete_weight = SUCCESSFUL_DELETE_DECAY**successful_deletes

        return recency_weight * delete_weight

    def argmax_by_weight(self, variant_keys: list[str]) -> int:
        """Return the index of the highest-weight variant; ties broken by lowest index."""
        with self._lock:
            weights = [self._get_weight_unlocked(k) for k in variant_keys]
        best_idx = 0
        best_weight = weights[0]
        for i in range(1, len(weights)):
            if weights[i] > best_weight:
                best_idx = i
                best_weight = weights[i]
        return best_idx

    def record_draw(self, variant_key: str) -> None:
        """Record that a variant was drawn, advancing the global step."""
        with self._lock:
            self._step += 1
            # Re-insert to move it to the end, keeping LRU order
            if variant_key in self._last_drawn:
                del self._last_drawn[variant_key]
            self._last_drawn[variant_key] = self._step
            while len(self._last_drawn) > self._maxlen:
                del self._last_drawn[next(iter(self._last_drawn))]

    def record_successful_delete(self, variant_key: str) -> None:
        """Lower the variant's weight for good; unlike recency, deletions never recover."""
        with self._lock:
            self._successful_deletes[variant_key] = self._successful_deletes.get(variant_key, 0) + 1


@dataclass(slots=True, frozen=True)
class ParameterRequirement:
    resource_name: str
    resource_field: str


@dataclass(slots=True)
class CapturedVariant:
    """A pool overlay deep-merged into the case body, with the captured instance behind each slot value."""

    overlay: dict[str, Any] | list[Any]
    draws: tuple[PoolDraw, ...]
    # Whether path segments can hold the values; `None` until checked.
    fits_path: bool | None = None
    _key: str | None = None

    @property
    def key(self) -> str:
        """Identity of the values, under which their use is tracked."""
        if self._key is None:
            self._key = jsonschema_rs.canonical.json.to_string(self.overlay)
        return self._key


@dataclass(slots=True, frozen=True)
class _PreparedVariants:
    """Variants for one operation location, usable while everything they were built from stays the same."""

    schema: JsonSchema
    instances: tuple[tuple[ResourceInstance, ...], ...]
    # Deleted values are only ever added, so their number tells whether they changed.
    deleted: int
    variants: list[CapturedVariant]


def _build_pool_draw(slot: InputSlot, instance: ResourceInstance, value: object) -> PoolDraw:
    return _build_pool_draw_from_requirement(
        location=slot.parameter_location,
        parameter_name=slot.parameter_name if isinstance(slot.parameter_name, str) else "",
        requirement=ParameterRequirement(resource_name=slot.resource.name, resource_field=slot.resource_field or ""),
        instance=instance,
        value=value,
    )


def _build_pool_draw_from_requirement(
    *,
    location: ParameterLocation,
    parameter_name: str,
    requirement: ParameterRequirement,
    instance: ResourceInstance,
    value: object,
) -> PoolDraw:
    return PoolDraw(
        location=location.value,
        parameter_name=parameter_name,
        resource_name=requirement.resource_name,
        resource_field=requirement.resource_field,
        source_operation=instance.source_operation,
        source_status=instance.status_code,
        source_identity=instance.identity,
        source_input=str(value) in instance.referenced,
        source_query=instance.query or None,
    )


def referenced_by(case: Case) -> frozenset[str]:
    """Values `case` sent to name existing objects, rather than the one it creates."""
    node = case.operation.schema.analysis.dependency_graph.operations.get(case.operation.label)
    created = {output.body_field for output in node.outputs if output.body_field} if node is not None else set()
    path_parameters = case.path_parameters or {}
    return frozenset(referenced_values(case.operation.path, path_parameters, case.query or {}, case.body, created))


def declared_response_schema(
    operation: APIOperation, status_code: int, content_type: str | None
) -> dict[str, Any] | None:
    """Response schema for `status_code`, or `None` when it is missing, malformed or boolean."""
    response_def = operation.responses.find_by_status_code(status_code)
    if response_def is None:
        return None
    # An unresolvable `$ref` or malformed response schema must not fail the operation when only non-schema checks run.
    try:
        schema = response_def.get_schema(content_type).schema
    except (BundleError, InvalidSchema, MalformedMediaType):
        return None
    return schema if isinstance(schema, dict) else None


def build_parameter_requirements(graph: DependencyGraph) -> dict[RequirementKey, ParameterRequirement]:
    """Index resource inputs by operation / location / parameter name."""
    requirements: dict[RequirementKey, ParameterRequirement] = {}
    for label, operation in graph.operations.items():
        for slot in operation.inputs:
            if not isinstance(slot.parameter_name, str) or slot.resource_field is None:
                continue
            key = (label, slot.parameter_location, slot.parameter_name)
            requirements[key] = ParameterRequirement(
                resource_name=slot.resource.name, resource_field=slot.resource_field
            )
    return requirements


def build_inputs_by_label(graph: DependencyGraph) -> dict[str, list[InputSlot]]:
    """Input slots by operation label, only for operations with a resource-bound slot."""
    inputs_by_label: dict[str, list[InputSlot]] = {}
    for label, operation in graph.operations.items():
        slots = [slot for slot in operation.inputs if slot.resource_field is not None]
        if slots:
            inputs_by_label[label] = slots
    return inputs_by_label


def build_created_keys_by_label(graph: DependencyGraph) -> dict[str, list[InputSlot]]:
    """Index request body fields that name what a create makes, e.g. a client-chosen `title`.

    Recorded after a 2xx like inputs, but never drawn: a create needs a fresh key.
    """
    created: dict[str, list[InputSlot]] = {}
    for label, operation in graph.operations.items():
        bound = {slot.parameter_name for slot in operation.inputs if slot.parameter_location == ParameterLocation.BODY}
        for output in operation.outputs:
            if output.body_field is not None and output.body_field not in bound:
                created.setdefault(label, []).append(
                    InputSlot(
                        resource=output.resource,
                        resource_field=output.body_field,
                        parameter_name=output.body_field,
                        parameter_location=ParameterLocation.BODY,
                    )
                )
    return created


def _build_property_validator(
    prop_schema: object, container_schema: JsonSchema, validator_cls: type
) -> jsonschema_rs.Validator | None:
    """Validator for a single property, splicing the container's `x-bundled` for `$ref` resolution."""
    if not isinstance(prop_schema, dict):
        return None
    try:
        return make_validator(schema_with_bundle(prop_schema, container_schema), validator_cls)
    except jsonschema_rs.ValidationError:
        # Malformed property schema (e.g. invalid regex, unsupported keyword combination).
        return None


@dataclass(slots=True, frozen=True)
class _VariantSlot:
    # `path` locates the value in the variant, integers for array items; `lookup_key` is its slash-joined form.
    path: tuple[str | int, ...]
    leaf_schema: JsonSchema
    requirement: ParameterRequirement

    @property
    def lookup_key(self) -> str:
        return format_body_key(self.path)


def _assemble_variant(slots: list[_VariantSlot], values_by_lookup_key: dict[str, Any]) -> dict[str, Any] | list[Any]:
    variant: dict[str, Any] | list[Any] = {}
    for slot in slots:
        if slot.lookup_key in values_by_lookup_key:
            overlay = build_nested_body(slot.path, values_by_lookup_key[slot.lookup_key])
            variant = merge_request_body(variant, overlay)
    return variant


def _variant_values_are_valid(
    variant: dict[str, Any] | list[Any],
    slots: list[_VariantSlot],
    validators: dict[str, jsonschema_rs.Validator | None],
) -> bool:
    for slot in slots:
        validator = validators.get(slot.lookup_key)
        if validator is None:
            continue
        value = resolve_path(variant, slot.path)
        if value is UNRESOLVABLE or value is None:
            continue
        if not validator.is_valid(value):
            return False
    return True


def _path_parameters_as_read(operation: APIOperation, case: Case) -> dict[str, Any]:
    """The path parameters the request contained, in their declared types.

    Coverage sends them as text, e.g. `"2"`, which would never pair with a schema declaring an integer.
    """
    return read_from_wire(operation, ParameterLocation.PATH, decoded_path_values(case.path_parameters or {}))


@dataclass(slots=True)
class OpenApiExtraDataSource(ExtraDataSource):
    """Provides extra data from captured API responses to augment parameter schemas."""

    repository: ResourceRepository
    requirements: dict[RequirementKey, ParameterRequirement]
    inputs_by_label: dict[str, list[InputSlot]]
    created_keys_by_label: dict[str, list[InputSlot]]
    usage_tracker: VariantUsageTracker
    semantic_index: SemanticValueIndex | None
    semantic_eligible_operations: frozenset[str]
    consumer_labels: frozenset[str]

    def __init__(
        self,
        repository: ResourceRepository,
        requirements: dict[RequirementKey, ParameterRequirement],
        inputs_by_label: dict[str, list[InputSlot]] | None = None,
        semantic_index: SemanticValueIndex | None = None,
        semantic_eligible_operations: frozenset[str] = frozenset(),
        created_keys_by_label: dict[str, list[InputSlot]] | None = None,
    ) -> None:
        self.repository = repository
        self.requirements = requirements
        self.inputs_by_label = inputs_by_label if inputs_by_label is not None else {}
        self.created_keys_by_label = created_keys_by_label if created_keys_by_label is not None else {}
        # Spreads single picks, so operations that run side by side get different resources.
        self.usage_tracker = VariantUsageTracker()
        self._operation_usage_trackers: dict[str, VariantUsageTracker] = {}
        self.semantic_index = semantic_index
        self.semantic_eligible_operations = semantic_eligible_operations
        # Operations whose strategies bind captured variants at build time (consumer side).
        self.consumer_labels: frozenset[str] = frozenset(key[0] for key in requirements)
        repository.track_origin(
            (requirement.resource_name, requirement.resource_field)
            for (label, location, _), requirement in requirements.items()
            if location == ParameterLocation.PATH and label.startswith("DELETE ")
        )
        # Values that have been successfully DELETEd; pool draws skip them.
        self._tombstoned: set[tuple[str, Any]] = set()
        # Operation locations that were offered captured values at least once.
        self._offered: set[tuple[str, ParameterLocation]] = set()
        self._prepared: BoundedCache = BoundedCache(maxsize=MAX_PREPARED_LOCATIONS)
        # Body fields below the top level, e.g. `data/0/groupId`, by operation label.
        self._nested_body_requirements: dict[str, list[tuple[tuple[str, ...], ParameterRequirement]]] = {}
        for (label, location, name), requirement in requirements.items():
            if location == ParameterLocation.BODY and "/" in name:
                path = tuple(split_body_key(name))
                self._nested_body_requirements.setdefault(label, []).append((path, requirement))

    def operation_usage_tracker(self, operation: APIOperation) -> VariantUsageTracker:
        """Use of captured values by one operation, as values that only others drew are still new to it."""
        tracker = self._operation_usage_trackers.get(operation.label)
        if tracker is None:
            # Workers may get here together; all of them end up with the same tracker.
            tracker = self._operation_usage_trackers.setdefault(operation.label, VariantUsageTracker())
        return tracker

    # Opaque repr so Hypothesis' argument rendering never walks the live pool that concurrent workers mutate.
    def _repr_pretty_(self, *args: Any, **kwargs: Any) -> None: ...

    def _is_tombstoned(self, resource_name: str, value: Any) -> bool:
        try:
            return (resource_name, value) in self._tombstoned
        except TypeError:  # unhashable value
            return False

    def _context_value(self, instance: ResourceInstance, name: str, requirement: ParameterRequirement) -> Any:
        # Producer and consumer may name the parent differently (`id` vs `project_id`); unbound keys match by name.
        for key, value in instance.context.items():
            bound = self.requirements.get((instance.source_operation, ParameterLocation.PATH, key))
            if bound == requirement or (bound is None and key == name):
                return value
        return None

    def _matches_context(
        self, instance: ResourceInstance, constraints: list[tuple[str, ParameterRequirement, Any]]
    ) -> bool:
        """Whether `instance` was recorded under the already chosen parents; unrecorded parents match anything."""
        return all(
            self._context_value(instance, name, requirement) in (None, value)
            for name, requirement, value in constraints
        )

    def get_captured_variants(
        self,
        *,
        operation: OpenApiOperation,
        location: ParameterLocation,
        schema: JsonSchema,
    ) -> list[CapturedVariant] | None:
        """Captured variants for the hybrid strategy, each with its provenance.

        Several requirements yield related value sets; bodies also reach nested foreign keys.
        """
        if not isinstance(schema, dict):
            return None

        properties = schema.get("properties")
        if not isinstance(properties, dict):
            # A top-level array body has no properties; its item fields are nested requirements.
            properties = {}

        slots: list[_VariantSlot] = []
        for name, prop_schema in properties.items():
            requirement = self.requirements.get((operation.label, location, name))
            if requirement is not None:
                slots.append(_VariantSlot((name,), prop_schema, requirement))
        if location == ParameterLocation.BODY:
            bound = {slot.path[0] for slot in slots}
            bundled = schema.get(BUNDLE_STORAGE_KEY)
            for path, requirement in self._nested_body_requirements.get(operation.label, ()):
                if path[0] in bound:
                    continue
                found = _walk_to_property(schema, path, bundled)
                if found is not None:
                    slots.append(_VariantSlot(*found, requirement))

        if not slots:
            return None

        key = (operation.label, location)
        instances = {
            name: self.repository.iter_instances(name)
            for name in dict.fromkeys(slot.requirement.resource_name for slot in slots)
        }
        deleted = len(self._tombstoned)
        prepared = self._prepared.get(key)
        if (
            prepared is not MISSING
            and prepared.deleted == deleted
            and len(prepared.instances) == len(instances)
            and all(before is now for before, now in zip(prepared.instances, instances.values(), strict=True))
            and prepared.schema == schema
        ):
            return prepared.variants

        variants: list[CapturedVariant]
        # Chained picks look the instances up again, which advances the turn of spec examples.
        is_reusable = True
        if len(slots) == 1:
            slot = slots[0]
            variants = [
                CapturedVariant(
                    overlay=build_nested_body(slot.path, value),
                    draws=(
                        _build_pool_draw_from_requirement(
                            location=location,
                            parameter_name=slot.lookup_key,
                            requirement=slot.requirement,
                            instance=instance,
                            value=value,
                        ),
                    ),
                )
                for value, instance in self._collect_values(slot.requirement, instances[slot.requirement.resource_name])
            ]
        else:
            variants = self._collect_object_variants(slots, location, instances)
            if not variants:
                variants = self._chain_picks(slots, location)
                is_reusable = False

        validator_cls = operation.schema.adapter.jsonschema_validator_cls
        validators = {
            slot.lookup_key: _build_property_validator(slot.leaf_schema, schema, validator_cls) for slot in slots
        }
        variants = [v for v in variants if _variant_values_are_valid(v.overlay, slots, validators)]
        if variants:
            self._offered.add(key)
            if is_reusable:
                self._prepared[key] = _PreparedVariants(
                    schema=schema, instances=tuple(instances.values()), deleted=deleted, variants=variants
                )
            return variants
        # Once offered, an empty list keeps the same draws for Hypothesis after every captured value is deleted.
        return [] if key in self._offered else None

    def _collect_object_variants(
        self,
        slots: list[_VariantSlot],
        location: ParameterLocation,
        instances_by_resource: dict[str, tuple[ResourceInstance, ...]],
    ) -> list[CapturedVariant]:
        """Collect complete value sets that preserve relationships between properties."""
        variants: list[CapturedVariant] = []
        seen: set[str] = set()
        keyed = [(slot.lookup_key, slot.requirement) for slot in slots]

        for resource_name, instances in instances_by_resource.items():
            for instance in instances:
                filled: dict[str, Any] = {}
                for lookup_key, requirement in keyed:
                    if requirement.resource_name == resource_name:
                        value = instance.data.get(requirement.resource_field)
                    else:
                        value = self._context_value(instance, lookup_key, requirement)
                    if value is None or self._is_tombstoned(requirement.resource_name, value):
                        break
                    filled[lookup_key] = value
                if len(filled) != len(slots):
                    continue
                overlay = _assemble_variant(slots, filled)
                key = jsonschema_rs.canonical.json.to_string(overlay)
                if key in seen:
                    continue
                seen.add(key)
                # Context-only slots attribute to `instance` too, as its context was captured with it.
                draws = tuple(
                    _build_pool_draw_from_requirement(
                        location=location,
                        parameter_name=lookup_key,
                        requirement=requirement,
                        instance=instance,
                        value=filled[lookup_key],
                    )
                    for lookup_key, requirement in keyed
                )
                variants.append(CapturedVariant(overlay=overlay, draws=draws, _key=key))

        return variants

    def _chain_picks(self, slots: list[_VariantSlot], location: ParameterLocation) -> list[CapturedVariant]:
        """One value set picked across resources, each pick constrained by earlier ones."""
        chosen: dict[str, Any] = {}
        constraints: list[tuple[str, ParameterRequirement, Any]] = []
        chained_draws: list[PoolDraw] = []
        for slot in slots:
            requirement = slot.requirement
            best: tuple[Any, ResourceInstance] | None = None
            for instance in self.repository.iter_instances(requirement.resource_name):
                value = instance.data.get(requirement.resource_field) if requirement.resource_name else None
                if value is None:
                    continue
                if self._is_tombstoned(requirement.resource_name, value):
                    continue
                if not self._matches_context(instance, constraints):
                    continue
                best = (value, instance)
                break
            if best is not None:
                chosen[slot.lookup_key] = best[0]
                # Only a top-level field can share its name with a path parameter; a nested one adds nothing
                # to an earlier pick of the same value.
                if len(slot.path) == 1 or not any(
                    known == requirement and value == best[0] for _, known, value in constraints
                ):
                    constraints.append((slot.lookup_key, requirement, best[0]))
                chained_draws.append(
                    _build_pool_draw_from_requirement(
                        location=location,
                        parameter_name=slot.lookup_key,
                        requirement=requirement,
                        instance=best[1],
                        value=best[0],
                    )
                )
        if not chosen:
            return []
        return [CapturedVariant(overlay=_assemble_variant(slots, chosen), draws=tuple(chained_draws))]

    def _collect_values(
        self, requirement: ParameterRequirement, instances: tuple[ResourceInstance, ...]
    ) -> list[tuple[Any, ResourceInstance]]:
        """Unique non-tombstoned values with their source instances."""
        values: list[tuple[Any, ResourceInstance]] = []
        seen: set[DedupKey] = set()

        for instance in instances:
            value = instance.data.get(requirement.resource_field, NOT_SET)
            if value is NOT_SET:
                continue
            if self._is_tombstoned(requirement.resource_name, value):
                continue

            dedup_key: DedupKey
            if isinstance(value, (str, int, float, bool)) or value is None:
                dedup_key = (type(value), value)
            else:
                try:
                    serialized = jsonschema_rs.canonical.json.to_string(value)
                    dedup_key = (type(value), serialized)
                except (TypeError, ValueError):
                    continue

            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            values.append((value, instance))

        return values

    def _pick_captured_with_provenance(
        self,
        *,
        operation: APIOperation,
        location: ParameterLocation,
        name: str,
        context_constraints: list[tuple[str, ParameterRequirement, Any]] | None = None,
    ) -> tuple[Any, ResourceInstance] | None:
        """One weighted pick from the pool and its instance.

        `context_constraints` keep draws on one parent chain; missing keys match anything, no match lifts the filter.
        """
        requirement = self.requirements[(operation.label, location, name)]
        all_candidates: list[tuple[ResourceInstance, Any]] = []
        constrained: list[tuple[ResourceInstance, Any]] = []
        for instance in self.repository.iter_instances(requirement.resource_name):
            value = instance.data.get(requirement.resource_field)
            if value is None:
                continue
            if self._is_tombstoned(requirement.resource_name, value):
                continue
            all_candidates.append((instance, value))
            if context_constraints and not self._matches_context(instance, context_constraints):
                continue
            constrained.append((instance, value))
        candidates = constrained or all_candidates
        if not candidates:
            return None
        chosen_instance, chosen_value = candidates[self._draw_index([instance for instance, _ in candidates])]
        return chosen_value, chosen_instance

    def _draw_index(self, instances: list[ResourceInstance]) -> int:
        """Index of the instance with the highest weight, recorded as drawn."""
        variant_keys = [jsonschema_rs.canonical.json.to_string(instance.data) for instance in instances]
        index = self.usage_tracker.argmax_by_weight(variant_keys)
        self.usage_tracker.record_draw(variant_keys[index])
        return index

    def pick_correlated_values(
        self,
        *,
        operation: APIOperation,
    ) -> PoolPick:
        """Values for all resource-bound slots picked together, with a draw per pool-filled slot."""
        slots: list[InputSlot] = []
        for slot in self.inputs_by_label.get(operation.label, ()):
            if slot.resource_field is None or not isinstance(slot.parameter_name, str):
                continue
            slots.append(slot)
        if not slots:
            return PoolPick()

        resource_names = dict.fromkeys(slot.resource.name for slot in slots)
        # Entries keep per-slot (instance, value), so context fields from another parent keep their provenance.
        satisfying: list[
            tuple[ResourceInstance, dict[tuple[ParameterLocation, str], tuple[ResourceInstance, Any]]]
        ] = []

        for resource_name in resource_names:
            for instance in self.repository.iter_instances(resource_name):
                filled: dict[tuple[ParameterLocation, str], tuple[ResourceInstance, Any]] = {}
                for slot in slots:
                    param_name = slot.parameter_name
                    resource_field = slot.resource_field
                    assert isinstance(param_name, str)
                    assert resource_field is not None
                    if slot.resource.name == resource_name:
                        value = instance.data.get(resource_field)
                    else:
                        value = self._context_value(
                            instance, param_name, ParameterRequirement(slot.resource.name, resource_field)
                        )
                    if value is None:
                        break
                    # Parent ids live on the child's captured context, so one instance accounts for the whole pick.
                    filled[(slot.parameter_location, param_name)] = (instance, value)
                else:
                    satisfying.append((instance, filled))

        if satisfying:
            _, chosen = satisfying[self._draw_index([instance for instance, _ in satisfying])]
            slot_by_key = {(slot.parameter_location, slot.parameter_name): slot for slot in slots}
            values = {key: value for key, (_, value) in chosen.items()}
            draws = tuple(
                _build_pool_draw(slot_by_key[key], source_instance, value)
                for key, (source_instance, value) in chosen.items()
            )
            return PoolPick(values=values, draws=draws)

        # Independent picks with chained context constraints so child resources track parent.
        values_result: dict[tuple[ParameterLocation, str], Any] = {}
        draws_result: list[PoolDraw] = []
        misses_result: list[tuple[str, str]] = []
        context_constraints: list[tuple[str, ParameterRequirement, Any]] = []
        for slot in slots:
            param_name = slot.parameter_name
            assert isinstance(param_name, str)
            picked = self._pick_captured_with_provenance(
                operation=operation,
                location=slot.parameter_location,
                name=param_name,
                context_constraints=context_constraints,
            )
            if picked is not None:
                value, source_instance = picked
                values_result[(slot.parameter_location, param_name)] = value
                draws_result.append(_build_pool_draw(slot, source_instance, value))
                assert slot.resource_field is not None
                context_constraints.append(
                    (param_name, ParameterRequirement(slot.resource.name, slot.resource_field), value)
                )
            else:
                misses_result.append((slot.parameter_location.value, param_name))
        return PoolPick(values=values_result, draws=tuple(draws_result), misses=tuple(misses_result))

    def should_record(self, *, operation: str) -> bool:
        if self.repository.descriptors_for_operation(operation):
            return True
        return self.semantic_index is not None and operation in self.semantic_eligible_operations

    def should_record_request(self, *, operation: str) -> bool:
        return operation in self.inputs_by_label or operation in self.created_keys_by_label

    def record_request(
        self,
        *,
        operation: APIOperation,
        case: Case,
        status_code: int,
    ) -> None:
        """Capture path-parameter and body-field values from a successful request."""
        slots = [*self.inputs_by_label.get(operation.label, ()), *self.created_keys_by_label.get(operation.label, ())]
        # A server accepting an oversized string says nothing about it being usable as an identifier elsewhere.
        if not slots or coverage_scenario(case) == CoverageScenario.OVERSIZED_STRING:
            return
        if case.meta is not None:
            slots = [slot for slot in slots if not case.meta.is_negative_at(slot.parameter_location)]
            if not slots:
                return
        path_parameters = _path_parameters_as_read(operation, case)
        self.repository.record_request(
            operation=operation.label,
            inputs=slots,
            case=case,
            path_parameters=path_parameters,
            status_code=status_code,
            context=path_parameters,
            identity=case.auth_identity,
            query=case.query or {},
            referenced=referenced_by(case),
        )

    def record_response(
        self,
        *,
        operation: APIOperation,
        response: Response,
        case: Case,
        origin_only: bool = False,
    ) -> None:
        """Deserialize a response and record its values for later generation."""
        # An echoed oversized string would reach later requests as an identifier.
        if coverage_scenario(case) == CoverageScenario.OVERSIZED_STRING:
            return
        # Check eligibility first, so responses the pool discards never reach a custom deserializer.
        has_descriptors = bool(self.repository.descriptors_for_operation(operation.label))
        semantic_active = (
            self.semantic_index is not None
            and operation.label in self.semantic_eligible_operations
            and is_success_status(response.status_code)
            and not origin_only
        )
        if not has_descriptors and not semantic_active:
            return
        content_type = response_content_type(response)
        if content_type is None:
            return
        context = deserialization.DeserializationContext(operation=operation, case=case)
        try:
            payload = deserialization.deserialize_response(response, content_type, context=context)
        except (TypeError, ValueError, LookupError, json.JSONDecodeError, NotImplementedError):
            return
        if has_descriptors:
            documented = operation.responses.find_by_status_code(response.status_code)
            self.repository.record_response(
                operation=operation.label,
                status_code=response.status_code,
                payload=payload,
                context=_path_parameters_as_read(operation, case),
                identity=case.auth_identity,
                query=case.query or {},
                referenced=referenced_by(case),
                # A response documented with a body refers to the returned resource; `default` usually documents errors.
                documented_status=documented.status_code
                if documented is not None
                and documented.status_code != "default"
                and declared_response_schema(operation, response.status_code, content_type) is not None
                else None,
                origin_only=origin_only,
            )
        if semantic_active:
            # Without a usable schema, fall back to a schemaless walk.
            response_schema = declared_response_schema(operation, response.status_code, content_type)
            # Normalize so a response echoing `user_id` is excluded when the path declares `userId`.
            excluded = (
                frozenset(normalize_for_matching(name) for name in case.path_parameters)
                if case.path_parameters
                else frozenset()
            )
            for leaf in iter_ingestion_leaves(response_schema, payload, excluded_names=excluded):
                self.semantic_index.add(  # type: ignore[union-attr]
                    type_token=leaf.type_token,
                    format_token=leaf.format_token,
                    pattern_hash=leaf.pattern_hash,
                    normalized_name=leaf.normalized_name,
                    value=leaf.value,
                    source_operation=operation.label,
                )

    def record_origin(self, *, operation: APIOperation, response: Response, case: Case) -> None:
        if not self.repository.tracks_origin_of(operation.label):
            return
        try:
            self.record_response(operation=operation, response=response, case=case, origin_only=True)
        except Exception:
            # A failing custom deserializer is reported when the response is recorded for later generation.
            pass

    def _deleted_resource(self, operation: APIOperation, case: Case) -> tuple[ParameterRequirement, Any] | None:
        """The resource the trailing path parameter names, even before `.json`, and the value sent for it."""
        if operation.method.lower() != "delete" or not case.path_parameters:
            return None
        name = trailing_path_parameter(re.sub(r"\.\w+$", "", operation.path.rstrip("/")))
        if name is None or name not in case.path_parameters:
            return None
        requirement = self.requirements.get((operation.label, ParameterLocation.PATH, name))
        if requirement is None:
            return None
        return requirement, case.path_parameters[name]

    def deletes_existing_data(self, *, operation: APIOperation, case: Case) -> bool:
        target = self._deleted_resource(operation, case)
        if target is None:
            return False
        requirement, value = target
        return self.repository.is_existing_data(requirement.resource_name, requirement.resource_field, value)

    def record_successful_delete(
        self,
        *,
        operation: APIOperation,
        case: Case,
    ) -> None:
        """Lower the weight of a deleted resource so DELETE spreads across resources."""
        if operation.method.lower() != "delete":
            return

        if not case.path_parameters:
            return

        # Variant keys hold only resource-linked path parameters, as captured variants do.
        resource_params = {}
        for param_name, param_value in case.path_parameters.items():
            if (operation.label, ParameterLocation.PATH, param_name) in self.requirements:
                resource_params[param_name] = param_value

        # Track deletes even when the dependency graph links no DELETE parameter to a resource.
        if not resource_params:
            resource_params = dict(case.path_parameters)

        variant_key = jsonschema_rs.canonical.json.to_string(plain_str_values(resource_params))
        self.operation_usage_tracker(operation).record_successful_delete(variant_key)

        # Tombstone and evict the deleted resource; parents stay.
        target = self._deleted_resource(operation, case)
        if target is None:
            return
        requirement, value = target
        try:
            self._tombstoned.add((requirement.resource_name, value))
        except TypeError:
            # An unhashable value (e.g. a list) is not tombstoned; eviction still runs.
            pass
        self.repository.remove_by_value(requirement.resource_name, requirement.resource_field, value)

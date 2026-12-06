from __future__ import annotations

import json
import random
from bisect import bisect_left
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from operator import itemgetter
from typing import TYPE_CHECKING
from urllib.parse import unquote

import jsonschema_rs
from hypothesis import strategies as st

from schemathesis.config._dictionaries import (
    BODY_PREFIX,
    ITEMS_SUFFIX,
    SUPPORTED_TYPE_KEYS,
    WILDCARD,
    DictionaryBinding,
    DictionaryDefinition,
    DictionaryEntry,
    EntrySchema,
    EntryValue,
    ParameterDictionaryBinding,
    coerce_entries_for_type,
    lookup_parameter,
    pair_groups,
    parse_body_path,
    parse_numeric_strings,
)
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.jsonschema import (
    BUNDLE_STORAGE_KEY,
    CANONICALIZE_DRAFT_BY_VALIDATOR,
    FANCY_REGEX_OPTIONS,
    example_is_valid,
    make_validator,
    schema_with_bundle,
    try_make_validator,
)
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue, get_type
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import format_body_path, split_body_path
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis import uniform_randoms
from schemathesis.generation.jsonschema.builder import EMPTY_STRATEGY
from schemathesis.generation.jsonschema.strategy import json_identity
from schemathesis.generation.suggestions import SOURCE_KIND
from schemathesis.generation.value import GeneratedValue, prune_overwritten_constants
from schemathesis.resources import PoolDraw, SemanticDraw
from schemathesis.transport.serialization import contains_binary

if TYPE_CHECKING:
    from schemathesis.config import GenerationConfig, ProjectConfig
    from schemathesis.core.mutations import MutationMetadata
    from schemathesis.python._constants.pool import ConstantDraw
    from schemathesis.schemas import APIOperation

# An entry index, the entry's value converted to the target's type, and whether it matches the target's schema.
EligibleEntry = tuple[int, EntryValue, bool]


def _eligible_for_mode(matches_schema: bool, mode: GenerationMode) -> bool:
    if mode is GenerationMode.POSITIVE:
        return matches_schema
    return not matches_schema


def _schema_check(schema: JsonSchema | None, validator_cls: type) -> Callable[[EntryValue], bool]:
    # `None` / non-dict schemas route only into NEGATIVE so unverified entries can't pollute positive cases.
    if schema is True:
        return lambda _: True
    if isinstance(schema, dict):
        return make_validator(schema, validator_cls).is_valid
    return lambda _: False


def _classify_entries(
    entries: tuple[tuple[int, EntryValue | EntrySchema], ...],
    matches: Callable[[EntryValue], bool],
    generation_mode: GenerationMode,
) -> tuple[EligibleEntry, ...]:
    classified: list[EligibleEntry] = []
    for entry_index, entry_value in entries:
        # A schema has no value until one is drawn.
        if isinstance(entry_value, EntrySchema):
            continue
        matches_schema = matches(entry_value)
        if _eligible_for_mode(matches_schema, generation_mode):
            classified.append((entry_index, entry_value, matches_schema))
    return tuple(classified)


# Builds the strategy for a suggested schema the way the place it is bound to generates its own values.
SchemaValues = Callable[[JsonSchemaObject], st.SearchStrategy[JsonValue]]


@dataclass(slots=True, frozen=True)
class SuggestedSchema:
    """A schema entry bound to one place, with the strategy that draws its values there."""

    entry_index: int
    values: st.SearchStrategy[JsonValue]


def _suggested_schemas(
    entries: tuple[tuple[int, EntryValue | EntrySchema], ...],
    schema_values: SchemaValues | None,
    declared: JsonSchema | None,
    validator_cls: type,
    generation_mode: GenerationMode,
) -> tuple[SuggestedSchema, ...]:
    """Schema entries that have values to draw; none without a way to build their strategies."""
    if schema_values is None:
        return ()
    schemas = []
    for entry_index, entry_value in entries:
        if isinstance(entry_value, EntrySchema):
            schema = json.loads(entry_value.text)
            # Valid cases take only values the declared schema admits too, so those are the ones to draw.
            if generation_mode.is_positive and isinstance(declared, dict):
                schema = _within(declared, schema, validator_cls) or schema
            try:
                values = schema_values(schema)
            except InvalidSchema:
                continue
            if values is not EMPTY_STRATEGY:
                schemas.append(SuggestedSchema(entry_index, values))
    return tuple(schemas)


def _within(declared: JsonSchemaObject, suggested: JsonSchemaObject, validator_cls: type) -> JsonSchemaObject | None:
    """The suggested schema narrowed to the declared one; `None` unless the two are known to share values."""
    schema: JsonSchemaObject = {"allOf": [declared, suggested]}
    try:
        canonical_schema = jsonschema_rs.canonicalize(
            schema,
            draft=CANONICALIZE_DRAFT_BY_VALIDATOR[validator_cls],
            pattern_options=FANCY_REGEX_OPTIONS,
            validate_formats=True,
        )
    except ValueError:
        return None
    return schema if canonical_schema.satisfiability() is jsonschema_rs.canonical.Satisfiability.YES else None


def _draw_schema_value(
    draw: st.DrawFn, schema: SuggestedSchema, matches: Callable[[EntryValue], bool], generation_mode: GenerationMode
) -> EligibleEntry | None:
    """An entry for a value drawn from the schema; `None` when that value cannot be used."""
    value = draw(schema.values)
    # An entry is a text or a number, like the values written in a dictionary.
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    matches_schema = matches(value)
    if _eligible_for_mode(matches_schema, generation_mode):
        return schema.entry_index, value, matches_schema
    return None


@dataclass(slots=True, frozen=True)
class DictionaryDraw:
    dictionary: str
    source_kind: str
    source_path: str | None
    entry_index: int
    operation_label: str
    parameter_location: str
    parameter_name: str
    value: EntryValue
    matches_schema: bool
    body_path: str | None = None


@dataclass(slots=True, frozen=True)
class _ResolvedBinding:
    parameter_name: str
    dictionary: DictionaryDefinition
    probability: float
    entries: tuple[tuple[int, EntryValue | EntrySchema], ...]
    # True when this binding came from `[parameters]` or `[[operations]] parameters`: the user
    # targeted a specific parameter, so a missing optional gets force-inserted on substitution.
    is_parameter_specific: bool


def resolve_parameter_bindings(
    *,
    operation: APIOperation,
    location: ParameterLocation,
    properties: dict[str, JsonSchema],
    generation_config: GenerationConfig,
) -> dict[str, _ResolvedBinding]:
    # `properties` must be the overlay's validator view so bindings can't outlive removed params.
    # Precedence: op-specific parameter > global parameter > op-specific type-wide > global type-wide.
    config: ProjectConfig = operation.schema.config
    suggestions = operation.schema.suggestions
    dictionaries = config.dictionaries
    if not dictionaries and not suggestions.dictionaries:
        return {}

    operation_config = config.operations.get_for_operation(operation)
    location_value = location.value

    # The user's bindings win over suggested values of the same kind.
    parameter_sources = (operation_config.parameters, config.parameters, *suggestions.parameters(operation.label))
    type_wide_bindings = generation_config.dictionaries

    resolved: dict[str, _ResolvedBinding] = {}
    for parameter_name, parameter_schema in properties.items():
        binding: ParameterDictionaryBinding | DictionaryBinding | None = None
        for source in parameter_sources:
            binding = _find_parameter_binding(source, parameter_name=parameter_name, location=location_value)
            if binding is not None:
                break
        ty: str | None = None
        if binding is None and type_wide_bindings:
            ty = _infer_ty(parameter_schema)
            if ty is not None:
                binding = type_wide_bindings.get(ty)
        if binding is None:
            continue

        dictionary = dictionaries.get(binding.dictionary) or suggestions.dictionaries[binding.dictionary]
        is_parameter_specific = isinstance(binding, ParameterDictionaryBinding)
        entries: tuple[tuple[int, EntryValue | EntrySchema], ...]
        if is_parameter_specific:
            # Values fetched from the API take the parameter's type, so an integer ID fills a string path parameter.
            if dictionary.source is not None:
                ty = _infer_ty(parameter_schema)
            if ty is not None:
                entries = coerce_entries_for_type(dictionary.entries, ty)
            else:
                # Values like `"424242"` or a `${VAR}` placeholder fill integer and number parameters.
                entries = parse_numeric_strings(dictionary.entries, _infer_ty(parameter_schema))
        else:
            assert ty is not None
            entries = coerce_entries_for_type(dictionary.entries, ty)

        resolved[parameter_name] = _ResolvedBinding(
            parameter_name=parameter_name,
            dictionary=dictionary,
            probability=binding.probability,
            entries=entries,
            is_parameter_specific=is_parameter_specific,
        )

    return resolved


def _find_parameter_binding(
    parameters: dict[str, object], *, parameter_name: str, location: str
) -> ParameterDictionaryBinding | None:
    value = lookup_parameter(parameters, name=parameter_name, location=location)
    if isinstance(value, ParameterDictionaryBinding):
        return value
    return None


def _infer_ty(parameter_schema: JsonSchema) -> str | None:
    if not isinstance(parameter_schema, dict) or "type" not in parameter_schema:
        return None
    return next((ty for ty in get_type(parameter_schema) if ty in SUPPORTED_TYPE_KEYS), None)


@dataclass(slots=True, frozen=True)
class PairedDictionaries:
    # The leader first, then the dictionaries whose values its entries remember.
    names: tuple[str, ...]
    probability: float
    # An entry index per dictionary in `names`, for each leader entry whose remembered values all fit.
    choices: tuple[tuple[int, ...], ...]


def pair_dictionaries(
    bound: Mapping[str, tuple[DictionaryDefinition, float, Container[int]]],
) -> list[PairedDictionaries]:
    """Bound dictionaries whose entries remember each other's values, keyed by dictionary name.

    Each dictionary comes with its binding's probability and the indices of its entries that fit where it is bound.
    """
    paired = []
    for leader, followers in pair_groups(definition for definition, _, _ in bound.values()):
        if not followers:
            continue
        _, probability, fits = bound[leader.name]
        lookups = [(follower.name, _entries_by_value(follower), bound[follower.name][2]) for follower in followers]
        choices = []
        for entry in leader.entries:
            if entry.index not in fits:
                continue
            choice = [entry.index]
            for name, by_value, follower_fits in lookups:
                # A value may repeat under other ancestors, so take the entry listed under this entry's ones.
                match = next(
                    (
                        candidate.index
                        for candidate in by_value.get(entry.origin[name], ())
                        if candidate.index in follower_fits and candidate.origin.items() <= entry.origin.items()
                    ),
                    None,
                )
                if match is None:
                    break
                choice.append(match)
            else:
                choices.append(tuple(choice))
        if choices:
            names = (leader.name, *(follower.name for follower in followers))
            paired.append(PairedDictionaries(names=names, probability=probability, choices=tuple(choices)))
    return paired


def _entries_by_value(dictionary: DictionaryDefinition) -> dict[EntryValue | EntrySchema, list[DictionaryEntry]]:
    by_value: dict[EntryValue | EntrySchema, list[DictionaryEntry]] = {}
    for entry in dictionary.entries:
        by_value.setdefault(entry.value, []).append(entry)
    return by_value


def draw_paired_entries(random: random.Random, pairs: Sequence[PairedDictionaries]) -> dict[str, int]:
    """An entry index per dictionary name, for each pair whose probability comes up."""
    drawn: dict[str, int] = {}
    for pair in pairs:
        if random.random() < pair.probability:
            drawn.update(zip(pair.names, random.choice(pair.choices), strict=True))
    return drawn


def pair_operation_dictionaries(
    operation: APIOperation,
    *,
    parameter_properties: Mapping[ParameterLocation, dict[str, JsonSchema]],
    body_schemas: Iterable[JsonSchema],
    generation_config: GenerationConfig,
    validator_cls: type,
) -> list[PairedDictionaries]:
    """Dictionaries whose values belong together in one operation, given its parameters and a body per media type.

    A case may fill any place bound to a dictionary, so a pair holds only entries that fit every such place.
    """
    config: ProjectConfig = operation.schema.config
    if not any(definition.origin for definition in config.dictionaries.values()):
        return []
    places: list[tuple[DictionaryDefinition, float, tuple[EligibleEntry, ...]]] = []
    for location, properties in parameter_properties.items():
        bindings = resolve_parameter_bindings(
            operation=operation, location=location, properties=properties, generation_config=generation_config
        )
        for name, binding in bindings.items():
            if binding.is_parameter_specific:
                eligible = _classify_entries(
                    binding.entries, _schema_check(properties.get(name), validator_cls), GenerationMode.POSITIVE
                )
                places.append((binding.dictionary, binding.probability, eligible))
    if any(_bindings_under(operation, config, BODY_PREFIX)):
        for schema in body_schemas:
            for body_binding in resolve_body_bindings(
                operation=operation, body_schema=schema, generation_config=generation_config
            ):
                # A wildcard reaches many fields, while a pair fills one.
                if WILDCARD not in split_body_path(body_binding.pointer):
                    eligible = _classify_entries(
                        body_binding.entries,
                        _schema_check(body_binding.leaf_schema, validator_cls),
                        GenerationMode.POSITIVE,
                    )
                    places.append((body_binding.dictionary, body_binding.probability, eligible))
    bound: dict[str, tuple[DictionaryDefinition, float, set[int]]] = {}
    for dictionary, probability, eligible in places:
        # A place without fitting entries never takes a paired entry, so it narrows nothing.
        if not eligible:
            continue
        fits = {entry_index for entry_index, _, _ in eligible}
        if dictionary.name in bound:
            bound[dictionary.name][2].intersection_update(fits)
        else:
            bound[dictionary.name] = (dictionary, probability, fits)
    return pair_dictionaries(bound)


def leading_dictionary_values(
    operation: APIOperation,
    *,
    parameter_properties: Mapping[ParameterLocation, dict[str, JsonSchema]],
    body_schemas: Iterable[JsonSchema],
    pairs: Sequence[PairedDictionaries],
    generation_config: GenerationConfig,
    validator_cls: type,
) -> dict[tuple[ParameterLocation, str], EntryValue]:
    """The first valid entry of each binding the user set for one parameter or body field, keyed by its place.

    Body fields are keyed by their path without the leading `/`; paired dictionaries take their first pair.
    """
    config: ProjectConfig = operation.schema.config
    paired = {name: index for pair in pairs for name, index in zip(pair.names, pair.choices[0], strict=True)}

    def first_valid(
        dictionary: DictionaryDefinition,
        entries: tuple[tuple[int, EntryValue | EntrySchema], ...],
        schema: JsonSchema | None,
    ) -> EntryValue | None:
        # Suggested values feed fuzzing only; the user's own bindings lead coverage.
        if dictionary.source_kind == SOURCE_KIND:
            return None
        eligible = _classify_entries(entries, _schema_check(schema, validator_cls), GenerationMode.POSITIVE)
        paired_index = paired.get(dictionary.name)
        for entry_index, entry_value, _ in eligible:
            if entry_index == paired_index:
                return entry_value
        return eligible[0][1] if eligible else None

    values: dict[tuple[ParameterLocation, str], EntryValue] = {}
    for location, properties in parameter_properties.items():
        bindings = resolve_parameter_bindings(
            operation=operation, location=location, properties=properties, generation_config=generation_config
        )
        for name, binding in bindings.items():
            if binding.is_parameter_specific:
                value = first_valid(binding.dictionary, binding.entries, properties.get(name))
                if value is not None:
                    values[(location, name)] = _as_sent(value, location)
    if any(_bindings_under(operation, config, BODY_PREFIX)):
        for schema in body_schemas:
            for body_binding in resolve_body_bindings(
                operation=operation, body_schema=schema, generation_config=generation_config
            ):
                value = first_valid(body_binding.dictionary, body_binding.entries, body_binding.leaf_schema)
                if value is not None:
                    values[(ParameterLocation.BODY, body_binding.pointer[1:])] = value
    return values


# A parameter location with a parameter name, or `body` with a JSON Pointer into the body.
Place = tuple[str, str]


@dataclass(slots=True)
class PairedEntries:
    """Entries drawn together for one case, by dictionary name."""

    entries: dict[str, int]
    # The place that took each dictionary's entry; other places bound to that dictionary draw on their own.
    takers: dict[str, Place] = field(default_factory=dict)

    def take(self, dictionary: str, place: Place, eligible: Sequence[EligibleEntry]) -> EligibleEntry | None:
        """The entry drawn for `dictionary`, if it is among `place`'s eligible ones, which are sorted by index."""
        entry_index = self.entries.get(dictionary)
        if entry_index is None:
            return None
        position = bisect_left(eligible, entry_index, key=itemgetter(0))
        if position == len(eligible) or eligible[position][0] != entry_index:
            return None
        if self.takers.setdefault(dictionary, place) != place:
            return None
        return eligible[position]


def _as_sent(value: EntryValue, location: ParameterLocation) -> EntryValue:
    # Path entries may be written percent-encoded, like path examples; decoded, they are sent as written
    if location == ParameterLocation.PATH and isinstance(value, str):
        return unquote(value)
    return value


def build_dictionary_overlay_strategy(
    inner: st.SearchStrategy,
    *,
    bindings: dict[str, _ResolvedBinding],
    operation_label: str,
    parameter_location: ParameterLocation,
    schema_properties: dict[str, JsonSchema],
    validator_cls: type,
    generation_mode: GenerationMode,
    schema_values: SchemaValues | None = None,
    paired: PairedEntries | None = None,
) -> st.SearchStrategy:
    # Build-time mode filter so a substitution can't silently flip the case mode chosen by `inner`.
    location_value = parameter_location.value

    eligible_per_parameter: dict[str, tuple[EligibleEntry, ...]] = {}
    # What a parameter draws from on its own: its eligible entries and its suggested schemas, each with one share.
    choices: dict[str, tuple[EligibleEntry | SuggestedSchema, ...]] = {}
    checks: dict[str, Callable[[EntryValue], bool]] = {}
    for parameter_name, binding in bindings.items():
        matches = _schema_check(schema_properties.get(parameter_name), validator_cls)
        classified = _classify_entries(binding.entries, matches, generation_mode)
        schemas = _suggested_schemas(
            binding.entries, schema_values, schema_properties.get(parameter_name), validator_cls, generation_mode
        )
        if classified or schemas:
            eligible_per_parameter[parameter_name] = classified
            choices[parameter_name] = (*classified, *schemas)
            checks[parameter_name] = matches

    if not eligible_per_parameter:
        return inner

    def record(parameter_name: str, entry_index: int, entry_value: EntryValue, matches_schema: bool) -> DictionaryDraw:
        dictionary = bindings[parameter_name].dictionary
        return DictionaryDraw(
            dictionary=dictionary.name,
            source_kind=dictionary.source_kind,
            source_path=dictionary.source_path,
            entry_index=entry_index,
            operation_label=operation_label,
            parameter_location=location_value,
            parameter_name=parameter_name,
            value=entry_value,
            matches_schema=matches_schema,
        )

    @st.composite
    def overlay(draw: st.DrawFn) -> GeneratedValue | dict[str, JsonValue]:
        produced = draw(inner)
        existing_meta: MutationMetadata | None = None
        existing_pool: tuple[PoolDraw, ...] = ()
        existing_semantic: tuple[SemanticDraw, ...] = ()
        existing_dictionary: tuple[DictionaryDraw, ...] = ()
        existing_constants: tuple[ConstantDraw, ...] = ()
        if isinstance(produced, GeneratedValue):
            value = produced.value
            existing_meta = produced.meta
            existing_pool = produced.pool_draws
            existing_semantic = produced.semantic_draws
            existing_dictionary = produced.dictionary_draws
            existing_constants = produced.constants_draws
        else:
            value = produced

        random = draw(uniform_randoms())

        new_value = dict(value)
        new_draws: list[DictionaryDraw] = []
        for parameter_name, eligible in eligible_per_parameter.items():
            binding = bindings[parameter_name]
            entry = None
            if paired is not None and binding.is_parameter_specific:
                entry = paired.take(binding.dictionary.name, (location_value, parameter_name), eligible)
            if entry is None:
                present = parameter_name in new_value
                # Type-wide fills only if the strategy already included the param; parameter-specific forces it.
                if not present and not binding.is_parameter_specific:
                    continue
                # A binding is explicit intent, so it overrides a value the resource pool put in the same slot.
                if random.random() >= binding.probability:
                    continue
                choice = draw(st.sampled_from(choices[parameter_name]))
                if isinstance(choice, SuggestedSchema):
                    entry = _draw_schema_value(draw, choice, checks[parameter_name], generation_mode)
                    if entry is None:
                        continue
                else:
                    entry = choice
            entry_index, entry_value, matches_schema = entry
            new_value[parameter_name] = _as_sent(entry_value, parameter_location)
            new_draws.append(record(parameter_name, entry_index, entry_value, matches_schema))

        if not new_draws and not isinstance(produced, GeneratedValue):
            return produced

        # Drop mutations for parameters the dictionary overwrote so attribution matches the wire.
        meta_to_return = existing_meta
        if existing_meta is not None and new_draws:
            overwritten = {draw_.parameter_name for draw_ in new_draws}
            kept = tuple(
                mutation
                for mutation in existing_meta.mutations
                if mutation.parameter is None or mutation.parameter not in overwritten
            )
            if not kept:
                meta_to_return = None
            elif len(kept) != len(existing_meta.mutations):
                meta_to_return = type(existing_meta)(mutations=kept)

        combined_draws = existing_dictionary + tuple(new_draws)
        return GeneratedValue(
            value=new_value,
            meta=meta_to_return,
            pool_draws=existing_pool,
            semantic_draws=existing_semantic,
            dictionary_draws=combined_draws,
            constants_draws=prune_overwritten_constants(existing_constants, new_value),
        )

    return overlay()


@dataclass(slots=True, frozen=True)
class _ResolvedBodyBinding:
    pointer: str
    dictionary: DictionaryDefinition
    probability: float
    entries: tuple[tuple[int, EntryValue | EntrySchema], ...]
    leaf_schema: JsonSchema
    # One flag per `*` in `pointer`: whether that array declares `uniqueItems`.
    unique_items: tuple[bool, ...]
    # Where draws are recorded: `body` and the pointer's last segment, or a location and its array parameter.
    parameter_location: str
    parameter_name: str


def resolve_body_bindings(
    *,
    operation: APIOperation,
    body_schema: JsonSchema,
    generation_config: GenerationConfig,
) -> list[_ResolvedBodyBinding]:
    # Operation-scope vetoes global entries under the same key regardless of form; unresolved paths drop.
    resolved = []
    for key, binding in _bindings_under(operation, operation.schema.config, BODY_PREFIX):
        pointer = parse_body_path(key)
        found = _resolve_pointer_binding(operation, body_schema, pointer, binding, "body", pointer.rsplit("/", 1)[-1])
        if found is not None:
            resolved.append(found)
    return resolved


def resolve_item_bindings(
    *, operation: APIOperation, location: ParameterLocation, schema: JsonSchema
) -> list[_ResolvedBodyBinding]:
    """Bindings to the items of array parameters, as pointers into the location's parameters."""
    prefix = f"{location.value}."
    resolved = []
    for key, binding in _bindings_under(operation, operation.schema.config, prefix):
        if not key.endswith(ITEMS_SUFFIX):
            continue
        name = key[len(prefix) : -len(ITEMS_SUFFIX)]
        pointer = format_body_path((name, WILDCARD))
        found = _resolve_pointer_binding(operation, schema, pointer, binding, location.value, name)
        if found is not None:
            resolved.append(found)
    return resolved


def _resolve_pointer_binding(
    operation: APIOperation,
    schema: JsonSchema,
    pointer: str,
    binding: ParameterDictionaryBinding,
    parameter_location: str,
    parameter_name: str,
) -> _ResolvedBodyBinding | None:
    found = _resolve_body_path(schema, pointer)
    if found is None:
        return None
    leaf_schema, unique_items = found
    dictionaries = operation.schema.config.dictionaries
    dictionary = dictionaries.get(binding.dictionary) or operation.schema.suggestions.dictionaries[binding.dictionary]
    # Values fetched from the API take the field's type, so an integer ID fills a string field.
    ty = _infer_ty(leaf_schema) if dictionary.source is not None else None
    entries: tuple[tuple[int, EntryValue | EntrySchema], ...]
    if ty is not None:
        entries = coerce_entries_for_type(dictionary.entries, ty)
    else:
        entries = tuple((entry.index, entry.value) for entry in dictionary.entries)
    return _ResolvedBodyBinding(
        pointer=pointer,
        dictionary=dictionary,
        probability=binding.probability,
        entries=entries,
        leaf_schema=leaf_schema,
        unique_items=unique_items,
        parameter_location=parameter_location,
        parameter_name=parameter_name,
    )


def _bindings_under(
    operation: APIOperation, config: ProjectConfig, prefix: str
) -> Iterator[tuple[str, ParameterDictionaryBinding]]:
    # An operation's entry vetoes the global one under the same key, whatever its form; the user's bindings win over
    # suggested ones.
    if not config.dictionaries and not operation.schema.suggestions.dictionaries:
        return
    operation_config = config.operations.get_for_operation(operation)
    operation_scoped_keys = {key for key in operation_config.parameters if key.startswith(prefix)}
    seen: set[str] = set()
    sources = (
        (True, operation_config.parameters),
        (False, config.parameters),
        *((False, suggested) for suggested in operation.schema.suggestions.parameters(operation.label)),
    )
    for is_operation_source, source in sources:
        for key, binding in source.items():
            if not key.startswith(prefix):
                continue
            if not is_operation_source and key in operation_scoped_keys:
                continue
            if not isinstance(binding, ParameterDictionaryBinding):
                continue
            if key in seen:
                continue
            seen.add(key)
            yield key, binding


def resolve_body_leaf_schema(schema: JsonSchema, pointer: str) -> JsonSchema | None:
    found = _resolve_body_path(schema, pointer)
    return None if found is None else found[0]


def _resolve_body_path(schema: JsonSchema, pointer: str) -> tuple[JsonSchema, tuple[bool, ...]] | None:
    # `pointer` always comes from `parse_body_path`, so it is `/`-prefixed and non-empty.
    bundled = schema.get(BUNDLE_STORAGE_KEY) if isinstance(schema, dict) else None
    if not isinstance(bundled, dict):
        bundled = {}
    found = _walk_leaf_schema(schema, split_body_path(pointer), bundled, ())
    if found is None:
        return None
    leaf, unique_items = found
    # The leaf may reference other bundled definitions, so keep them reachable for validation.
    return schema_with_bundle(leaf, schema), unique_items


def _walk_leaf_schema(
    current: JsonSchema,
    segments: list[str],
    bundled: dict[str, JsonSchema],
    visited: tuple[str, ...],
    unique: bool = False,
) -> tuple[JsonSchema, tuple[bool, ...]] | None:
    # `unique` tells whether a schema met so far at this position declares `uniqueItems`.
    if isinstance(current, dict):
        unique = unique or _declares_unique_items(current, bundled, visited)
        reference = current.get("$ref")
        if isinstance(reference, str):
            if reference in visited:
                return None
            target = bundled.get(reference.rsplit("/", 1)[-1])
            if target is None:
                return None
            return _walk_leaf_schema(target, segments, bundled, (*visited, reference), unique)
    if not segments:
        return (current, ()) if isinstance(current, (dict, bool)) else None
    if not isinstance(current, dict):
        return None
    segment, *rest = segments
    # Consuming a segment shortens the path, so re-entering a recursive reference below can't loop.
    if segment == "*":
        items = current.get("items")
        if isinstance(items, (dict, bool)):
            found = _walk_leaf_schema(items, rest, bundled, ())
            if found is not None:
                leaf, unique_items = found
                return leaf, (unique, *unique_items)
    else:
        properties = current.get("properties")
        if isinstance(properties, dict) and segment in properties:
            found = _walk_leaf_schema(properties[segment], rest, bundled, ())
            if found is not None:
                return found
    # The field may live inside a subschema, so descend combinator branches with the same path.
    for keyword in ("oneOf", "anyOf", "allOf"):
        branches = current.get(keyword)
        if isinstance(branches, list):
            for branch in branches:
                found = _walk_leaf_schema(branch, segments, bundled, visited, unique)
                if found is not None:
                    return found
    return None


def _declares_unique_items(schema: JsonSchemaObject, bundled: dict[str, JsonSchema], visited: tuple[str, ...]) -> bool:
    if schema.get("uniqueItems") is True:
        return True
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference not in visited:
        target = bundled.get(reference.rsplit("/", 1)[-1])
        if isinstance(target, dict) and _declares_unique_items(target, bundled, (*visited, reference)):
            return True
    # Every `allOf` branch applies to the same array, so `uniqueItems` in a sibling branch binds it too.
    branches = schema.get("allOf")
    return isinstance(branches, list) and any(
        isinstance(branch, dict) and _declares_unique_items(branch, bundled, visited) for branch in branches
    )


def build_body_dictionary_overlay_strategy(
    inner: st.SearchStrategy,
    *,
    bindings: list[_ResolvedBodyBinding],
    operation_label: str,
    container_schema: JsonSchema,
    validator_cls: type,
    generation_mode: GenerationMode,
    schema_values: SchemaValues | None = None,
    paired: PairedEntries | None = None,
) -> st.SearchStrategy:
    # Build-time mode filter so a substitution can't silently flip the case mode chosen by `inner`.
    eligible_per_binding: list[
        tuple[
            _ResolvedBodyBinding,
            tuple[EligibleEntry, ...],
            dict[object, list[int]],
            bool,
            tuple[SuggestedSchema, ...],
            Callable[[EntryValue], bool],
        ]
    ] = []
    for binding in bindings:
        matches = _schema_check(binding.leaf_schema, validator_cls)
        classified = _classify_entries(binding.entries, matches, generation_mode)
        schemas = _suggested_schemas(
            binding.entries, schema_values, binding.leaf_schema, validator_cls, generation_mode
        )
        if classified or schemas:
            positions: dict[object, list[int]] = {}
            for position, (_, entry_value, _) in enumerate(classified):
                positions.setdefault(json_identity(entry_value), []).append(position)
            # A pair fills one field, which a wildcard pointer is not.
            takes_pairs = paired is not None and WILDCARD not in split_body_path(binding.pointer)
            eligible_per_binding.append((binding, classified, positions, takes_pairs, schemas, matches))

    if not eligible_per_binding:
        return inner

    container_validator = try_make_validator(container_schema, validator_cls)

    def keeps_mode(body: JsonValue) -> bool:
        if generation_mode.is_positive:
            return example_is_valid(body, container_validator)
        # A body the validator cannot read keeps its entries, as the entries alone already fail their field.
        return container_validator is None or contains_binary(body) or not container_validator.is_valid(body)

    @st.composite
    def overlay(draw: st.DrawFn) -> GeneratedValue | JsonValue:
        produced = draw(inner)
        existing_meta: MutationMetadata | None = None
        existing_pool: tuple[PoolDraw, ...] = ()
        existing_semantic: tuple[SemanticDraw, ...] = ()
        existing_dictionary: tuple[DictionaryDraw, ...] = ()
        existing_constants: tuple[ConstantDraw, ...] = ()
        if isinstance(produced, GeneratedValue):
            value = produced.value
            existing_meta = produced.meta
            existing_pool = produced.pool_draws
            existing_semantic = produced.semantic_draws
            existing_dictionary = produced.dictionary_draws
            existing_constants = produced.constants_draws
        else:
            value = produced

        random = draw(uniform_randoms())
        new_draws: list[DictionaryDraw] = []
        for binding, eligible, positions, takes_pairs, schemas, matches in eligible_per_binding:
            mark = len(new_draws)
            substituted = _substitute_entries(
                value,
                split_body_path(binding.pointer),
                binding.unique_items,
                _make_replacement(
                    draw=draw,
                    random=random,
                    binding=binding,
                    eligible=eligible,
                    positions=positions,
                    schemas=schemas,
                    matches=matches,
                    generation_mode=generation_mode,
                    paired=paired if takes_pairs else None,
                    operation_label=operation_label,
                    new_draws=new_draws,
                ),
                set(),
                new_draws,
            )
            # Other keywords judge the entries in place, e.g. `contains` on their array or `enum` on its parent.
            if len(new_draws) > mark and not keeps_mode(substituted):
                del new_draws[mark:]
            else:
                value = substituted

        if not new_draws and not isinstance(produced, GeneratedValue):
            return produced

        meta_to_return = existing_meta
        if existing_meta is not None and new_draws:
            overwritten_segments = [split_body_path(draw_.body_path) for draw_ in new_draws if draw_.body_path]
            kept = tuple(
                mutation
                for mutation in existing_meta.mutations
                if not any(path_matches_pattern(mutation.path, pattern) for pattern in overwritten_segments)
            )
            if not kept:
                meta_to_return = None
            elif len(kept) != len(existing_meta.mutations):
                meta_to_return = type(existing_meta)(mutations=kept)

        combined_draws = existing_dictionary + tuple(new_draws)
        return GeneratedValue(
            value=value,
            meta=meta_to_return,
            pool_draws=existing_pool,
            semantic_draws=existing_semantic,
            dictionary_draws=combined_draws,
            constants_draws=prune_overwritten_constants(existing_constants, value),
        )

    return overlay()


def path_matches_pattern(path: tuple[str | int, ...], segments: list[str]) -> bool:
    # Match the overwritten leaf or any descendant: dropping `/user` covers `(user, email)`.
    if len(path) < len(segments):
        return False
    for part, segment in zip(path, segments, strict=False):
        if segment == "*":
            if not isinstance(part, int):
                return False
        elif part != segment:
            return False
    return True


def _make_replacement(
    *,
    draw: st.DrawFn,
    random: random.Random,
    binding: _ResolvedBodyBinding,
    eligible: tuple[EligibleEntry, ...],
    positions: dict[object, list[int]],
    schemas: tuple[SuggestedSchema, ...],
    matches: Callable[[EntryValue], bool],
    generation_mode: GenerationMode,
    # Entries drawn together for the whole case; `None` when this binding draws on its own.
    paired: PairedEntries | None,
    operation_label: str,
    new_draws: list[DictionaryDraw],
) -> Callable[[JsonValue, set[object]], JsonValue]:
    def replace(current: JsonValue, exclude: set[object]) -> JsonValue:
        # Only a field the body holds takes a paired entry, and pairs skip wildcard pointers, so it has no other
        # items to avoid.
        entry = (
            paired.take(binding.dictionary.name, ("body", binding.pointer), eligible) if paired is not None else None
        )
        if entry is None:
            if random.random() >= binding.probability:
                return current
            skipped = sorted(position for identity in exclude for position in positions.get(identity, ()))
            # Entries left to draw, then the suggested schemas, each with one share.
            left = len(eligible) - len(skipped)
            if not skipped and not schemas:
                entry = draw(st.sampled_from(eligible))
            elif left + len(schemas) > 0:
                index = draw(st.integers(0, left + len(schemas) - 1))
                if index < left:
                    # Step over the skipped entries, so large dictionaries are not scanned.
                    for position in skipped:
                        if position > index:
                            break
                        index += 1
                    entry = eligible[index]
                else:
                    entry = _draw_schema_value(draw, schemas[index - left], matches, generation_mode)
                    if entry is None or json_identity(entry[1]) in exclude:
                        return current
            else:
                return current
        entry_index, entry_value, matches_schema = entry
        new_draws.append(
            DictionaryDraw(
                dictionary=binding.dictionary.name,
                source_kind=binding.dictionary.source_kind,
                source_path=binding.dictionary.source_path,
                entry_index=entry_index,
                operation_label=operation_label,
                parameter_location=binding.parameter_location,
                parameter_name=binding.parameter_name,
                value=entry_value,
                matches_schema=matches_schema,
                body_path=binding.pointer,
            )
        )
        return entry_value

    return replace


def _substitute_entries(
    target: JsonValue,
    segments: list[str],
    unique_items: tuple[bool, ...],
    replace: Callable[[JsonValue, set[object]], JsonValue],
    exclude: set[object],
    new_draws: list[DictionaryDraw],
) -> JsonValue:
    # `exclude` holds the entries the leaves under the nearest `uniqueItems` array must not take.
    if not segments:
        return replace(target, exclude)
    head, *rest = segments
    if head != "*":
        if not isinstance(target, dict) or head not in target:
            return target
        return {**target, head: _substitute_entries(target[head], rest, unique_items, replace, exclude, new_draws)}
    if not isinstance(target, list):
        return target
    is_unique, rest_unique = unique_items[0], unique_items[1:]
    if not is_unique:
        return [_substitute_entries(item, rest, rest_unique, replace, exclude, new_draws) for item in target]
    # Each entry goes to one item at most; an item that would still equal another keeps its generated value.
    originals = [json_identity(item) for item in target]
    taken = set(originals)
    used: set[object] = set()
    items = []
    for item, original in zip(target, originals, strict=True):
        taken.discard(original)
        mark = len(new_draws)
        # An item that is the leaf itself avoids the other items' values up front.
        new_item = _substitute_entries(item, rest, rest_unique, replace, used if rest else taken, new_draws)
        identity = json_identity(new_item)
        if identity in taken:
            del new_draws[mark:]
            new_item, identity = item, original
        else:
            used.update(json_identity(draw_.value) for draw_ in new_draws[mark:])
        taken.add(identity)
        items.append(new_item)
    return items


def walk_substitute(
    target: JsonValue,
    segments: list[str],
    replace: Callable[[JsonValue], JsonValue],
    *,
    create_missing: bool = False,
) -> JsonValue:
    if not segments:
        return replace(target)
    head, *rest = segments
    if head == "*":
        if not isinstance(target, list):
            return target
        return [walk_substitute(item, rest, replace, create_missing=create_missing) for item in target]
    if isinstance(target, dict):
        if head not in target:
            # Force-insert only when the remaining path is fully scalar — a `*` in `rest` would
            # need an array of unknown length, so leave missing optional arrays untouched.
            if not create_missing or "*" in rest:
                return target
            new_dict = dict(target)
            new_dict[head] = walk_substitute({}, rest, replace, create_missing=True)
            return new_dict
        new_dict = dict(target)
        new_dict[head] = walk_substitute(target[head], rest, replace, create_missing=create_missing)
        return new_dict
    if create_missing and "*" not in segments and isinstance(target, (str, int, float, bool, type(None))):
        return walk_substitute({}, segments, replace, create_missing=True)
    return target

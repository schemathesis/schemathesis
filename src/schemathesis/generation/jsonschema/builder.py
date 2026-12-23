from __future__ import annotations

import copy
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

import jsonschema_rs
from hypothesis import strategies as st
from jsonschema_rs import canonical

from schemathesis.config import OutputConfig
from schemathesis.core.cache import MISSING
from schemathesis.core.errors import (
    InvalidRegexPattern,
    InvalidSchema,
    RejectedSchemaDefinition,
    UnsupportedSchema,
    is_regex_validation_error,
)
from schemathesis.core.jsonschema import FANCY_REGEX_OPTIONS
from schemathesis.generation._cache import schema_cache_key
from schemathesis.generation.hypothesis import canonical_form_cache, canonical_strategy_cache
from schemathesis.generation.jsonschema.context import Alphabet, FormatLengths, StrategyContext
from schemathesis.generation.jsonschema.strategy import _displayed, from_schema

if TYPE_CHECKING:
    from collections.abc import Generator

    from hypothesis.strategies import SearchStrategy

    from schemathesis.core.jsonschema.types import JsonSchema, JsonValue


# Returned for a schema with no valid values; callers compare by identity, so no other strategy needs building to check
# it.
EMPTY_STRATEGY: SearchStrategy = st.nothing()
MAX_NESTED_REFERENCES = 40


def build(
    schema: JsonSchema,
    *,
    draft: int,
    formats: dict[str, SearchStrategy],
    format_lengths: dict[str, FormatLengths] | None = None,
    alphabet: Alphabet | None = None,
    whole_floats: bool = False,
) -> SearchStrategy[JsonValue]:
    """Values valid against the schema; raises `UnsupportedSchema` when this engine does not support it fully."""
    alphabet = alphabet if alphabet is not None else Alphabet()
    try:
        schema_key = schema_cache_key(schema)
    except (TypeError, ValueError):
        schema_key = None
    # Negative generation reaches this from a `flatmap`, so the same mutated schema comes back on every draw.
    key = (schema_key, draft, id(formats), alphabet, whole_floats) if schema_key is not None else None
    result: SearchStrategy[JsonValue] | InvalidSchema | None = None
    if key is not None:
        cached = canonical_strategy_cache.get(key)
        if cached is not MISSING:
            result = cached[1]
    if result is None:
        try:
            result = _build(
                schema,
                draft=draft,
                formats=formats,
                format_lengths=format_lengths or {},
                alphabet=alphabet,
                schema_key=schema_key,
                whole_floats=whole_floats,
            )
        except InvalidSchema as exc:
            # Rejections are cached too: finding one can cost a full build, e.g. a pattern with a huge repetition count.
            result = copy.copy(exc)
        if key is not None:
            # Holding `formats` keeps its `id` from being recycled into a stale hit after the caller drops it.
            canonical_strategy_cache[key] = (formats, result)
    if isinstance(result, InvalidSchema):
        # One raise site for fresh and cached rejections, so Hypothesis sees the same failure when it replays a case.
        # Callers attach the failing operation to the error, so each raise needs its own instance.
        raise copy.copy(result)
    return result


def _build(
    schema: JsonSchema,
    *,
    draft: int,
    formats: dict[str, SearchStrategy],
    format_lengths: dict[str, FormatLengths],
    alphabet: Alphabet,
    schema_key: tuple[str, ...] | None = None,
    whole_floats: bool = False,
) -> SearchStrategy[JsonValue]:
    # The canonical form depends only on the schema and draft, so other alphabets or format maps reuse it.
    canonical_key = (schema_key, draft) if schema_key is not None else None
    canonical_schema: jsonschema_rs.CanonicalSchema
    if canonical_key is not None and (cached_form := canonical_form_cache.get(canonical_key)) is not MISSING:
        canonical_schema = cached_form
    else:
        with _reported():
            try:
                canonical_schema = jsonschema_rs.canonicalize(
                    schema,
                    draft=draft,
                    pattern_options=FANCY_REGEX_OPTIONS,
                    # Draft 2020-12 treats `format` as an annotation and drops it, which would leave a
                    # schema with `format` generating arbitrary strings on this path.
                    validate_formats=True,
                )
            except ValueError as exc:
                # A value no JSON document can hold (e.g. `datetime.date` in a dict built in Python) arrives
                # as a bare `ValueError`; the library's own error types are subclasses and stay as reported.
                if type(exc) is not ValueError:
                    raise
                raise unreadable_schema_error(exc) from None
        if canonical_key is not None:
            canonical_form_cache[canonical_key] = canonical_schema
    if canonical_schema.kind is canonical.CanonicalKind.RAW:
        raise UnsupportedSchema.from_reason(f"this schema:\n\n{_displayed(canonical_schema)}")
    # Return the empty strategy so the caller reports an unsatisfiable schema; no other engine tries.
    if canonical_schema.satisfiability() is canonical.Satisfiability.NO:
        return EMPTY_STRATEGY
    new_context = partial(
        StrategyContext,
        root=canonical_schema,
        alphabet=alphabet,
        formats=formats,
        format_lengths=format_lengths,
        # Only Draft 4 treats `1.0` as a number and not an integer.
        whole_floats=whole_floats and draft >= 6,
    )
    context = new_context()
    # Merging an `allOf` canonicalizes again, so schema errors and unsupported-schema errors can come from this block
    # too.
    with _reported():
        try:
            strategy = from_schema(canonical_schema, context)
        except RecursionError:
            # Every nested `$ref` takes several nested calls, so a long chain of them does not build at once.
            context = new_context(max_nested_references=MAX_NESTED_REFERENCES)
            strategy = from_schema(canonical_schema, context)
        if not context.cyclic:
            return strategy
        # Recursive targets build lazily, so the rest builds here, where an unsupported schema can still be reported.
        # Hypothesis also detects here a cycle where every value would be infinitely deep.
        empty = strategy.is_empty
    # The empty strategy makes the caller report an unsatisfiable schema; a strategy that fails only on a draw would
    # raise some other Hypothesis error.
    return EMPTY_STRATEGY if empty else strategy


@contextmanager
def _reported() -> Generator[None]:
    """Convert canonicalization failures into errors reported for the operation."""
    try:
        yield
    except jsonschema_rs.ValidationError as exc:
        raise _schema_error(exc) from None
    except jsonschema_rs.canonical.InvalidPattern as exc:
        raise InvalidRegexPattern(f"Failed to generate test cases for this API operation: {exc}") from None
    except jsonschema_rs.canonical.CanonicalizationError as exc:
        raise InvalidSchema(f"Failed to generate test cases for this API operation: {exc}") from None


def unreadable_schema_error(error: ValueError, *, path: str | None = None, method: str | None = None) -> InvalidSchema:
    """A schema with a value no JSON document can hold, as the error to report against the operation."""
    return InvalidSchema(f"Failed to generate test cases for this API operation: {error}", path=path, method=method)


def _schema_error(error: jsonschema_rs.ValidationError) -> InvalidSchema:
    """A schema its own draft rejects, as the error to report against the operation."""
    if is_regex_validation_error(error):
        return InvalidRegexPattern.from_jsonschema_rs_error(error)
    return RejectedSchemaDefinition.from_jsonschema_error(error, path=None, method=None, config=OutputConfig())

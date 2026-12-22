from __future__ import annotations

import difflib
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from schemathesis.config import SchemathesisWarning
from schemathesis.config._dictionaries import EntrySchema
from schemathesis.core import deserialization
from schemathesis.core.errors import InvalidSchema, MalformedMediaType
from schemathesis.core.jsonschema import make_validator, property_schemas
from schemathesis.core.jsonschema.patterns import enforced_pattern, is_valid_python_regex, normalize_regex
from schemathesis.core.jsonschema.resolver import find_unresolvable_reference
from schemathesis.core.jsonschema.types import get_type
from schemathesis.core.output import escape_surrogates
from schemathesis.core.parameters import CONCRETE_LOCATIONS
from schemathesis.core.result import Ok
from schemathesis.core.schema_analysis import SchemaWarning

if TYPE_CHECKING:
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameterSet
    from schemathesis.specs.openapi.schemas import OpenApiOperation, OpenApiSchema


@dataclass(slots=True)
class MissingDeserializerWarning(SchemaWarning):
    """Response with a structured schema but no registered deserializer."""

    operation_label: str | None
    """Label of the operation (e.g., 'GET /users'). Always set for this warning type."""

    status_code: str
    """HTTP status code for the response."""

    content_type: str
    """Media type that has no deserializer."""

    @property
    def kind(self) -> SchemathesisWarning:
        return SchemathesisWarning.MISSING_DESERIALIZER

    @property
    def message(self) -> str:
        return self.status_code

    @property
    def group(self) -> str | None:
        return self.content_type


def detect_missing_deserializers(operation: APIOperation) -> list[MissingDeserializerWarning]:
    warnings: list[MissingDeserializerWarning] = []

    for status_code, response in operation.responses.items():
        content = response.definition.get("content", {}) if response.definition else {}

        for content_type, media_type_object in content.items():
            schema = media_type_object.get("schema")
            if schema is None:
                continue

            if not any(t in ("object", "array") for t in get_type(schema)):
                continue

            try:
                # Sequences documented with `itemSchema` are read without a registered deserializer
                has_deserializer = deserialization.has_deserializer(content_type) or response.describes_item_sequence(
                    content_type
                )
            except MalformedMediaType:
                continue

            if not has_deserializer:
                warnings.append(
                    MissingDeserializerWarning(
                        operation_label=operation.label,
                        status_code=status_code,
                        content_type=content_type,
                    )
                )

    return warnings


@dataclass(slots=True)
class UnusedOpenAPIAuthWarning(SchemaWarning):
    """Configured auth scheme the schema does not declare."""

    operation_label: str | None
    """Label of the operation or None for schema-level warnings."""

    scheme_name: str
    """Name of the configured auth scheme that is unused."""

    suggestion: str | None
    """Suggested scheme name if there's a close match."""

    @property
    def kind(self) -> SchemathesisWarning:
        return SchemathesisWarning.UNUSED_OPENAPI_AUTH

    @property
    def message(self) -> str:
        if self.suggestion:
            return f"'{self.scheme_name}' - Did you mean '{self.suggestion}'?"
        return f"'{self.scheme_name}'"


@dataclass(slots=True, frozen=True)
class DictionaryMismatch:
    """A parameter binding whose entries mostly fail the parameter schema."""

    dictionary: str
    # The bound parameter, as `<location>.<name>`.
    parameter: str
    mismatched: int
    total: int
    # Validation error for the first entry that fails.
    example: str
    # Operations whose parameter schema rejects the entries, out of all operations the binding applies to.
    rejecting: int = 1
    operations: int = 1


def check_dictionary_bindings(
    operation: OpenApiOperation,
) -> Iterator[tuple[tuple[str, str], DictionaryMismatch | None]]:
    """Each binding of the operation's parameters, with a mismatch when more than half of its entries fail the schema."""
    from schemathesis.generation.dictionaries import resolve_parameter_bindings

    generation_config = operation.schema.config.generation_for(operation=operation)
    validator_cls = operation.schema.adapter.jsonschema_validator_cls
    for location in CONCRETE_LOCATIONS:
        try:
            schema = cast("OpenApiParameterSet", operation.get_parameter_set(location)).schema
        except InvalidSchema:
            continue
        properties = property_schemas(schema)
        bindings = resolve_parameter_bindings(
            operation=operation, location=location, properties=properties, generation_config=generation_config
        )
        for parameter_name, binding in bindings.items():
            validator = make_validator(properties[parameter_name], validator_cls)
            failing = [
                value
                for _, value in binding.entries
                if not isinstance(value, EntrySchema) and not validator.is_valid(value)
            ]
            parameter = f"{location.value}.{parameter_name}"
            mismatch = None
            if len(failing) * 2 > len(binding.entries):
                mismatch = DictionaryMismatch(
                    dictionary=binding.dictionary.name,
                    parameter=parameter,
                    mismatched=len(failing),
                    total=len(binding.entries),
                    example=next(validator.iter_errors(failing[0])).message,
                )
            yield (binding.dictionary.name, parameter), mismatch


@dataclass(slots=True)
class DictionaryMismatchWarning(SchemaWarning):
    """Dictionary binding whose entries mostly fail the schema of the bound parameter."""

    operation_label: str | None
    """Always None: one binding is reported once, however many operations it applies to."""

    mismatch: DictionaryMismatch

    @property
    def kind(self) -> SchemathesisWarning:
        return SchemathesisWarning.DICTIONARY_MISMATCH

    @property
    def message(self) -> str:
        mismatch = self.mismatch
        scope = ""
        if mismatch.rejecting < mismatch.operations:
            scope = f" on {mismatch.rejecting} of {mismatch.operations} operations"
        return (
            f"`{mismatch.dictionary}` bound to `{mismatch.parameter}`: {mismatch.mismatched} of {mismatch.total} "
            f"entries do not match the parameter schema{scope} and are used only in negative cases. "
            f"Example: {mismatch.example}"
        )


def detect_dictionary_mismatches(schema: OpenApiSchema) -> list[DictionaryMismatchWarning]:
    """Report each dictionary binding once per parameter when most operations it applies to reject its entries."""
    if not schema.config.dictionaries:
        return []
    operations: Counter[tuple[str, str]] = Counter()
    rejected: dict[tuple[str, str], list[DictionaryMismatch]] = {}
    for result in schema.get_all_operations():
        if not isinstance(result, Ok):
            continue
        for key, mismatch in check_dictionary_bindings(result.ok()):
            operations[key] += 1
            if mismatch is not None:
                rejected.setdefault(key, []).append(mismatch)
    return [
        DictionaryMismatchWarning(
            operation_label=None,
            mismatch=replace(mismatches[0], rejecting=len(mismatches), operations=operations[key]),
        )
        for key, mismatches in rejected.items()
        if len(mismatches) * 2 > operations[key]
    ]


def detect_unused_openapi_auth(schema: OpenApiSchema) -> list[UnusedOpenAPIAuthWarning]:
    warnings: list[UnusedOpenAPIAuthWarning] = []

    configured_schemes = schema.config.auth.all_openapi_schemes
    if not configured_schemes:
        return warnings

    security_schemes = schema.security.security_definitions

    for scheme_name in configured_schemes:
        if scheme_name not in security_schemes:
            suggestion = _find_closest_match(scheme_name, list(security_schemes.keys()))
            warnings.append(
                UnusedOpenAPIAuthWarning(operation_label=None, scheme_name=scheme_name, suggestion=suggestion)
            )

    return warnings


def _find_closest_match(value: str, candidates: list[str]) -> str | None:
    matches = difflib.get_close_matches(value, candidates, n=1, cutoff=0.6)
    return matches[0] if matches else None


@dataclass(slots=True)
class UnsupportedRegexWarning(SchemaWarning):
    """Regex pattern Schemathesis cannot use as written."""

    operation_label: str | None
    """Label of the operation (e.g., 'GET /users')."""

    pattern: str
    """The unsupported regex pattern."""

    dropped: bool
    """Whether the constraint left the schema, rather than staying in it with no value to draw for it."""

    @property
    def kind(self) -> SchemathesisWarning:
        return SchemathesisWarning.UNSUPPORTED_REGEX

    @property
    def message(self) -> str:
        pattern = escape_surrogates(self.pattern)
        if self.dropped:
            return f"Dropped `{pattern}` - generated values may not match it"
        return f"No value can be generated for `{pattern}`"


def detect_unsupported_regex(operation: APIOperation) -> list[UnsupportedRegexWarning]:
    warnings: list[UnsupportedRegexWarning] = []

    for param in operation.iter_parameters():
        try:
            raw_schema = param.raw_schema
        except InvalidSchema:
            continue
        warnings.extend(_iter_unsupported_regex(operation.label, raw_schema))

    for body in operation.body:
        warnings.extend(_iter_unsupported_regex(operation.label, body.raw_schema))

    return warnings


def _iter_unsupported_regex(operation_label: str, schema: object) -> Iterator[UnsupportedRegexWarning]:
    """Yield a warning for every pattern the schema loses, and for every one no value can be drawn for."""
    for pattern in _iter_patterns(schema):
        if enforced_pattern(pattern) is None:
            yield UnsupportedRegexWarning(operation_label=operation_label, pattern=pattern, dropped=True)
        elif not is_valid_python_regex(pattern) and normalize_regex(pattern) is None:
            yield UnsupportedRegexWarning(operation_label=operation_label, pattern=pattern, dropped=False)


def _iter_patterns(schema: Any) -> Iterator[str]:
    if isinstance(schema, dict):
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            yield pattern
        for value in schema.values():
            yield from _iter_patterns(value)
    elif isinstance(schema, list):
        for item in schema:
            yield from _iter_patterns(item)


@dataclass(slots=True)
class UnresolvableReferenceWarning(SchemaWarning):
    """Part of an operation skipped because its schema refers to a missing component."""

    operation_label: str | None
    """Label of the operation (e.g., 'GET /users')."""

    subject: str
    """The skipped part of the operation (e.g. '`query` parameter `filter`')."""

    reference: str
    """The reference that could not be followed."""

    @property
    def kind(self) -> SchemathesisWarning:
        return SchemathesisWarning.UNRESOLVABLE_REFERENCE

    @property
    def message(self) -> str:
        return f"{self.subject} - unresolvable reference `{self.reference}`"


def detect_unresolvable_references(
    operation: APIOperation, memo: dict[str, str | None] | None = None
) -> list[UnresolvableReferenceWarning]:
    """Parts of an operation skipped for an unresolvable `$ref`; a shared `memo` inspects each component once."""
    skipped: list[tuple[str, str]] = [
        (parameter.label, parameter.reference) for parameter in operation.skipped_parameters
    ]
    skipped.extend(_iter_unvalidatable_responses(operation, memo if memo is not None else {}))
    return [
        UnresolvableReferenceWarning(operation_label=operation.label, subject=subject, reference=reference)
        for subject, reference in skipped
    ]


def _iter_unvalidatable_responses(operation: APIOperation, memo: dict[str, str | None]) -> Iterator[tuple[str, str]]:
    """Yield the responses that cannot be validated, with the reference to blame."""
    for status_code, response in operation.responses.items():
        seen: set[str] = set()
        for resolver, schema in response.iter_documented_schemas():
            reference = find_unresolvable_reference(schema, resolver, memo)
            if reference is not None and reference not in seen:
                seen.add(reference)
                yield f"response `{status_code}`", reference
        for name, header in response.headers.items():
            if header.unresolvable_reference is not None:
                yield f"response `{status_code}` header `{name}`", header.unresolvable_reference

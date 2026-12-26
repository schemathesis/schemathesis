from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, cast

from schemathesis.core.errors import OperationNotFound, RefResolutionError
from schemathesis.core.jsonschema.resolver import Resolver, resolve_reference
from schemathesis.specs.openapi.operations import (
    SCHEMA_PARSING_ERRORS,
    is_parsable_operation,
    iter_path_item_operations,
    operation_reference,
    parse_operation_reference,
    resolve_path_item,
    split_operation_reference,
)

if TYPE_CHECKING:
    from schemathesis.core.transport import LowercaseHttpMethod
    from schemathesis.specs.openapi.schemas import APIOperation, OpenApiSchema
    from schemathesis.specs.openapi.types import OperationObject


@dataclass(frozen=True, slots=True)
class OperationLookupEntry:
    path: str
    method: LowercaseHttpMethod
    resolver: Resolver
    definition: OperationObject
    path_item: Mapping[str, Any]


class OperationLookup:
    """Caches operation lookups by operationId and by reference."""

    def __init__(self, schema: OpenApiSchema) -> None:
        self.schema = schema

    def entries(self) -> Collection[OperationLookupEntry]:
        return self._tables[1].values()

    def find_by_id(self, operation_id: str) -> APIOperation:
        entry = self._tables[0].get(operation_id)
        if entry is None:
            self.schema._on_missing_operation(operation_id, None, [])
        return self._make_operation(entry)

    def find_by_reference(self, reference: str) -> APIOperation:
        entry = self._tables[1].get(reference)
        if entry is None:
            entry = self._resolve_reference_entry(reference)
        return self._make_operation(entry)

    @cached_property
    def _tables(self) -> tuple[dict[str, OperationLookupEntry], dict[str, OperationLookupEntry]]:
        """Entries by `operationId` and by reference."""
        operations_by_id: dict[str, OperationLookupEntry] = {}
        operations_by_reference: dict[str, OperationLookupEntry] = {}
        root_resolver = self.schema.root_resolver
        for path, path_item in (self.schema._get_paths() or {}).items():
            if not isinstance(path_item, dict):
                continue
            try:
                resolved_resolver, resolved_path_item = resolve_path_item(root_resolver, path_item)
            except SCHEMA_PARSING_ERRORS:
                # The path itself is reported as a schema error; links between other operations still work
                continue
            if not isinstance(resolved_path_item, dict):
                continue
            for method, definition in iter_path_item_operations(resolved_path_item):
                if not is_parsable_operation(definition):
                    continue
                entry = OperationLookupEntry(
                    path=path,
                    method=method,
                    resolver=resolved_resolver,
                    definition=definition,
                    path_item=resolved_path_item,
                )
                operation_id = definition.get("operationId")
                if isinstance(operation_id, str):
                    operations_by_id[operation_id] = entry
                operations_by_reference[operation_reference(path, method)] = entry
        return operations_by_id, operations_by_reference

    def _resolve_reference_entry(self, reference: str) -> OperationLookupEntry:
        try:
            resolved_resolver, definition = resolve_reference(self.schema.root_resolver, reference)
        except RefResolutionError:
            raise OperationNotFound(f"Operation '{reference}' not found", reference) from None
        path, method = parse_operation_reference(reference)
        parent_ref, _ = split_operation_reference(reference)
        _, path_item = resolve_reference(self.schema.root_resolver, parent_ref)
        entry = OperationLookupEntry(
            path=path,
            method=cast("LowercaseHttpMethod", method),
            resolver=resolved_resolver,
            definition=definition,
            path_item=path_item,
        )
        operations_by_id, operations_by_reference = self._tables
        operations_by_reference[reference] = entry
        operations_by_reference.setdefault(operation_reference(path, method), entry)
        operation_id = definition.get("operationId") if isinstance(definition, Mapping) else None
        if isinstance(operation_id, str):
            operations_by_id.setdefault(operation_id, entry)
        return entry

    def _make_operation(self, entry: OperationLookupEntry) -> APIOperation:
        return self.schema._operations.load(entry.path, entry.method, entry.definition, entry.path_item, entry.resolver)

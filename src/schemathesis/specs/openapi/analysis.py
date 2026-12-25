from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from functools import cached_property
from typing import TYPE_CHECKING

from schemathesis.config import InferenceAlgorithm
from schemathesis.core.result import Ok
from schemathesis.core.schema_analysis import SchemaWarning
from schemathesis.resources import ExtraDataSource, ResourceRepository
from schemathesis.specs.openapi.auth_flow.models import AuthFlowSpec
from schemathesis.specs.openapi.auth_jwt import seed_pool_from_basic_auth, seed_pool_from_headers
from schemathesis.specs.openapi.extra_data_source import (
    OpenApiExtraDataSource,
    build_created_keys_by_label,
    build_inputs_by_label,
    build_parameter_requirements,
)
from schemathesis.specs.openapi.resources import build_descriptors
from schemathesis.specs.openapi.semantic_pool import SemanticValueIndex
from schemathesis.specs.openapi.stateful import dependencies
from schemathesis.specs.openapi.stateful.dependencies.layers import compute_dependency_layers
from schemathesis.specs.openapi.stateful.inference import LinkInferencer
from schemathesis.specs.openapi.warnings import (
    detect_dictionary_mismatches,
    detect_missing_deserializers,
    detect_unresolvable_references,
    detect_unsupported_regex,
    detect_unused_openapi_auth,
)

if TYPE_CHECKING:
    from schemathesis.resources import ResourceDescriptor
    from schemathesis.specs.openapi.schemas import OpenApiSchema


def _collect_semantic_eligible_operations(schema: OpenApiSchema) -> frozenset[str]:
    """Labels of operations that declare at least one successful response."""
    eligible: set[str] = set()
    for result in schema.get_all_operations():
        if not isinstance(result, Ok):
            continue
        operation = result.ok()
        for _ in operation.responses.iter_successful_responses():
            eligible.add(operation.label)
            break
    return frozenset(eligible)


class OpenAPIAnalysis:
    """Derived data for an OpenAPI schema, computed once and shared across features."""

    def __init__(self, schema: OpenApiSchema) -> None:
        self.schema = schema
        self._links_injected = False
        self._responses_unshared = False

    @cached_property
    def dependency_graph(self) -> dependencies.DependencyGraph:
        """Graph of API operations and their resource dependencies."""
        return dependencies.analyze(self.schema)

    @cached_property
    def dependency_layers(self) -> list[list[str]] | None:
        """Operation labels in layers that run in sequence, each layer in parallel; `None` without a useful ordering."""
        return compute_dependency_layers(self.dependency_graph)

    @cached_property
    def resource_descriptors(self) -> Sequence[ResourceDescriptor]:
        """Descriptors identifying resources that can be captured from API responses."""
        return build_descriptors(self.schema)

    @cached_property
    def extra_data_source(self) -> ExtraDataSource | None:
        """Captured API data for generation; `None` when no operation has anything to capture or feed."""
        descriptors = self.resource_descriptors
        requirements = build_parameter_requirements(self.dependency_graph)
        inputs_by_label = build_inputs_by_label(self.dependency_graph)
        created_keys_by_label = build_created_keys_by_label(self.dependency_graph)
        semantic_eligible = _collect_semantic_eligible_operations(self.schema)
        if not descriptors and not inputs_by_label and not created_keys_by_label and not semantic_eligible:
            return None
        repository = ResourceRepository(descriptors)
        self._populate_from_response_examples(repository)
        headers = self.schema.config.headers_for()
        basic_auth = self.schema.config.auth.basic
        if headers:
            seed_pool_from_headers(repository, headers, requirements.values())
        if basic_auth is not None:
            seed_pool_from_basic_auth(repository, basic_auth, requirements.values())
        return OpenApiExtraDataSource(
            repository=repository,
            requirements=requirements,
            inputs_by_label=inputs_by_label,
            created_keys_by_label=created_keys_by_label,
            semantic_index=SemanticValueIndex() if semantic_eligible else None,
            semantic_eligible_operations=semantic_eligible,
        )

    def _populate_from_response_examples(self, repository: ResourceRepository) -> None:
        """Pre-populate the resource pool with examples from response schemas."""
        for result in self.schema.get_all_operations():
            if not isinstance(result, Ok):
                continue
            operation = result.ok()
            if not repository.descriptors_for_operation(operation.label):
                continue
            for response in operation.responses.iter_successful_responses():
                # Wildcard statuses like "2XX" rarely have useful examples
                if not response.status_code.isdigit():
                    continue
                status_code = int(response.status_code)
                for _name, example_value in response.iter_examples():
                    repository.record_response(
                        operation=operation.label,
                        status_code=status_code,
                        payload=example_value,
                        from_example=True,
                        documented_status=response.status_code,
                    )

    @cached_property
    def auth_flow(self) -> AuthFlowSpec | None:
        """Detected sign-up and login flow, or `None` when no flow matches."""
        from schemathesis.specs.openapi.auth_flow.detection import detect_auth_flow

        return detect_auth_flow(self.schema)

    @cached_property
    def inferencer(self) -> LinkInferencer:
        """Link inferencer for runtime operation matching via URL routing."""
        return LinkInferencer.from_schema(self.schema)

    def should_inject_links(self) -> bool:
        return (
            self.schema.config.phases.stateful.enabled
            and self.schema.config.phases.stateful.inference.is_algorithm_enabled(
                InferenceAlgorithm.DEPENDENCY_ANALYSIS
            )
            and not self._links_injected
        )

    def inject_links(self) -> int:
        """Inject inferred links and return their count; 0 when links were already injected."""
        if self._links_injected:
            return 0
        injected = dependencies.inject_links(self.schema)
        self._links_injected = True
        return injected

    def unshare_responses(self) -> None:
        """Give each operation its own copy of every response definition it shares with other operations."""
        if not self._responses_unshared:
            dependencies.unshare_responses(self.schema)
            self._responses_unshared = True

    def iter_warnings(self) -> Iterator[SchemaWarning]:
        for warnings in self._operation_warnings.values():
            yield from warnings
        yield from self._schema_warnings

    @cached_property
    def _operation_warnings(self) -> Mapping[str, Sequence[SchemaWarning]]:
        """Collect operation-level warnings."""
        warnings_map: dict[str, list[SchemaWarning]] = defaultdict(list)
        # Reference targets are shared between operations, so their verdicts are computed once.
        reference_memo: dict[str, str | None] = {}
        for result in self.schema.get_all_operations():
            if isinstance(result, Ok):
                operation = result.ok()
                for warning in detect_missing_deserializers(operation):
                    warnings_map[operation.label].append(warning)
                for regex_warning in detect_unsupported_regex(operation):
                    warnings_map[operation.label].append(regex_warning)
                for reference_warning in detect_unresolvable_references(operation, reference_memo):
                    warnings_map[operation.label].append(reference_warning)
        return warnings_map

    @cached_property
    def _schema_warnings(self) -> Sequence[SchemaWarning]:
        """Collect schema-level warnings."""
        return [*detect_unused_openapi_auth(self.schema), *detect_dictionary_mismatches(self.schema)]

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

from schemathesis.specs.graphql.handles import Handle, SchemaIndex
from schemathesis.specs.graphql.stateful._discovery import discover_handles
from schemathesis.specs.graphql.stateful._rules import iter_operation_summaries
from schemathesis.specs.graphql.stateful._transitions import build_transitions

if TYPE_CHECKING:
    from schemathesis.generation.stateful.control import BundleTransitions
    from schemathesis.specs.graphql.schemas import GraphQLSchema
    from schemathesis.specs.graphql.stateful._rules import _OperationSummary


class GraphQLAnalysis:
    """Lazy, per-schema cache of inference results used across stateful and statistic paths."""

    def __init__(self, schema: GraphQLSchema) -> None:
        self.schema = schema

    @cached_property
    def handles(self) -> set[Handle]:
        """Producer handles that lead to bundle creation."""
        return discover_handles(self.schema.client_schema, self.schema_index)

    @cached_property
    def schema_index(self) -> SchemaIndex:
        return SchemaIndex(self.schema.client_schema)

    @cached_property
    def summaries(self) -> list[_OperationSummary]:
        """Operation summaries for selected (non-filtered) Query/Mutation fields."""
        return list(iter_operation_summaries(self.schema, self.handles, self.schema_index))

    @cached_property
    def transitions(self) -> BundleTransitions:
        """Producer-to-consumer transition graph used by the state machine controller."""
        return build_transitions(self.summaries, self.handles, self.schema_index)

    @property
    def transition_count(self) -> int:
        """Number of inferred transitions between selected operations."""
        return sum(len(transitions.outgoing) for transitions in self.transitions.operations.values())

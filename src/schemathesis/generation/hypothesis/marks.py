from __future__ import annotations

from typing import TYPE_CHECKING

from schemathesis.core.marks import Mark

if TYPE_CHECKING:
    from schemathesis.core.errors import InvalidSchema
    from schemathesis.generation.drivers import GenerationProblems
    from schemathesis.schemas import APIOperation

ExamplesProblemsMark: Mark[GenerationProblems] = Mark(attr_name="examples_problems")
UnserializablePayloadMark: Mark[list[str]] = Mark(attr_name="unserializable_payload")
MissingPathParametersMark: Mark[InvalidSchema] = Mark(attr_name="missing_path_parameters")
ApiOperationMark: Mark[APIOperation] = Mark(attr_name="api_operation")

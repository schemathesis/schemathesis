"""Explanations of why no request message can be generated."""

from __future__ import annotations

from typing import TYPE_CHECKING

import jsonschema_rs

from schemathesis.core.transforms import decode_pointer_segment
from schemathesis.generation.hypothesis.reporting import locate_unsatisfiable
from schemathesis.generation.jsonschema.builder import EMPTY_STRATEGY
from schemathesis.specs.grpc.converter import json_fields, message_schema
from schemathesis.specs.grpc.formats import message_values

if TYPE_CHECKING:
    from google.protobuf.descriptor import Descriptor


def unsatisfiable_reason(input_type: Descriptor) -> str | None:
    """The message, and the field when known, whose rules no value satisfies; `None` when `input_type` has values."""
    schema = message_schema(input_type).schema
    if message_values(schema) is not EMPTY_STRATEGY:
        return None
    message = input_type
    # A message that always contains itself has no finite value, and no single place is to blame.
    segments = (locate_unsatisfiable(schema, jsonschema_rs.Draft202012) or "").split("/")[1:]
    if segments[:1] == ["$defs"]:
        message = input_type.file.pool.FindMessageTypeByName(segments[1])
        segments = segments[2:]
    if segments[:1] == ["properties"]:
        field = json_fields(message)[decode_pointer_segment(segments[1])]
        return f"No value satisfies the validation rules of field `{field.name}` in message `{message.full_name}`"
    return f"No `{message.full_name}` message satisfies its required fields and validation rules"

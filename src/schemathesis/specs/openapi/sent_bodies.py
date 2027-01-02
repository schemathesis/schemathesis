"""What servers read from request bodies as they are sent."""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from email.parser import BytesParser
from email.policy import HTTP
from itertools import chain
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs

from schemathesis.core import NOT_SET, media_types
from schemathesis.core.jsonschema import (
    make_validator,
    resolve_ref_in_own_bundle,
    resolve_ref_keeping_bundle,
)
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue, as_object_schema, declared_types
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import to_wire_text
from schemathesis.specs.openapi.sent_parameters import (
    deep_object_member,
    merge_bracketed_names,
    names_of_members,
    property_rules,
    read_object,
    sends_undeclared_members_apart,
    sent_parameter_reads_as_valid,
    without_property_rules,
)
from schemathesis.specs.openapi.serialization import inner_array_separator
from schemathesis.specs.openapi.utils import (
    array_separator,
    coerce_wire_string,
    is_binary_format,
    parameter_types,
    parse_json_or_text,
    sent_text_is_valid,
    wire_items_are_valid,
    xml_null_readings,
)

if TYPE_CHECKING:
    import jsonschema_rs

    from schemathesis.specs.openapi.adapter.parameters import OpenApiBody

_STRUCTURED_TYPES = ("object", "array")
# The validator takes only finite numbers, so this one stands for `nan` and `1e400`; it is not a valid integer.
_LARGE_FRACTION = 2.0**52 - 0.5


def sent_body_reads_as_valid(
    body: OpenApiBody | None,
    value: object,
    media_type: str,
    *,
    content: str | bytes | Iterable[bytes] | None,
    content_type: str,
) -> bool:
    """Whether servers may read a valid body from what is sent for `value`, e.g. for a number sent as `text/plain`.

    `content` and `content_type` are the body and the `Content-Type` header of the request.
    """
    if media_types.is_sent_as_text_parts(media_types.parse(media_type)) or media_type == "application/octet-stream":
        return _text_reads_as_valid(body, value, media_type)
    if body is None:
        return False
    if media_types.is_positional_multipart(media_type):
        return _has_no_parts(content, content_type) and _accepts(body, [])
    is_urlencoded = media_types.is_form_urlencoded(media_type)
    if is_form_without_fields(value, media_type):
        if not is_urlencoded:
            return _accepts(body, {})
        # It goes out as text a server reads as fields, e.g. `[]` as one empty field.
        value = {}
    elif is_urlencoded and isinstance(value, str):
        value = {}
    fields = parse_form_fields(content, media_type, content_type)
    if not isinstance(value, dict) or fields is None:
        return False
    if is_urlencoded:
        return _urlencoded_form_reads_as_valid(body, cast("Mapping[str, Sequence[str]]", fields))
    return _multipart_form_reads_as_valid(body, value, fields)


def body_readings(value: JsonValue, schema: JsonSchema, media_type: tuple[str, str] | None) -> Iterator[JsonValue]:
    """Values servers may read from a JSON sequence or an XML body; for other media types, the value itself."""
    yield value
    if media_type is None:
        return
    if media_types.is_json_sequence_parts(media_type):
        if not isinstance(value, list):
            # A single record is also a one-item array.
            yield [value]
    elif media_types.is_xml_parts(media_type):
        yield from xml_null_readings(value, schema)


def readings_of_any_body(schema: JsonSchemaObject, media_type: str) -> list[JsonSchemaObject]:
    """Values servers may read from any content of a media type that cannot carry every JSON value."""
    # A schema without a type accepts any text, but usually describes an object.
    types = declared_types(resolve_ref_keeping_bundle(schema)) or ()
    text: list[JsonSchemaObject] = [{"type": "string"}] if "string" in types else []
    if is_binary_format(schema) or media_types.is_xml_lenient(media_type):
        return text
    if media_types.is_form_urlencoded(media_type):
        return [*text, {"type": "object", "additionalProperties": {"type": "string"}}]
    if media_types.is_json_sequence(media_type) and "array" in types:
        # A non-array value goes out as one record, which may read as a one-item array.
        return [{"type": "array"}]
    return []


def is_form_without_fields(value: object, media_type: str) -> bool:
    """Whether a form body has no named fields to send, e.g. a top-level array."""
    # Bytes go out verbatim and may already be a complete form.
    if value is NOT_SET or isinstance(value, (dict, bytes)):
        return False
    if media_types.is_form_urlencoded(media_type):
        # Text goes out verbatim as an encoded form.
        return not isinstance(value, str)
    return media_types.parse(media_type) == ("multipart", "form-data")


def parse_form_fields(
    content: str | bytes | Iterable[bytes] | None, media_type: str, content_type: str
) -> Mapping[str, Sequence[str | None]] | None:
    """Field values in a sent form body; `None` marks a typed value, sent neither as plain text nor as a file."""
    if content is None and media_types.is_form_urlencoded(media_type):
        # A form without fields is sent as an empty body.
        return {}
    if isinstance(content, str):
        content = content.encode()
    if not isinstance(content, bytes):
        return None
    if media_types.is_form_urlencoded(media_type):
        return parse_qs(content.decode("ascii", errors="replace"), keep_blank_values=True)
    if media_types.parse(media_type) != ("multipart", "form-data"):
        return None
    message = BytesParser(policy=HTTP).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + content)
    fields: dict[str, list[str | None]] = {}
    for part in message.iter_parts():
        # The encoder names every part.
        name = cast(str, part.get_param("name", header="content-disposition"))
        text = None
        payload = part.get_payload(decode=True)
        # Parts with their own content type are typed values; files, marked by a filename, reach the server as is.
        if isinstance(payload, bytes) and (part.get_filename() is not None or "content-type" not in part):
            # Servers decode form text leniently, replacing bytes that are not valid UTF-8.
            text = payload.decode(errors="replace")
        fields.setdefault(name, []).append(text)
    return fields


def form_array_reads_as_valid(
    parameter: JsonSchemaObject, texts: Sequence[str | None], validator: jsonschema_rs.Validator
) -> bool:
    """Whether a Swagger 2.0 form array, split as its `collectionFormat` says, fits the `property_rules` of the form."""
    name = parameter["name"]
    # These arrays are never sent as typed parts.
    texts = cast("list[str]", texts)

    def is_valid(value: object) -> bool:
        return validator.is_valid({name: value})

    separator = array_separator(parameter, ParameterLocation.BODY)
    items = texts if separator is None else texts[0].split(separator)
    # `allowEmptyValue` accepts a blank text as is.
    return is_valid(texts[0]) or wire_items_are_valid(
        items, is_valid, parameter, inner_separator=inner_array_separator(parameter)
    )


def _may_be_valid_form_array(
    parameter: JsonSchemaObject, texts: Sequence[str | None], validator: jsonschema_rs.Validator
) -> bool:
    name = parameter["name"]
    # A blank text may also be read as an empty array.
    return form_array_reads_as_valid(parameter, texts, validator) or (texts == [""] and validator.is_valid({name: []}))


def _accepts(body: OpenApiBody, value: object) -> bool:
    try:
        return body.is_valid(value)
    except ValueError:
        # A schema no validator loads, e.g. one holding YAML `!!binary` values, leaves validity unknown.
        return False


def _text_reads_as_valid(body: OpenApiBody | None, value: object, media_type: str) -> bool:
    """Whether a body sent as text reads as a value its schema accepts, e.g. `118` for a string with `maxLength: 3`."""
    # Raw bytes have no text reading to validate.
    if media_type == "application/octet-stream" or isinstance(value, bytes) or body is None:
        return True
    types = parameter_types(body.validation_schema)
    # Whether a server parses text into an object or array is unknown, so any text may be read as valid.
    if any(name in _STRUCTURED_TYPES for name in types):
        return True
    try:
        return sent_text_is_valid(to_wire_text(value), body.is_valid, types)
    except ValueError:
        # A schema no validator loads leaves validity unknown.
        return True


def _has_no_parts(content: object, content_type: str) -> bool:
    """Whether a multipart document holds only its closing delimiter, which a server reads as the empty array."""
    headers = f"Content-Type: {content_type}\r\n\r\n".encode()
    boundary = BytesParser(policy=HTTP).parsebytes(headers).get_boundary()
    return isinstance(content, bytes) and content.strip() == f"--{boundary}--".encode()


def _multipart_form_reads_as_valid(
    body: OpenApiBody, value: dict[str, object], fields: Mapping[str, Sequence[str | None]]
) -> bool:
    """Whether a multipart form satisfies its schema as the server reads the fields sent."""
    try:
        validator_cls = body.adapter.jsonschema_validator_cls
        schema = as_object_schema(body.optimized_schema)
        fields_validator = make_validator(property_rules(schema), validator_cls)
        properties = resolve_ref_in_own_bundle(schema).get("properties", {})
        arrays = body.form_arrays
        # A field missing from the wire was never received; empty lists and objects send nothing at all.
        # Multipart escapes some characters in part names, so a field may be sent under another name.
        sent: dict[str, object] = {
            name: item
            for name, item in value.items()
            if name not in fields and name not in arrays and item not in ([], {})
        }
        for name, texts in fields.items():
            if None in texts:
                # Typed parts are not plain text, so they keep the generated value.
                if name in value:
                    sent[name] = value[name]
                continue
            if name in arrays:
                if not _may_be_valid_form_array(arrays[name], texts, fields_validator):
                    return False
                sent[name] = texts
                continue
            if deep_object_member(name, properties) is not None:
                # Object members are read as in a query: the text sent, or the repeated value that fits the member.
                sent[name] = texts[0] if len(texts) == 1 else list(texts)
                continue
            sent[name] = _fitting_reading(cast("Sequence[str]", texts), name, fields_validator)
        instance = merge_bracketed_names(sent, properties, validator_cls, schema)
        # Arrays are already checked as split text.
        return make_validator(without_property_rules(schema, arrays), validator_cls).is_valid(instance)
    except Exception:
        # Schemas the validator cannot read - can't tell whether the sent body is valid
        return False


def _urlencoded_form_reads_as_valid(body: OpenApiBody, fields: Mapping[str, Sequence[str]]) -> bool:
    """Whether an urlencoded form satisfies its schema, with each declared field read like a query parameter."""
    try:
        validator_cls = body.adapter.jsonschema_validator_cls
        schema = as_object_schema(body.optimized_schema)
        fields_validator = make_validator(property_rules(schema), validator_cls)
        declared, arrays = body.urlencoded_fields, body.form_arrays
        texts = {name: items[0] if len(items) == 1 else list(items) for name, items in fields.items()}
        sent: dict[str, object] = {}
        valid = arrays.keys() & fields.keys()
        for name in valid:
            if not _may_be_valid_form_array(arrays[name], fields[name], fields_validator):
                return False
            sent[name] = fields[name]
        others = fields.keys() - declared.keys() - valid
        for name, field in declared.items():
            members = names_of_members(field, others)
            field_texts = {key: texts[key] for key in (name, *members) if key in texts}
            if not field_texts:
                continue
            reads_as_valid = sent_parameter_reads_as_valid(field, field_texts)
            if reads_as_valid is False:
                return False
            if reads_as_valid:
                valid.add(name)
            others -= members
            if name in fields:
                sent[name] = _fitting_reading(fields[name], name, fields_validator)
            else:
                sent[name] = read_object(field, field_texts)
        forms = [
            {
                **sent,
                **{name: _fitting_reading(fields[name], name, fields_validator) for name in others},
            }
        ]
        if others:
            # An object that allows undeclared members sends them under their own names, like fields of the form.
            undeclared = {name: texts[name] for name in others}
            forms += [
                {**sent, name: read_object(field, texts, undeclared)}
                for name, field in declared.items()
                if sends_undeclared_members_apart(field)
            ]
        validator = make_validator(without_property_rules(schema, valid), validator_cls)
        return any(validator.is_valid(form) for form in forms)
    except Exception:
        # Schemas the validator cannot read - can't tell whether the sent body is valid
        return False


def _fitting_reading(texts: Sequence[str], name: str, validator: jsonschema_rs.Validator) -> object:
    """The first reading of a field its schema accepts: servers read one of them, parsed into the declared type."""
    by_text = [_text_readings(text) for text in texts]
    # Each array item is sent as its own field, and servers read all items alike.
    arrays = [list(items) for items in zip(*by_text, strict=True)]
    readings = [*chain.from_iterable(by_text), *arrays]
    return next((item for item in readings if validator.is_valid({name: item})), readings[0])


def _text_readings(text: str) -> list[object]:
    """The ways a server may read a form field: as text, as JSON, or as a number or boolean like `05` or `yes`.

    Every text has the same number of readings, in the same order, so array items can be read alike.
    """
    parsed = parse_json_or_text(text)
    number = coerce_wire_string(text, ["integer", "number"])
    if isinstance(number, float) and not math.isfinite(number):
        number = math.copysign(_LARGE_FRACTION, number)
    boolean = coerce_wire_string(text, ["boolean"])
    return [text, parsed, parsed if number is None else number, parsed if boolean is None else boolean]

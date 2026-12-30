from __future__ import annotations

from typing import TYPE_CHECKING, Any

from schemathesis.core.file_samples import file_extension
from schemathesis.core.media_types import is_form, is_multipart
from schemathesis.transport.multipart import is_sent_as_file
from schemathesis.transport.serialization import Binary

if TYPE_CHECKING:
    from schemathesis.schemas import APIOperation


def prepare_multipart_v2(
    operation: APIOperation,
    form_data: dict[str, Any],
    media_type: str,
    selected_content_types: dict[str, str] | None = None,
) -> tuple[list[tuple[str, Any]] | None, dict[str, Any] | None]:
    files: list[tuple[str, Any]] = []
    data: dict[str, Any] = {}
    selected = selected_content_types or {}
    sends_multipart = any(
        is_form(content_type) and is_multipart(content_type)
        for content_type in operation.schema.get_request_payload_content_types(operation)
    )

    known_fields: dict[str, dict[str, Any]] = {}
    for parameter in operation.body:
        schema = parameter.resolved_schema
        if schema is not None:
            known_fields.update(schema.get("properties", {}))

    def add_part(name: str, value: Any, is_file: bool) -> None:
        content_type = selected.get(name)
        for item in value if isinstance(value, list) else [value]:
            # Only file fields have a filename; servers read parts without one as plain form fields.
            filename = _filename(name, item) if is_file else None
            if content_type:
                files.append((name, (filename, item, content_type)))
            else:
                files.append((name, (filename, item)))

    for name, value in form_data.items():
        parameter_schema = known_fields.get(name)
        is_file = isinstance(parameter_schema, dict) and (
            parameter_schema.get("type") == "file" or is_sent_as_file(parameter_schema)
        )
        if is_file or sends_multipart or parameter_schema is None:
            add_part(name, value, is_file)
        else:
            data[name] = value
    return files or None, data or None


def _filename(name: str, value: object) -> str:
    """Field name plus the extension of the file format `value` holds, so servers can pick a decoder."""
    data = value.data if isinstance(value, Binary) else value
    extension = file_extension(data) if isinstance(data, bytes) else None
    return f"{name}.{extension}" if extension else name


def prepare_multipart_v3(
    operation: APIOperation,
    form_data: dict[str, Any],
    media_type: str,
    selected_content_types: dict[str, str] | None = None,
) -> tuple[list[tuple[str, Any]] | None, dict[str, Any] | None]:
    files: list[tuple[str, Any]] = []
    body_param = operation.get_body_for_media_type(media_type)
    fields = body_param.form_fields if body_param is not None else {}
    for name, value in form_data.items():
        field = fields.get(name)
        content_type = None
        if selected_content_types and name in selected_content_types:
            content_type = selected_content_types[name]
        elif body_param:
            content_type = next(iter(body_param.get_property_content_types(name)), None)

        if isinstance(value, list):
            items, is_file = value, field is not None and field.holds_files
        else:
            items, is_file = [value], field is not None and field.is_file
        declared = body_param.get_property_filename(name) if body_param and is_file else None
        for item in items:
            filename = (declared or _filename(name, item)) if is_file else None
            files.append((name, (filename, item, content_type) if content_type else (filename, item)))
    return files or None, None

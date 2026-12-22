from __future__ import annotations

import base64
import json
import sys
import uuid
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from io import StringIO
from pathlib import Path
from types import TracebackType
from typing import IO, TYPE_CHECKING, Any

from schemathesis.core import NOT_SET
from schemathesis.core.failures import Failure
from schemathesis.core.output.sanitization import sanitize_headers, sanitize_query, sanitize_url, sanitize_value
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.result import Err, Ok
from schemathesis.core.transforms import Unresolvable
from schemathesis.core.transport import Response
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.engine import events
from schemathesis.engine.recorder import RecordedScenario, Request, ScenarioRecorder

if TYPE_CHECKING:
    from typing import Self

    from schemathesis.config import SanitizationConfig

TextOutput = IO[str] | StringIO | Path

# Fields each type leaves out: too large or not useful for analysis
SKIP_FIELDS: dict[str, frozenset[str]] = {
    # `location` and `base_url` may hold credentials this serializer does not sanitize; `base_path` goes with them.
    # Callables and the loaded schema are not data.
    "LoadingStarted": frozenset({"location"}),
    "LoadingFinished": frozenset(
        {
            "schema",
            "title",
            "config",
            "find_operation_by_label",
            "status_name_for_code",
            "api_schema",
            "location",
            "base_url",
            "base_path",
        }
    ),
    "Case": frozenset({"operation"}),
    "NonFatalError": frozenset({"info"}),  # Duplicate of `value`
    # Reconstructable from case + interaction
    "CheckFailureInfo": frozenset({"code_sample", "steps"}),
}

# Underscore-prefixed fields are skipped; these per-class fields are kept under their public names.
EXPOSE_PRIVATE_FIELDS: dict[str, dict[str, str]] = {
    # `auth_identity` refers to a WFC auth entry, not a credential; sanitized headers cannot tell who sent a request.
    "Case": {"_meta": "meta", "_auth_identity": "auth_identity"},
}

# Standard request headers that are always the same and not useful for analysis
SKIP_REQUEST_HEADERS: frozenset[str] = frozenset(
    {
        "User-Agent",  # Always schemathesis/<version>
        "Accept-Encoding",  # Always gzip, deflate, zstd
        "Accept",  # Always */*
        "Connection",  # Always keep-alive
        "Content-Length",  # Derivable from body
        "X-Schemathesis-TestCaseId",  # Already the key in interactions dict
    }
)

SKIP_RESPONSE_HEADERS: frozenset[str] = frozenset(
    {
        "date",  # Server timestamp, not useful
    }
)

# Computed once, not per written `ScenarioFinished` event.
_SCENARIO_FINISHED_OUTER_FIELDS = tuple(f for f in fields(events.ScenarioFinished) if f.name != "recorder")
_SCENARIO_RECORDER_FIELDS = fields(ScenarioRecorder)


def serialize(obj: Any, *, sanitization: SanitizationConfig | None = None) -> Any:
    """Recursively serialize objects to JSON-compatible types."""
    if obj is NOT_SET:
        return None
    if isinstance(obj, Unresolvable):
        return {"$unresolvable": True}
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        return {"$base64": base64.b64encode(obj).decode("ascii")}
    if isinstance(obj, uuid.UUID):
        return obj.hex
    if isinstance(obj, dict):
        return {k: serialize(v, sanitization=sanitization) for k, v in obj.items()}
    if isinstance(obj, Mapping):
        return {k: serialize(v, sanitization=sanitization) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [serialize(v, sanitization=sanitization) for v in obj]
    if isinstance(obj, Ok):
        return serialize(obj.ok(), sanitization=sanitization)
    if isinstance(obj, Err):
        return serialize(obj.err(), sanitization=sanitization)
    if isinstance(obj, Response):
        headers = serialize(obj.headers, sanitization=sanitization)
        if sanitization is not None:
            sanitize_headers(headers, config=sanitization)
        headers = {k: v for k, v in headers.items() if k.lower() not in {h.lower() for h in SKIP_RESPONSE_HEADERS}}
        data: dict[str, Any] = {
            "status_code": obj.status_code,
            "headers": headers,
            "content": serialize(obj.content, sanitization=sanitization),
            "elapsed": obj.elapsed,
        }
        # Present only for a body kept as a prefix, so a consumer can tell how much of it is missing.
        if obj.is_truncated:
            data["content_size"] = obj.content_size
        return data
    # Looked up: importing deadlocks the writer thread or slows CLI startup; without `requests` loaded, `None` is safe.
    prepared_request = getattr(sys.modules.get("requests"), "PreparedRequest", None)
    if prepared_request is not None and isinstance(obj, prepared_request):
        url = obj.url or ""
        if sanitization is not None:
            url = sanitize_url(url, config=sanitization)
        headers = dict(obj.headers) if obj.headers else {}
        if sanitization is not None:
            sanitize_headers(headers, config=sanitization)
        return {
            "method": obj.method,
            "url": url,
            "headers": headers,
            "body": serialize(obj.body, sanitization=sanitization),
        }
    if isinstance(obj, Failure):
        return obj.asdict()
    if isinstance(obj, Exception):
        return {"type": type(obj).__name__, "message": str(obj)}
    if isinstance(obj, Request):
        headers = {k: v for k, v in obj.headers.items() if k not in SKIP_REQUEST_HEADERS}
        if sanitization is not None:
            sanitize_headers(headers, config=sanitization)
        result: dict[str, Any] = {
            "method": obj.method,
            "uri": obj.uri,
            "headers": headers,
        }
        if sanitization is not None:
            result["uri"] = sanitize_url(obj.uri, config=sanitization)
        if obj.body is not None:
            result["body"] = serialize(obj.body, sanitization=sanitization)
        return result
    if is_dataclass(obj) and not isinstance(obj, type):
        cls_name = type(obj).__name__
        skip = SKIP_FIELDS.get(cls_name, frozenset())
        expose = EXPOSE_PRIVATE_FIELDS.get(cls_name, {})
        dc_data = {}
        for field in fields(obj):
            if field.name in skip:
                continue
            if field.name.startswith("_") and field.name not in expose:
                continue
            public_name = expose.get(field.name, field.name)
            value = serialize(getattr(obj, field.name), sanitization=sanitization)
            if value is not None and value != {} and value != []:
                dc_data[public_name] = value
        # A recorded case contains the same credentials as the request sent from it.
        if sanitization is not None and cls_name == "Case":
            _sanitize_parameters(dc_data, headers="headers", cookies="cookies", query="query", config=sanitization)
        # Typed copies of the case's parameters contain the same credentials as the case itself.
        if sanitization is not None and cls_name == "CaseMetadata":
            _sanitize_parameters(
                dc_data.get("raw_containers", {}),
                headers=ParameterLocation.HEADER,
                cookies=ParameterLocation.COOKIE,
                query=ParameterLocation.QUERY,
                config=sanitization,
            )
        return dc_data
    return str(obj)


def _sanitize_parameters(
    containers: dict[str, Any], *, headers: str, cookies: str, query: str, config: SanitizationConfig
) -> None:
    if isinstance(containers.get(headers), dict):
        sanitize_headers(containers[headers], config=config)
    sanitize_value(containers.get(cookies), config=config)
    if query in containers:
        containers[query] = sanitize_query(containers[query], config=config)


class NdjsonWriter:
    """Write engine events to NDJSON (newline-delimited JSON) format."""

    def __init__(self, output: TextOutput, sanitization: SanitizationConfig | None = None) -> None:
        self._output = output
        self._sanitization = sanitization
        self._stream: IO[str] | None = None
        self._owned_file: IO[str] | None = None

    def open(self, seed: int | None = None, *, command: str) -> None:
        """Open the output file and write the Initialize record."""
        if isinstance(self._output, Path):
            self._owned_file = open(self._output, "w", encoding="utf-8")  # noqa: SIM115
            self._stream = self._owned_file
        else:
            self._stream = self._output
        data = {
            "Initialize": {
                "command": command,
                "schemathesis_version": SCHEMATHESIS_VERSION,
                "seed": seed,
            }
        }
        self._stream.write(json.dumps(data, separators=(",", ":")))
        self._stream.write("\n")
        self._stream.flush()

    def write_event(self, event: events.EngineEvent) -> None:
        """Serialize and write one engine event as a NDJSON line."""
        stream = self._stream
        assert stream is not None
        if isinstance(event, events.ScenarioFinished):
            self._write_scenario_finished(event)
            return
        event_name = type(event).__name__
        data = {event_name: serialize(event, sanitization=self._sanitization)}
        stream.write(json.dumps(data, separators=(",", ":")))
        stream.write("\n")
        stream.flush()

    def _write_scenario_finished(self, event: events.ScenarioFinished) -> None:
        # Only `ScenarioFinished` grows with case count; streaming its recorder bounds memory by the largest case.
        stream = self._stream
        assert stream is not None
        sanitization = self._sanitization

        # Scalar fields are always present, so a `,` can always precede `"recorder":...`.
        stream.write('{"ScenarioFinished":{')
        for field in _SCENARIO_FINISHED_OUTER_FIELDS:
            value = serialize(getattr(event, field.name), sanitization=sanitization)
            if value is None or value == {} or value == []:
                continue
            stream.write(json.dumps(field.name))
            stream.write(":")
            stream.write(json.dumps(value, separators=(",", ":")))
            stream.write(",")
        stream.write('"recorder":')
        self._write_recorder(event.recorder)
        stream.write("}}\n")
        stream.flush()

    def _write_recorder(self, recorder: RecordedScenario) -> None:
        # Stream each `dict` field entry by entry instead of building the whole map.
        stream = self._stream
        assert stream is not None
        sanitization = self._sanitization
        stream.write("{")
        sep = ""
        for field in _SCENARIO_RECORDER_FIELDS:
            value = getattr(recorder, field.name)
            if isinstance(value, dict):
                if not value:
                    continue
                stream.write(sep)
                stream.write(json.dumps(field.name))
                stream.write(":{")
                item_sep = ""
                for key, item in value.items():
                    stream.write(item_sep)
                    stream.write(json.dumps(key))
                    stream.write(":")
                    stream.write(json.dumps(serialize(item, sanitization=sanitization), separators=(",", ":")))
                    item_sep = ","
                stream.write("}")
                sep = ","
            else:
                stream.write(sep)
                stream.write(json.dumps(field.name))
                stream.write(":")
                stream.write(json.dumps(serialize(value, sanitization=sanitization), separators=(",", ":")))
                sep = ","
        stream.write("}")

    def close(self) -> None:
        if self._owned_file is not None:
            self._owned_file.close()
            self._owned_file = None
        self._stream = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

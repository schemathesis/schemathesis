from __future__ import annotations

import json
import re
from io import StringIO
from pathlib import Path
from types import TracebackType
from typing import IO, TYPE_CHECKING

from schemathesis.config import OutputConfig
from schemathesis.core.output.sanitization import sanitize_headers, sanitize_url
from schemathesis.core.timing import format_timestamp
from schemathesis.core.transport import Headers, Response
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.engine import Status
from schemathesis.engine.recorder import CheckNode, RecordedScenario, Request
from schemathesis.generation.meta import CoveragePhaseData

if TYPE_CHECKING:
    from typing import Self

TextOutput = IO[str] | StringIO | Path


class VcrWriter:
    """Write network interactions to a VCR YAML cassette file."""

    def __init__(self, output: TextOutput, config: OutputConfig, preserve_bytes: bool = False) -> None:
        self._output = output
        self._config = config
        self._preserve_bytes = preserve_bytes
        self._stream: IO[str] | None = None
        self._owned_file: IO[str] | None = None

    def open(self, seed: int | None = None, *, command: str) -> None:
        """Open the output file and write the VCR header."""
        if isinstance(self._output, Path):
            self._owned_file = open(self._output, "w", encoding="utf-8")  # noqa: SIM115
            self._stream = self._owned_file
        else:
            self._stream = self._output
        self._stream.write(
            f"command: '{_escape_single_quoted(command)}'\n"
            f"recorded_with: 'Schemathesis {SCHEMATHESIS_VERSION}'\n"
            f"seed: {seed}\n"
            f"http_interactions:"
        )

    def write(self, recorder: RecordedScenario) -> None:
        """Write all interactions from a recorded scenario to the cassette."""
        stream = self._stream
        assert stream is not None
        config = self._config

        def write_header_values(values: list[str]) -> None:
            stream.writelines(f"      - {json.dumps(v)}\n" for v in values)

        if config.sanitization.enabled:
            sanitization = config.sanitization

            def write_headers(headers: Headers) -> None:
                sanitized = dict(headers)
                sanitize_headers(sanitized, config=sanitization)
                for name, values in sanitized.items():
                    stream.write("      ")
                    write_double_quoted(stream, name)
                    stream.write(":\n")
                    write_header_values(values)
        else:

            def write_headers(headers: Headers) -> None:
                for name, values in headers.items():
                    stream.write("      ")
                    write_double_quoted(stream, name)
                    stream.write(":\n")
                    write_header_values(values)

        def write_checks(checks: list[CheckNode]) -> None:
            if not checks:
                stream.write("\n  checks: []")
                return

            stream.write("\n  checks:\n")
            for check in checks:
                message = check.failure_info.failure.title if check.failure_info else None
                stream.write(
                    f"    - name: '{check.name}'\n      status: '{check.status.name.upper()}'\n      message: "
                )
                write_double_quoted(stream, message)
                stream.write("\n")

        if self._preserve_bytes:

            def write_request_body(request: Request) -> None:
                if request.encoded_body is not None:
                    stream.write(f"\n    body:\n      encoding: 'utf-8'\n      base64_string: '{request.encoded_body}'")

            def write_response_body(response: Response) -> None:
                if response.encoded_body is not None:
                    stream.write(
                        f"    body:\n      encoding: '{_escape_single_quoted(str(response.encoding))}'\n      base64_string: '{response.encoded_body}'"
                    )
        else:

            def write_request_body(request: Request) -> None:
                if request.body is not None:
                    string = request.body.decode("utf8", "replace")
                    stream.write("\n    body:\n      encoding: 'utf-8'\n      string: ")
                    write_double_quoted(stream, string)

            def write_response_body(response: Response) -> None:
                if response.content is not None:
                    encoding = response.encoding or "utf8"
                    string = response.text_lossy()
                    stream.write(f"    body:\n      encoding: '{_escape_single_quoted(encoding)}'\n      string: ")
                    write_double_quoted(stream, string)

        for case_id, interaction in recorder.interactions.items():
            case = recorder.cases[case_id]

            if interaction.response is not None:
                if case_id in recorder.checks:
                    checks = recorder.checks[case_id]
                    status = Status.SUCCESS
                    for check in checks:
                        if check.status == Status.FAILURE:
                            status = check.status
                            break
                else:
                    checks = []
                    status = Status.SKIP
            else:
                checks = []
                status = Status.ERROR

            stream.write(f"\n- id: '{case_id}'\n  status: '{status.name}'")

            meta = case.value.meta
            if meta is not None:
                stream.write(
                    f"\n  generation:\n"
                    f"    time: {meta.generation.time}\n"
                    f"    mode: {meta.generation.mode.value}\n"
                    f"  components:"
                )

                for kind, info in meta.components.items():
                    stream.write(f"\n    {kind.value}:\n      mode: '{info.mode.value}'")

                stream.write(f"\n  phase:\n    name: '{meta.phase.name.value}'\n    data: ")

                if isinstance(meta.phase.data, CoveragePhaseData):
                    stream.write("\n      description: ")
                    write_double_quoted(stream, meta.phase.data.description)
                    stream.write("\n      location: ")
                    write_double_quoted(stream, meta.phase.data.location)
                    stream.write("\n      parameter: ")
                    if meta.phase.data.parameter is not None:
                        write_double_quoted(stream, meta.phase.data.parameter)
                    else:
                        stream.write("null")
                    stream.write("\n      parameter_location: ")
                    if meta.phase.data.parameter_location is not None:
                        write_double_quoted(stream, meta.phase.data.parameter_location)
                    else:
                        stream.write("null")
                else:
                    stream.write("{}")
            else:
                stream.write("\n  metadata: null")

            if config.sanitization.enabled:
                uri = sanitize_url(interaction.request.uri, config=config.sanitization)
            else:
                uri = interaction.request.uri

            recorded_at = format_timestamp(interaction.timestamp)

            stream.write(f"\n  recorded_at: '{recorded_at}'")
            write_checks(checks)
            stream.write(
                f"\n  request:\n    uri: '{_escape_single_quoted(uri)}'\n    method: '{interaction.request.method}'\n    headers:\n"
            )
            write_headers(interaction.request.headers)
            write_request_body(interaction.request)

            if interaction.response is not None:
                stream.write(
                    f"\n  response:\n"
                    f"    status:\n"
                    f"      code: '{interaction.response.status_code}'\n"
                    f"      message: {json.dumps(interaction.response.message)}\n"
                    f"    elapsed: '{interaction.response.elapsed}'\n"
                    f"    headers:\n"
                )
                write_headers(interaction.response.headers)
                stream.write("\n")
                write_response_body(interaction.response)
                # Present only for a body kept as a prefix, so a cassette never looks complete when it is not.
                if interaction.response.is_truncated:
                    stream.write(f"\n    truncated_from: {interaction.response.content_size}")
                stream.write(f"\n    http_version: '{interaction.response.http_version}'")
            else:
                stream.write("\n  response: null")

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


def _escape_single_quoted(text: str) -> str:
    # YAML single-quoted scalars escape a quote by doubling it
    return text.replace("'", "''")


# YAML escapes with a one-letter form; other characters are escaped by their code point.
SHORT_ESCAPES = {
    "\x00": "\\0",
    "\x07": "\\a",
    "\x08": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\x0b": "\\v",
    "\x0c": "\\f",
    "\r": "\\r",
    "\x1b": "\\e",
    '"': '\\"',
    "\\": "\\\\",
    "\x85": "\\N",
    "\u2028": "\\L",
    "\u2029": "\\P",
}
# Characters a YAML double-quoted scalar must escape, other than `"` and `\`.
NEEDS_ESCAPE = re.compile(r"[^\x20-\x7e\xa0-\u2027\u202a-\ud7ff\ue000-\ufefe\uff00-\ufffd]")
# Escapes for every such character in the Basic Multilingual Plane, except surrogates.
BMP_ESCAPES = str.maketrans(
    {
        code: SHORT_ESCAPES.get(chr(code)) or (f"\\x{code:02X}" if code <= 0xFF else f"\\u{code:04X}")
        for code in (*range(0x20), *range(0x7F, 0xA0), 0x22, 0x5C, 0x2028, 0x2029, 0xFEFF, 0xFFFE, 0xFFFF)
    }
)
SURROGATE_OR_ASTRAL = re.compile(r"[\ud800-\udfff\U00010000-\U0010ffff]")


def _escape_code_point(match: re.Match[str]) -> str:
    code = ord(match.group())
    return f"\\U{code:08X}" if code > 0xFFFF else f"\\u{code:04X}"


def write_double_quoted(stream: IO, text: str | None) -> None:
    """Writes a valid YAML string enclosed in double quotes."""
    if text is None:
        stream.write("null")
        return
    if text.isascii() and text.isprintable() and '"' not in text and "\\" not in text:
        stream.write('"' + text + '"')
        return
    if NEEDS_ESCAPE.search(text) is None:
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    else:
        escaped = text.translate(BMP_ESCAPES)
        if not text.isascii():
            escaped = SURROGATE_OR_ASTRAL.sub(_escape_code_point, escaped)
    stream.write('"' + escaped + '"')

"""Crashes a server reports in the body of its error response."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass

TRACEBACK_HEADER = "Traceback (most recent call last):"
FRAME = re.compile(r'^\s+File "(?P<filename>[^"]+)", line \d+, in (?P<function>\S+)')
EXCEPTION_LINE = re.compile(r"^(?:[A-Za-z_]\w*\.)*(?P<name>[A-Za-z_]\w*)(?::|$)")
EXCEPTION_NAME = re.compile(r"^(?:[A-Za-z_$][\w$]*\.)*(?P<name>[A-Za-z_$][\w$]*)$")


@dataclass(slots=True, frozen=True)
class Crash:
    # Two crashes with the same origin are the same failure.
    origin: str
    traceback: str


def parse_crash(content: bytes) -> Crash | None:
    """The crash a response body describes, from a Python traceback or an `exception` field naming its type."""
    if TRACEBACK_HEADER.encode() not in content and b'"exception"' not in content:
        return None
    text = content.decode("utf-8", "replace")
    return _from_traceback(text) or _from_exception_field(text)


def _from_traceback(text: str) -> Crash | None:
    start = text.rfind(TRACEBACK_HEADER)
    if start == -1:
        return None
    # Debug pages escape the traceback as HTML.
    lines = html.unescape(text[start:]).splitlines()
    location = None
    for end, line in enumerate(lines[1:], start=1):
        frame = FRAME.match(line)
        if frame is not None:
            location = f"{frame['filename']}:{frame['function']}"
        elif line and not line[0].isspace():
            exception = EXCEPTION_LINE.match(line)
            if location is None or exception is None:
                return None
            return Crash(origin=f"{exception['name']}:{location}", traceback="\n".join(lines[: end + 1]))
    return None


def _from_exception_field(text: str) -> Crash | None:
    try:
        body = json.loads(text)
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    # Frameworks put the field at the top level or inside an error envelope, e.g. `{"detail": {...}}`.
    for container in (body, *(value for value in body.values() if isinstance(value, dict))):
        value = container.get("exception")
        if isinstance(value, str):
            name = EXCEPTION_NAME.match(value)
            if name is not None:
                return Crash(origin=name["name"], traceback="")
    return None

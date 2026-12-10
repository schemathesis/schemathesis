"""Crashes a server reports in the body of its error response."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from typing import Any

TRACEBACK_HEADER = "Traceback (most recent call last):"
# A body without any of these describes no crash, so it is not decoded.
MARKERS = (TRACEBACK_HEADER.encode(), b'"exception"', b'"trace"', b'"stackTrace"')
FRAME = re.compile(r'^\s+File "(?P<filename>[^"]+)", line \d+, in (?P<function>\S+)')
EXCEPTION_LINE = re.compile(r"^(?:[A-Za-z_]\w*\.)*(?P<name>[A-Za-z_]\w*)(?::|$)")
EXCEPTION_NAME = re.compile(r"^(?:[A-Za-z_$][\w$]*\.)*(?P<name>[A-Za-z_$][\w$]*)$")
# `at java.base/java.lang.reflect.Method.invoke(Method.java:580)`: the module prefix is optional.
JAVA_FRAME = re.compile(r"^\s+at (?:[^\s/(]*/)*(?P<method>[\w$.<>]+)\(")
JAVA_EXCEPTION_LINE = re.compile(r"^(?:[\w$]+\.)*(?P<name>[\w$]+)(?::|$)")


@dataclass(slots=True, frozen=True)
class Crash:
    # Two crashes with the same origin are the same failure.
    origin: str
    traceback: str


def parse_crash(content: bytes) -> Crash | None:
    """The crash a response body describes: a Python traceback, a Java stack trace or a field naming its exception."""
    if not any(marker in content for marker in MARKERS):
        return None
    text = content.decode("utf-8", "replace")
    return _from_traceback(text) or _from_json(text)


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


def _from_json(text: str) -> Crash | None:
    try:
        body = json.loads(text)
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    return _from_java_stack_trace(body) or _from_serialized_java_exception(body) or _from_exception_field(body)


def _from_java_stack_trace(body: dict[str, Any]) -> Crash | None:
    # Spring Boot's error body with `server.error.include-stacktrace` enabled.
    trace = body.get("trace")
    if not isinstance(trace, str):
        return None
    lines = trace.splitlines()
    exception = JAVA_EXCEPTION_LINE.match(lines[0]) if lines else None
    frame = JAVA_FRAME.match(lines[1]) if len(lines) > 1 else None
    if exception is None or frame is None:
        return None
    return Crash(origin=f"{exception['name']}:{frame['method']}", traceback=trace)


def _from_serialized_java_exception(body: dict[str, Any]) -> Crash | None:
    # A Java exception written as JSON names no exception class, only its stack frames.
    frames = body.get("stackTrace")
    if not isinstance(frames, list) or not frames or not isinstance(frames[0], dict):
        return None
    class_name, method_name = frames[0].get("className"), frames[0].get("methodName")
    if not isinstance(class_name, str) or not isinstance(method_name, str):
        return None
    return Crash(origin=f"{class_name}.{method_name}", traceback="")


def _from_exception_field(body: dict[str, Any]) -> Crash | None:
    # Frameworks put the field at the top level or inside an error envelope, e.g. `{"detail": {...}}`.
    for container in (body, *(value for value in body.values() if isinstance(value, dict))):
        value = container.get("exception")
        if isinstance(value, str):
            name = EXCEPTION_NAME.match(value)
            if name is not None:
                return Crash(origin=name["name"], traceback="")
    return None

"""Web Fuzzing Commons (WFC) Report output."""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from schemathesis.cli.commands.run.handlers.base import EventHandler
from schemathesis.cli.events import LoadingFinished, LoadingStarted
from schemathesis.core.failures import (
    AcceptedNegativeData,
    AuthScenario,
    IgnoredAuth,
    MalformedJson,
    ResponseTimeExceeded,
    ServerError,
)
from schemathesis.core.output import escape_nonprintable
from schemathesis.core.shell import ShellType, detect_shell
from schemathesis.core.transport import StatusClass, http_status_class, is_success_status
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.engine.events import EngineFinished, EngineStarted, FuzzScenarioFinished, ScenarioFinished
from schemathesis.engine.summary import running_time
from schemathesis.openapi.checks import (
    AllowHeaderMismatch,
    EnsureResourceAvailability,
    JsonSchemaError,
    MalformedMediaType,
    MissingContentType,
    MissingHeaderNotRejected,
    MissingHeaders,
    ObjectLevelAuthorizationViolation,
    RejectedPositiveData,
    UndefinedContentType,
    UndefinedStatusCode,
    UnsupportedMethodResponse,
    UseAfterFree,
)

if TYPE_CHECKING:
    from schemathesis.cli.context import BaseExecutionContext
    from schemathesis.config import OutputConfig
    from schemathesis.core.failures import Failure
    from schemathesis.engine import events
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.engine.statistic import Statistic
    from schemathesis.generation.case import Case

SCHEMA_VERSION = "0.10.0"
VALIDATION_FAILURES = (
    JsonSchemaError,
    MalformedJson,
    UndefinedStatusCode,
    MissingContentType,
    UndefinedContentType,
    MalformedMediaType,
    MissingHeaders,
)
DESTRUCTIVE_METHODS = frozenset({"DELETE", "PUT", "PATCH"})
# Codes 904-906 are Schemathesis-specific: WFC has no category for these oracles yet.
INVALID_INPUT_ACCEPTED = 904
UNSUPPORTED_METHOD_RESPONSE = 905
OBJECT_LEVEL_AUTHORIZATION = 906
FAULT_CATEGORY_IDS = {
    100: "HTTP_STATUS_500",
    110: "HTTP_STATUS_NO_405_IF_NO_ALLOW",
    113: "HTTP_NONWORKING_DELETE",
    121: "HTTP_OTHER_STATUS_5XX",
    122: "HTTP_CREATED_RESOURCE_NOT_FOUND",
    200: "SCHEMA_INVALID_RESPONSE",
    201: "SCHEMA_INVALID_ALLOW",
    204: "SCHEMA_STATUS_HAS_406_IF_ACCEPT",
    205: "SCHEMA_STATUS_NO_501_IF_IMPLEMENTED",
    206: "SCHEMA_VALIDATION_BYPASS",
    207: "SCHEMA_VALID_INPUT_REJECTED",
    308: "SECURITY_ANONYMOUS_MODIFICATIONS",
    310: "SECURITY_HIDDEN_ACCESSIBLE_ENDPOINT",
    311: "SECURITY_DECLARED_AUTH_NOT_ENFORCED",
    312: "SECURITY_CALL_TIMEOUT",
    INVALID_INPUT_ACCEPTED: "SCHEMATHESIS_INVALID_INPUT_ACCEPTED",
    UNSUPPORTED_METHOD_RESPONSE: "SCHEMATHESIS_UNSUPPORTED_METHOD_RESPONSE",
    OBJECT_LEVEL_AUTHORIZATION: "SCHEMATHESIS_OBJECT_LEVEL_AUTHORIZATION",
}


def operation_id(method: str, path: str) -> str:
    return f"{method.upper()}:{path}"


def _case_operation_id(case: Case) -> str:
    return operation_id(case.method, case.path)


# Server errors WFC has a category of their own for; every other one is 121.
_SERVER_ERROR_FAULTS = {StatusClass.INTERNAL_ERROR: 100, StatusClass.NOT_IMPLEMENTED: 205}


def fault_category(failure: Failure) -> tuple[int, str] | None:
    """WFC fault code and a description of the failure, or `None` when WFC has nothing for it."""
    description = f"{type(failure).__name__}: {failure.title}"
    if isinstance(failure, ServerError):
        code = _SERVER_ERROR_FAULTS.get(http_status_class(failure.status_code), 121)
        return code, f"{description} (status {failure.status_code})"
    if isinstance(failure, VALIDATION_FAILURES):
        return 200, description
    if isinstance(failure, AllowHeaderMismatch):
        return 201, description
    if isinstance(failure, RejectedPositiveData):
        return (204 if failure.status_code == 406 else 207), description
    if isinstance(failure, (AcceptedNegativeData, MissingHeaderNotRejected)):
        return (206 if is_success_status(failure.status_code) else INVALID_INPUT_ACCEPTED), description
    if isinstance(failure, UnsupportedMethodResponse):
        if failure.failure_reason == "missing_allow_header":
            return 110, description
        if failure.failure_reason == "wrong_status" and is_success_status(failure.status_code):
            return 310, description
        return UNSUPPORTED_METHOD_RESPONSE, description
    if isinstance(failure, UseAfterFree):
        return 113, description
    if isinstance(failure, IgnoredAuth):
        # WFC 308 covers modifications sent without credentials; 311 covers every other unenforced declared auth.
        method = (failure.operation or "").split(" ", 1)[0].upper()
        if method in DESTRUCTIVE_METHODS and failure.scenario is AuthScenario.NO_AUTH:
            return 308, description
        return 311, f"{description} ({failure.scenario.value})"
    if isinstance(failure, EnsureResourceAvailability):
        return 122, description
    if isinstance(failure, ResponseTimeExceeded):
        return 312, description
    if isinstance(failure, ObjectLevelAuthorizationViolation):
        return OBJECT_LEVEL_AUTHORIZATION, f"{description} ({failure.peer} read an object {failure.owner} owns)"
    return None


def _case_faults(
    case_id: str, endpoint: str, sent_to: str, failures: list[Failure]
) -> list[tuple[tuple[int, str], dict[str, object]]]:
    faults: list[tuple[tuple[int, str], dict[str, object]]] = []
    seen: set[tuple[int, str]] = set()
    for failure in failures:
        category = fault_category(failure)
        if category is None:
            continue
        code, description = category
        # WFC identifies a fault by code and context, so the context contains the request's method and path.
        context = f"{sent_to} -> {description}"
        if (code, context) in seen:
            continue
        seen.add((code, context))
        faults.append(
            (
                (code, context),
                {
                    "operationId": endpoint,
                    "testCaseId": case_id,
                    "faultCategories": [{"id": FAULT_CATEGORY_IDS[code], "code": code, "context": context}],
                },
            )
        )
    return faults


@dataclass(slots=True)
class ExportedFailures:
    script: str
    test_cases: list[dict[str, object]]
    found_faults: list[dict[str, object]]
    distinct_faults: int
    output_calls: int


def export_failures(
    statistic: Statistic,
    case_operations: dict[str, tuple[str, str, str]],
    config: OutputConfig,
    file_name: str,
) -> ExportedFailures:
    """The failures the CLI reports: a shell script reproducing them, their WFC test cases and found faults."""
    lines = [f"#!/usr/bin/env {'fish' if detect_shell() is ShellType.FISH else 'bash'}"]
    test_cases: list[dict[str, object]] = []
    found_faults: list[dict[str, object]] = []
    distinct_faults: set[tuple[int, str]] = set()
    output_calls = 0
    for label in sorted(statistic.failures):
        for index, group in enumerate(statistic.failures[label].values(), 1):
            if group.case_id is None or group.code_sample is None:
                continue
            endpoint, sent_to, sent_as = case_operations[group.case_id]
            faults = _case_faults(group.case_id, endpoint, sent_to, group.failures)
            if not faults:
                continue
            found_faults.extend(fault for _, fault in faults)
            distinct_faults.update(key for key, _ in faults)
            explanation = group.format(index=index, curl=None, config=config)
            lines.append("")
            start = len(lines)
            lines.append(f"# {escape_nonprintable(label)}")
            # Every explanation line stays a comment, whatever the response body contains.
            lines.extend(f"# {line}" if line else "#" for line in explanation.splitlines())
            lines.append("#")
            commands = group.code_sample.splitlines()
            lines.extend(commands)
            output_calls += len(commands)
            test_cases.append(
                {
                    "id": group.case_id,
                    "name": f"{sent_as}: {group.failures[0].title}",
                    "filePath": file_name,
                    "startLine": start,
                    "endLine": len(lines) - 1,
                }
            )
    return ExportedFailures(
        script="\n".join(lines) + "\n",
        test_cases=test_cases,
        found_faults=found_faults,
        distinct_faults=len(distinct_faults),
        output_calls=output_calls,
    )


class WfcReportHandler(EventHandler["BaseExecutionContext"]):
    """Aggregate each scenario as it finishes and write a WFC Report at shutdown."""

    __slots__ = (
        "output",
        "loading_ended",
        "started_at",
        "finished",
        "endpoint_ids",
        "covered",
        "failing_case_operations",
        "total_tests",
        "evaluated_calls",
    )

    def __init__(self, output: Path) -> None:
        self.output = output
        # A run refused after loading its schema sees nothing past `LoadingStarted` and writes no report.
        self.loading_ended = False
        self.started_at: float | None = None
        self.finished: events.EngineFinished | None = None
        self.endpoint_ids: set[str] = set()
        self.covered: dict[str, set[int | None]] = {}
        # Operation each failing case tests, then the method and path it was sent with as an id and as a label.
        # Requests to undeclared methods belong to the declared operation they were generated from.
        self.failing_case_operations: dict[str, tuple[str, str, str]] = {}
        self.total_tests = 0
        self.evaluated_calls = 0

    def handle_event(self, ctx: BaseExecutionContext, event: events.EngineEvent) -> None:
        if not isinstance(event, LoadingStarted):
            self.loading_ended = True
        if isinstance(event, LoadingFinished):
            from schemathesis.specs.openapi.operations import iter_path_item_operations

            for path, item in event.schema.get("paths", {}).items():
                if isinstance(item, dict):
                    self.endpoint_ids.update(
                        operation_id(method, path) for method, _ in iter_path_item_operations(item)
                    )
        elif isinstance(event, EngineStarted):
            self.started_at = event.timestamp
        elif isinstance(event, EngineFinished):
            self.finished = event
        elif isinstance(event, FuzzScenarioFinished) or (
            isinstance(event, ScenarioFinished) and event.is_test_scenario
        ):
            self._record(event.recorder)

    def _record(self, recorder: ScenarioRecorder) -> None:
        self.total_tests += sum(not node.is_probe for node in recorder.cases.values())
        for case_id, interaction in recorder.interactions.items():
            self.evaluated_calls += 1
            endpoint = _case_operation_id(recorder.cases[case_id].value)
            # Requests to undeclared methods probe the API; they are not endpoints of it.
            if endpoint in self.endpoint_ids:
                status = interaction.response.status_code if interaction.response is not None else None
                self.covered.setdefault(endpoint, set()).add(status)
        for case_id in recorder.failing_case_ids():
            case = recorder.cases[case_id].value
            self.failing_case_operations[case_id] = (
                operation_id(case.operation.method, case.operation.path),
                _case_operation_id(case),
                f"{case.method.upper()} {case.path}",
            )

    def shutdown(self, ctx: BaseExecutionContext) -> None:
        if not self.loading_ended:
            return
        elapsed = running_time(self.started_at, self.finished) or 0.0
        script_path = self.output.with_suffix(".sh")
        exported = export_failures(ctx.statistic, self.failing_case_operations, ctx.config.output, script_path.name)
        document = {
            "schemaVersion": SCHEMA_VERSION,
            "toolName": "Schemathesis",
            "toolVersion": SCHEMATHESIS_VERSION,
            "creationTime": datetime.datetime.now(datetime.UTC).isoformat(),
            "faults": {
                "totalNumber": exported.distinct_faults,
                "foundFaults": exported.found_faults,
            },
            "problemDetails": {
                "rest": {
                    "outputHttpCalls": exported.output_calls,
                    "evaluatedHttpCalls": self.evaluated_calls,
                    "endpointIds": sorted(self.endpoint_ids),
                    "coveredHttpStatus": [
                        {
                            "endpointId": endpoint,
                            # One entry per operation: listing thousands of generated cases adds no information.
                            "testCaseId": endpoint,
                            "httpStatus": sorted(statuses, key=lambda status: (status is None, status or 0)),
                        }
                        for endpoint, statuses in sorted(self.covered.items())
                    ],
                }
            },
            "totalTests": self.total_tests,
            "testFilePaths": [script_path.name],
            "testCases": exported.test_cases,
            "executionTimeInSeconds": round(elapsed),
        }
        self.output.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text(exported.script, encoding="utf-8")
        self.output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")

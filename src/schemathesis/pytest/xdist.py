from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import tempfile
import time
from contextlib import ExitStack, suppress
from functools import cache, partial
from pathlib import Path
from random import Random
from typing import IO, TYPE_CHECKING

import jsonschema_rs
import pytest

from schemathesis.config import (
    OutputConfig,
    ReportConfig,
    ReportFormat,
    ReportsConfig,
    SanitizationConfig,
    SchemathesisConfig,
)
from schemathesis.core.failures import Failure, Severity
from schemathesis.core.text import base64_text
from schemathesis.core.transport import Response
from schemathesis.engine import Status
from schemathesis.failure_codes import get_failure_class
from schemathesis.pytest._keys import _WORKER_AFTER_RUN_FAILURES_KEY
from schemathesis.pytest.reporting import (
    PYTEST_FORMATS,
    PytestReportOutcome,
    close_writers,
    is_completed,
    open_writers,
    write_to_writers,
)
from schemathesis.reporting._command import get_command_representation
from schemathesis.reporting.html.build import enabled_checks

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from xdist.workermanage import WorkerController

    from schemathesis.core.spec import SchemaMetadata
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.generation.meta import CaseMetadata
    from schemathesis.pytest.reporting import ReportWriter
    from schemathesis.reporting.allure import AllureWriter

# Test report attribute holding a worker's serialized records to the controller
_RECORDS_ATTRIBUTE = "_schemathesis_records"
# Records a worker has not sent to the controller yet
WORKER_OUTBOX_KEY: pytest.StashKey[WorkerOutbox] = pytest.StashKey()
# Key used in xdist workeroutput to pass records that no test report carried to the controller
SCHEMATHESIS_RECORDS_KEY = "schemathesis_records"
# Key used in xdist workeroutput to pass formatted `after_run` failures from workers to the controller
SCHEMATHESIS_AFTER_RUN_FAILURES_KEY = "schemathesis_after_run_failures"
# Key used in xdist workerinput to pass the run seed from the controller to workers
SCHEMATHESIS_SEED_KEY = "schemathesis_seed"


class _MimeProxy:
    """Holds a mime-type string when replaying serialized attachment calls to the Allure writer."""

    __slots__ = ("mime_type",)

    def __init__(self, mime_type: str) -> None:
        self.mime_type = mime_type


class _OperationProxy:
    """Operation location fields a report writer needs on the controller."""

    __slots__ = ("full_path", "location_param")

    def __init__(self, full_path: str, location_param: str) -> None:
        self.full_path = full_path
        self.location_param = location_param


class _CaseProxy:
    """Controller-side case stand-in: generation metadata, method and operation location, not a full case."""

    __slots__ = ("meta", "method", "operation")

    def __init__(self, meta: CaseMetadata | None, method: str, operation: _OperationProxy) -> None:
        self.meta = meta
        self.method = method
        self.operation = operation


def serialize_recorder(
    recorder: ScenarioRecorder,
    elapsed_sec: float,
    tags: list[str] | None = None,
    allure_calls: list[dict] | None = None,
    status: Status | None = None,
    message: str | None = None,
    has_recorder: bool = True,
) -> dict:
    """Serialize a ScenarioRecorder for cross-process transport."""
    interactions: dict[str, dict] = {}
    for case_id, interaction in recorder.interactions.items():
        request = interaction.request
        response = interaction.response
        interactions[case_id] = {
            "timestamp": interaction.timestamp,
            "request": {
                "method": request.method,
                "uri": request.uri,
                "headers": request.headers,
                "body": {"$base64": base64_text(request.body)} if request.body is not None else None,
                "body_size": request.body_size,
            },
            "response": (
                {
                    "status_code": response.status_code,
                    "headers": response.headers,
                    "content": {"$base64": base64_text(response.content)},
                    "content_size": response.content_size,
                    "elapsed": response.elapsed,
                    "message": response.message,
                    "http_version": response.http_version,
                    "encoding": response.encoding,
                    "verify": response.verify,
                    "status_line": response.status_line,
                    # A body only its schema can decode travels already rendered.
                    "rendered": (
                        response.render_content(response.content) if response.render_content is not None else None
                    ),
                }
                if response is not None
                else None
            ),
        }

    checks: dict[str, list[dict]] = {}
    for case_id, check_list in recorder.checks.items():
        checks[case_id] = [
            {
                "name": check.name,
                "status": check.status.name,
                "failure_info": (
                    {
                        "code_sample": check.failure_info.code_sample,
                        "failure": check.failure_info.failure.asdict(),
                        "unique_key": check.failure_info.failure._unique_key,
                    }
                    if check.failure_info is not None
                    else None
                ),
            }
            for check in check_list
        ]

    cases: dict[str, dict] = {}
    for case_id, case_node in recorder.cases.items():
        case = case_node.value
        cases[case_id] = {
            "meta": case.meta.to_dict() if case.meta is not None else None,
            "method": case.method,
            "operation": {"full_path": case.operation.full_path, "location_param": case.operation.location_param},
        }

    serialized_calls: list[dict] = []
    for call in allure_calls or []:
        if call["type"] == "attach":
            serialized_calls.append(
                {
                    "type": "attach",
                    "label": call["label"],
                    "name": call["name"],
                    "body": {"$base64": base64_text(call["body"])},
                    "mime": call["mime"],
                }
            )
        else:
            serialized_calls.append(call)

    return {
        "label": recorder.label,
        "elapsed_sec": elapsed_sec,
        "interactions": interactions,
        "checks": checks,
        "cases": cases,
        "tags": tags,
        "allure_calls": serialized_calls,
        "status": status.name if status is not None else None,
        "message": message,
        "has_recorder": has_recorder,
    }


def deserialize_recorder(data: dict) -> tuple[ScenarioRecorder, float]:
    """Reconstruct a ScenarioRecorder and elapsed time from serialized data."""
    import requests.structures

    from schemathesis.engine import Status
    from schemathesis.engine.recorder import (
        CaseNode,
        CheckFailureInfo,
        CheckNode,
        Interaction,
        Request,
        ScenarioRecorder,
    )
    from schemathesis.generation.meta import CaseMetadata

    recorder = ScenarioRecorder(label=data["label"])

    for case_id, interaction_data in data["interactions"].items():
        request_data = interaction_data["request"]
        body_raw = request_data["body"]
        body = base64.b64decode(body_raw["$base64"]) if body_raw is not None else None
        request = Request(
            method=request_data["method"],
            uri=request_data["uri"],
            headers=request_data["headers"],
            body=body,
            body_size=request_data["body_size"],
        )
        response_data = interaction_data["response"]
        if response_data is not None:
            prepared = requests.PreparedRequest()
            prepared.method = request_data["method"]
            prepared.url = request_data["uri"]
            prepared.headers = requests.structures.CaseInsensitiveDict(
                {k: v[0] for k, v in request_data["headers"].items()}
            )
            prepared.body = body
            response: Response | None = Response(
                status_code=response_data["status_code"],
                headers=response_data["headers"],
                content=base64.b64decode(response_data["content"]["$base64"]),
                content_size=response_data["content_size"],
                request=prepared,
                elapsed=response_data["elapsed"],
                message=response_data["message"],
                http_version=response_data["http_version"],
                encoding=response_data["encoding"],
                verify=response_data["verify"],
                status_line=response_data["status_line"],
                render_content=_renderer_for(response_data["rendered"]),
            )
        else:
            response = None
        interaction = Interaction(request=request, response=response)
        interaction.timestamp = interaction_data["timestamp"]
        recorder.record_interaction(case_id, interaction)

    for case_id, checks in data["checks"].items():
        for check in checks:
            status = Status[check["status"]]
            info = check["failure_info"]
            if info is not None:
                failure_data = info["failure"]
                failure = _rebuilt_failure_class(failure_data["code"])(
                    operation=failure_data["operation"],
                    title=failure_data["title"],
                    message=failure_data["message"],
                    case_id=failure_data["case_id"],
                    severity=Severity(failure_data["severity"]),
                    weaknesses=tuple((pair[0], pair[1]) for pair in failure_data.get("weaknesses", ())),
                )
                failure.worker_unique_key = info["unique_key"]
                failure_info: CheckFailureInfo | None = CheckFailureInfo(
                    _code_sample=info["code_sample"],
                    failure=failure,
                )
            else:
                failure_info = None
            recorder.record_check_node(case_id, CheckNode(name=check["name"], status=status, failure_info=failure_info))

    for case_id, case_data in data["cases"].items():
        meta_data = case_data["meta"]
        meta = CaseMetadata.from_dict(meta_data) if meta_data is not None else None
        recorder.record_case_node(
            case_id,
            CaseNode(
                # A stand-in, not a full Case
                value=_CaseProxy(  # type: ignore[arg-type]
                    meta, case_data["method"], _OperationProxy(**case_data["operation"])
                ),
                parent_id=None,
                transition=None,
                is_transition_applied=False,
                is_probe=False,
            ),
        )

    return recorder, data["elapsed_sec"]


class _RebuiltFailure(Failure):
    __slots__ = ("worker_unique_key",)

    worker_unique_key: str

    @property
    def _unique_key(self) -> str:
        return self.worker_unique_key


@cache
def _rebuilt_failure_class(code: str) -> type[_RebuiltFailure]:
    """A class with the original failure's name and code; its other fields stay in the worker."""
    original = get_failure_class(code) or Failure
    return type(original.__name__, (_RebuiltFailure,), {"__slots__": (), "code": original.code})


def _schema_id(schema: SchemaMetadata) -> str:
    """Stable cross-process id from the schema location, or raw content for in-memory schemas, and its report config.

    The report config separates identical schemas whose results belong to different reports.
    """
    source = schema.location or jsonschema_rs.canonical.json.to_string(schema.raw_schema)
    writer_config = _serialize_writer_config(schema)
    report_config = jsonschema_rs.canonical.json.to_string(
        {
            "directory": writer_config["directory"],
            "paths": writer_config["paths"],
            "preserve_bytes": writer_config["preserve_bytes"],
        }
    )
    return hashlib.sha256(f"{source}\0{report_config}".encode()).hexdigest()[:16]


def _serialize_writer_config(schema: SchemaMetadata) -> dict:
    """Serialize the minimal writer configuration for cross-process transport."""
    reports = schema.config.reports
    paths: dict[str, str | None] = {}
    for report_format in PYTEST_FORMATS:
        report = reports.get(report_format)
        if report.enabled:
            paths[report_format.value] = str(report.path) if report.path is not None else None

    sanitization = schema.config.output.sanitization
    return {
        "seed": schema.config.seed,
        "command": get_command_representation(sanitization),
        "preserve_bytes": reports.preserve_bytes,
        "sanitization": dataclasses.asdict(sanitization),
        "directory": str(reports.directory),
        "paths": paths,
        "api_title": schema.title,
        "location": schema.location,
        "base_url": schema.get_base_url() or None,
        "checks": enabled_checks(schema.config.checks_config_for(), optional=schema.specification.optional_checks),
    }


def _open_writers_from_config(
    writer_config: dict, pytest_config: pytest.Config, *, started_at: float, suffix: str | None = None
) -> list[ReportWriter]:
    """Open report writers on the controller using serialized writer configuration."""
    raw = writer_config["sanitization"]
    output = OutputConfig(
        sanitization=SanitizationConfig(
            enabled=raw["enabled"],
            keys_to_sanitize=tuple(raw["keys_to_sanitize"]),
            sensitive_markers=tuple(raw["sensitive_markers"]),
            replacement=raw["replacement"],
        )
    )
    paths = writer_config["paths"]

    def _report_config(report_format: ReportFormat) -> ReportConfig:
        explicit = paths.get(report_format.value)
        return ReportConfig(enabled=report_format.value in paths, path=Path(explicit) if explicit else None)

    reports = ReportsConfig(
        directory=writer_config["directory"],
        preserve_bytes=writer_config["preserve_bytes"],
        **{report_format.value: _report_config(report_format) for report_format in PYTEST_FORMATS},
    )
    return open_writers(
        pytest_config,
        reports,
        partial(reports.get_stable_path, suffix=suffix),
        output=output,
        seed=writer_config["seed"],
        command=writer_config["command"],
        api_title=writer_config.get("api_title"),
        location=writer_config["location"],
        base_url=writer_config["base_url"],
        checks=writer_config["checks"],
        started_at=started_at,
    )


class WorkerOutbox:
    """Serialized records of a worker, sent to the controller with its next test report or when it finishes."""

    __slots__ = ("pending", "schema_ids")

    def __init__(self) -> None:
        # (schema id, writer configuration or None if this worker already sent it, record as JSON or None if not run yet)
        self.pending: list[tuple[str, dict | None, str | None]] = []
        self.schema_ids: set[str] = set()

    def announce(self, schema: SchemaMetadata) -> None:
        """Tell the controller about a schema before its first record."""
        self.pending.append((_schema_id(schema), _serialize_writer_config(schema), None))

    def add(self, schema: SchemaMetadata, record: dict) -> None:
        schema_id = _schema_id(schema)
        writer_config = None
        if schema_id not in self.schema_ids:
            self.schema_ids.add(schema_id)
            writer_config = _serialize_writer_config(schema)
        self.pending.append((schema_id, writer_config, json.dumps(record)))


class XdistReportingPlugin:
    """Pytest plugin sharing one seed across xdist workers and building reports on the controller."""

    def __init__(self) -> None:
        # Registered at configuration time, so this is when the whole run started.
        self.started_at = time.time()
        self.seed = Random().getrandbits(128)
        self.outbox: WorkerOutbox | None = None
        # Controller side: schema id -> (writer configuration, records received so far, one JSON per line)
        self.spools: dict[str, tuple[dict, IO[str]]] = {}
        self.spool_files = ExitStack()
        # Controller side: schema id -> writer configuration of the schemas workers are going to test
        self.announced: dict[str, dict] = {}
        # Controller side: what tells a session that was cut short from a completed one.
        self.is_aborted = False
        self.is_limit_reached = False
        self.has_lost_worker = False

    def pytest_configure(self, config: pytest.Config) -> None:
        workerinput = getattr(config, "workerinput", None)
        if workerinput is not None:
            SchemathesisConfig.shared_seed = workerinput.get(SCHEMATHESIS_SEED_KEY)
            self.outbox = config.stash[WORKER_OUTBOX_KEY] = WorkerOutbox()

    def pytest_configure_node(self, node: WorkerController) -> None:
        node.workerinput[SCHEMATHESIS_SEED_KEY] = self.seed
        # A crashed worker gets a replacement until `--max-worker-restart` is reached.
        self.has_lost_worker = False

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> Generator[None, None, None]:
        outbox = self.outbox
        if outbox is None:
            # Records go to disk before other plugins see the report, as some keep every report until the end.
            self._receive(report.__dict__.pop(_RECORDS_ATTRIBUTE, ()))
            return (yield)
        if not outbox.pending:
            return (yield)
        report.__dict__[_RECORDS_ATTRIBUTE] = outbox.pending
        outbox.pending = []
        try:
            return (yield)
        finally:
            # Workers keep their reports until the end too; the records are already on their way to the controller.
            del report.__dict__[_RECORDS_ATTRIBUTE]

    def _receive(self, records: Iterable[tuple[str, dict | None, str | None]]) -> None:
        for schema_id, writer_config, record in records:
            if record is not None:
                self._spool(schema_id, writer_config).write(record + "\n")
            else:
                assert writer_config is not None
                self.announced[schema_id] = writer_config

    def _spool(self, schema_id: str, writer_config: dict | None) -> IO[str]:
        entry = self.spools.get(schema_id)
        if entry is None:
            # Each worker sends the writer configuration with its first record of a schema.
            assert writer_config is not None
            spool = self.spool_files.enter_context(tempfile.TemporaryFile("w+", encoding="utf-8"))  # noqa: SIM115
            entry = self.spools[schema_id] = (writer_config, spool)
        return entry[1]

    def pytest_internalerror(self) -> None:
        # The controller may still exit as if tests only failed when the error happened in a worker.
        self.is_aborted = True

    def pytest_testnodedown(self, node: WorkerController, error: object) -> None:
        # Workers that exit abnormally don't deliver their output; skip them instead of crashing the whole controller.
        workeroutput = getattr(node, "workeroutput", None)
        if workeroutput is None:
            self.has_lost_worker = True
            return
        if workeroutput["exitstatus"] == pytest.ExitCode.INTERRUPTED:
            self.is_aborted = True
        if workeroutput.get("shouldfail"):
            self.is_limit_reached = True
        self._receive(workeroutput.get(SCHEMATHESIS_RECORDS_KEY, ()))
        node.config.stash.setdefault(_WORKER_AFTER_RUN_FAILURES_KEY, []).extend(
            workeroutput.get(SCHEMATHESIS_AFTER_RUN_FAILURES_KEY, [])
        )

    def _is_completed(self, session: pytest.Session, exitstatus: int) -> bool:
        if self.is_aborted or self.has_lost_worker:
            return False
        if exitstatus == pytest.ExitCode.INTERRUPTED:
            # The controller also exits this way at a limit such as `--maxfail`.
            return self.is_limit_reached or bool(session.shouldfail)
        return is_completed(exitstatus)

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        if self.outbox is not None:
            # An interrupted test has no report to carry its records.
            session.config.workeroutput[SCHEMATHESIS_RECORDS_KEY] = self.outbox.pending  # type: ignore[attr-defined]
            return
        completed = self._is_completed(session, exitstatus)
        if not completed and not self.spools:
            for schema_id, writer_config in self.announced.items():
                suffix = schema_id[:8] if len(self.announced) > 1 else None
                # An error here would replace the one that ended the session.
                with suppress(OSError, pytest.UsageError):
                    writers = _open_writers_from_config(
                        writer_config, session.config, started_at=self.started_at, suffix=suffix
                    )
                    close_writers(writers, completed=False)
        multi = len(self.spools) > 1
        with self.spool_files:
            for schema_id, (writer_config, spool) in self.spools.items():
                suffix = schema_id[:8] if multi else None
                writers = _open_writers_from_config(
                    writer_config, session.config, started_at=self.started_at, suffix=suffix
                )
                try:
                    spool.seek(0)
                    for line in spool:
                        record = json.loads(line)
                        recorder, elapsed_sec = deserialize_recorder(record)
                        write_to_writers(
                            writers,
                            recorder,
                            elapsed_sec,
                            tags=record.get("tags"),
                            outcome=_outcome_from_record(record),
                            has_recorder=record.get("has_recorder", True),
                        )
                        _replay_allure_calls(writers, record.get("allure_calls", []))
                finally:
                    close_writers(writers, completed=completed)


def _outcome_from_record(record: dict) -> PytestReportOutcome | None:
    raw_status = record.get("status")
    if raw_status is None:
        return None
    return PytestReportOutcome(Status[raw_status], record.get("message"))


def _replay_allure_calls(writers: list[ReportWriter], calls: list[dict]) -> None:
    """Apply the Allure calls a worker captured during a test to the Allure reports."""
    if not calls:
        return
    try:
        from schemathesis.reporting.allure import AllureWriter
    except ImportError:
        return
    for writer in writers:
        if isinstance(writer, AllureWriter):
            for call in calls:
                _replay_allure_call(writer, call)


def _replay_allure_call(writer: AllureWriter, call: dict) -> None:
    kind = call["type"]
    label = call["label"]
    if kind == "attach":
        body = base64.b64decode(call["body"]["$base64"])
        writer.accumulate_attachment(label, call["name"], body, _MimeProxy(call["mime"]))
    elif kind == "link":
        writer.accumulate_link(label, call["url"], call["link_type"], call["name"])
    elif kind == "title":
        writer.accumulate_title(label, call["title"])
    elif kind == "description":
        writer.accumulate_description(label, call["description"])


def _renderer_for(text: str | None) -> Callable[[bytes], str | None] | None:
    if text is None:
        return None
    return lambda _: text

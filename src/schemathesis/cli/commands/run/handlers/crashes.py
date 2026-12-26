from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from queue import Queue
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from schemathesis.checks import check_applies_to
from schemathesis.cli.commands.run.handlers.base import BackgroundWriterHandler
from schemathesis.cli.events import LoadingFinished
from schemathesis.core.cache.io import effective_directory
from schemathesis.engine import Status, events
from schemathesis.engine.recorder import RecordedScenario
from schemathesis.reporting.crashes import (
    NETWORK_ERROR,
    CrashWriter,
    build_crashes_from_recorder,
    move_crashes_to_schema_directory,
    schema_crash_directory,
)

if TYPE_CHECKING:
    from schemathesis.cli.context import BaseExecutionContext
    from schemathesis.config import SanitizationConfig


class CrashHandler(BackgroundWriterHandler["_FinishedScenario"]):
    """CLI event handler that writes crash reproduction files on test failures."""

    __slots__ = ("cache_directory", "schema_location", "tls_verify", "sanitization", "reported_errors")

    def __init__(
        self,
        *,
        cache_directory: Path | None,
        schema_location: str,
        tls_verify: bool | str | None,
        sanitization: SanitizationConfig,
    ) -> None:
        super().__init__()
        self.cache_directory = cache_directory
        self.schema_location = schema_location
        self.tls_verify = tls_verify
        self.sanitization = sanitization
        # Errors as the output reports them: the first of each kind per label.
        self.reported_errors: dict[events.NonFatalError, str] = {}

    def handle_event(self, ctx: BaseExecutionContext, event: events.EngineEvent) -> None:
        if isinstance(event, LoadingFinished):
            self._start_worker(event.config.named_project_title(event.title), event.config.base_url or "")
        elif isinstance(event, events.NonFatalError):
            if event.case_id is not None:
                self.reported_errors.setdefault(event, event.case_id)
        elif isinstance(event, (events.ScenarioFinished, events.FuzzScenarioFinished)) and event.status in (
            Status.FAILURE,
            Status.ERROR,
            Status.SUCCESS,
        ):
            self.queue.put(
                _FinishedScenario(
                    recorder=event.recorder,
                    success=event.status == Status.SUCCESS,
                    reported_case_ids=event.recorder.cases.keys() & self.reported_errors.values(),
                )
            )

    def _start_worker(self, project_title: str | None, base_url: str) -> None:
        assert self.worker is None
        directory = effective_directory(self.cache_directory, project_title) / "crashes"
        self._start_writer(
            "SchemathesisCrashWriter",
            _run,
            directory=directory,
            schema_location=self.schema_location,
            base_url=base_url,
            tls_verify=self.tls_verify,
            sanitization=self.sanitization,
        )


def _run(
    directory: Path,
    schema_location: str,
    base_url: str,
    tls_verify: bool | str | None,
    sanitization: SanitizationConfig,
    queue: Queue[_FinishedScenario | None],
) -> None:
    try:
        schema_directory = schema_crash_directory(directory, schema_location)
        move_crashes_to_schema_directory(directory, schema_directory, schema_location)
        writer = CrashWriter(directory=schema_directory)
        writer.open(
            schema_location=_recorded_url(schema_location, sanitization),
            base_url=_recorded_url(base_url, sanitization),
            tls_verify=tls_verify,
        )

        failed: set[str] = set()
        # Names of the checks that apply to a sent request and passed, by operation label
        passed: dict[str, set[str]] = {}
        while True:
            item = queue.get()
            if item is None:
                break
            failing_case_ids = item.recorder.failing_case_ids()
            # A scenario passes even if it repeats failures known from the baseline
            dropped_case_ids = item.recorder.dropped_case_ids()
            failed |= _operation_labels(item.recorder, [*failing_case_ids, *dropped_case_ids])
            # In `st fuzz`, a dropped connection ends only its own step, so the scenario may still pass
            recorded_case_ids = dropped_case_ids if item.success else [*failing_case_ids, *dropped_case_ids]
            # The writer keeps the first crash per failure, and the output reports the latest case of a shrunk one
            if item.recorder.shrinks_failures:
                recorded_case_ids.reverse()
            for case_id in recorded_case_ids:
                is_reported = case_id in item.reported_case_ids
                if not is_reported and writer.has_written_all(recorder=item.recorder, failing_case_id=case_id):
                    continue
                for crash in build_crashes_from_recorder(
                    recorder=item.recorder,
                    failing_case_id=case_id,
                    sanitization=sanitization,
                ):
                    writer.write(crash, overwrite=is_reported)
            if item.success:
                for case_id, checks in item.recorder.checks.items():
                    case = item.recorder.cases[case_id].value
                    operation = case.operation
                    # Checks run only on responses, so the server did not drop this connection
                    names = passed.setdefault(operation.label, {NETWORK_ERROR})
                    response = item.recorder.find_response(case_id=case_id)
                    # A check also passes on requests and responses that do not show whether the failure is fixed
                    names.update(
                        check.name
                        for check in checks
                        if check.status == Status.SUCCESS
                        and check.name not in names
                        and check_applies_to(check.name, case)
                        and response is not None
                        and operation.schema.shows_failure_is_fixed(check.name, case, response, item.recorder)
                    )

        for operation in passed.keys() - failed:
            writer.remove_by_operation(operation, checks=passed[operation])
    except OSError:
        pass


def _recorded_url(url: str, sanitization: SanitizationConfig) -> str:
    # Replay sends requests to the recorded URLs, so credentials are dropped rather than masked with a placeholder.
    if not sanitization.enabled:
        return url
    parts = urlsplit(url)
    _, separator, host = parts.netloc.rpartition("@")
    return urlunsplit(parts._replace(netloc=host)) if separator else url


def _operation_labels(recorder: RecordedScenario, case_ids: Iterable[str]) -> set[str]:
    labels: set[str] = set()
    for case_id in case_ids:
        node = recorder.cases[case_id]
        labels.add(node.value.operation.label)
    return labels


@dataclass(slots=True)
class _FinishedScenario:
    recorder: RecordedScenario
    success: bool
    # Cases with a dropped connection whose IDs the output shows.
    reported_case_ids: set[str] = field(default_factory=set)

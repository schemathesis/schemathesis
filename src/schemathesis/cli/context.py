from __future__ import annotations

from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from schemathesis.cli.commands.run.warnings import WarningCollector
from schemathesis.cli.constants import ExitCode
from schemathesis.cli.events import LoadingFinished
from schemathesis.cli.ext.fs import load_baseline
from schemathesis.config import ConfigError, ReportFormat
from schemathesis.core.cache.io import effective_directory
from schemathesis.core.failures import RUN_CHECKS_LABEL
from schemathesis.core.transport import HTTP_STATUS_CODES_BY_CLASS, StatusClass, http_status_class
from schemathesis.engine import StopReason, events
from schemathesis.engine.run import PhaseName
from schemathesis.engine.statistic import Statistic
from schemathesis.engine.summary import SummaryData, WarningData

if TYPE_CHECKING:
    from schemathesis.config import ProjectConfig
    from schemathesis.core import Specification
    from schemathesis.core.statistic import ApiStatistic
    from schemathesis.schemas import APIOperation, BaseSchema


@dataclass(frozen=True, slots=True)
class ExitReason:
    """Why an extension failed the run."""

    # Stable identifier for scripts reading the JSON report.
    type: str
    title: str
    message: str


@dataclass
class BaseExecutionContext:
    """Shared execution state for CLI commands (run, fuzz)."""

    config: ProjectConfig
    find_operation_by_label: Callable[[str], APIOperation | None] | None = None
    status_name_for_code: Callable[[int], str | None] | None = None
    api_schema: BaseSchema | None = None
    specification: Specification | None = None
    api_statistic: ApiStatistic | None = None
    statistic: Statistic = field(default_factory=Statistic)
    exit_code: int = ExitCode.OK
    exit_reasons: list[ExitReason] = field(default_factory=list)
    # Why a run that completed cleanly still tested nothing.
    nothing_tested_reason: str | None = None
    initialization_lines: list[str | Generator[str, None, None]] = field(default_factory=list)
    summary_lines: list[str | Generator[str, None, None]] = field(default_factory=list)
    # Reports written by extensions, as (name, path).
    reports: list[tuple[str, Path]] = field(default_factory=list)
    # Set once a failed handler has ended the run and no report is being written anymore.
    are_reports_closed: bool = False
    errors: set[events.NonFatalError] = field(default_factory=set)
    # Keyed by operation label - a reason only applies to the operation it came from.
    skip_reasons: dict[str, set[str]] = field(default_factory=dict)
    # `None` until the engine stops, and for good when an error ends the run before that.
    stop_reason: StopReason | None = None
    current_phase: PhaseName | None = None
    # Operations whose scenarios started and have not finished yet.
    operations_in_progress: list[str] = field(default_factory=list)
    warning_collector: WarningCollector = field(init=False)

    def __post_init__(self) -> None:
        self.statistic.baseline = self.config.load_baseline()
        self.warning_collector = WarningCollector(config=self.config)

    @property
    def warnings(self) -> WarningData:
        return self.warning_collector.data

    @property
    def base_url_is_set(self) -> bool:
        return self.config.base_url is not None

    def find_operation(self, label: str) -> APIOperation | None:
        """The operation behind `label`; `None` before the schema is loaded or when no operation has that label."""
        if self.find_operation_by_label is None:
            return None
        return self.find_operation_by_label(label)

    def status_name(self, status_code: int) -> str | None:
        """Name the protocol gives `status_code`; `None` before the schema is loaded or when the code alone says it."""
        if self.status_name_for_code is None:
            return None
        return self.status_name_for_code(status_code)

    def classify_status(self, status_code: int) -> StatusClass:
        """What `status_code` says about the call; HTTP classes before the schema is loaded."""
        if self.api_schema is None:
            return http_status_class(status_code)
        return self.api_schema.classify_status(status_code)

    def status_code_for(self, status_class: StatusClass) -> int:
        """The status code standing for `status_class`; HTTP codes before the schema is loaded."""
        if self.api_schema is None:
            return HTTP_STATUS_CODES_BY_CLASS[status_class]
        return self.api_schema.status_code_for(status_class)

    def add_initialization_line(self, line: str | Generator[str, None, None]) -> None:
        self.initialization_lines.append(line)

    def add_summary_line(self, line: str | Generator[str, None, None]) -> None:
        self.summary_lines.append(line)

    def add_report(self, name: str, path: str | Path) -> None:
        """List a report an extension writes next to the built-in ones, in the terminal and the HTML report."""
        self.reports.append((name, Path(path)))

    def fail_run(self, type: str, title: str, message: str) -> None:
        """Fail the run for a reason of the extension's own; an exit code that is already non-zero stays."""
        self.exit_reasons.append(ExitReason(type=type, title=title, message=message))
        if self.exit_code == ExitCode.OK:
            self.exit_code = ExitCode.FAILURES

    @property
    def exit_reason_titles(self) -> list[str]:
        """Distinct titles, in the order extensions gave them."""
        return list(dict.fromkeys(reason.title for reason in self.exit_reasons))

    def all_reports(self) -> list[tuple[str, Path]]:
        """Every report this run writes: enabled built-in formats, then the ones extensions added."""
        config = self.config.reports
        built_in = []
        for format in ReportFormat:
            if config.get(format).enabled:
                path = config.get_path(format)
                # Point at the page itself so it opens in one click.
                if format == ReportFormat.HTML:
                    path = path / "index.html"
                built_in.append((format.display_name, path))
        return [*built_in, *self.reports]

    def summary(self) -> SummaryData:
        """Reduce the run so far into the numbers reports and the terminal share."""
        raise NotImplementedError

    def write_internal_error(self, exception: BaseException) -> Path | None:
        """Write a file describing an internal error for a bug report; `None` without a cache or on a write failure."""
        cache = self.config.cache
        if not cache.enabled:
            return None
        from schemathesis.reporting.internal_errors import write_internal_error

        schema = self.api_schema
        project_title = schema.config.named_project_title(schema.title) if schema is not None else None
        return write_internal_error(
            effective_directory(cache.directory, project_title),
            exception=exception,
            config=self.config,
            phase=self.current_phase.display if self.current_phase is not None else None,
            operations=self.operations_in_progress,
        )

    def on_event(self, event: events.EngineEvent) -> None:
        if isinstance(event, LoadingFinished):
            # The schema's title selects the project, which may have its own baseline and warnings.
            self.config = event.config
            self.warning_collector.config = event.config
            self.statistic.baseline = load_baseline(event.config)
            self.find_operation_by_label = event.find_operation_by_label
            self.status_name_for_code = event.status_name_for_code
            self.api_schema = event.api_schema
            self.specification = event.specification
            self.api_statistic = event.statistic
            self.warning_collector.on_unmatched_filters(event.statistic)
        elif isinstance(event, events.PhaseStarted):
            self.current_phase = event.phase.name
        elif isinstance(event, events.ScenarioStarted) and event.label is not None:
            self.operations_in_progress.append(event.label)
        elif isinstance(event, events.ScenarioFinished) and event.label in self.operations_in_progress:
            self.operations_in_progress.remove(event.label)
        elif isinstance(event, events.Interrupted) and self.api_statistic is None:
            # Interrupted while loading the schema, so no engine run follows to settle the exit code.
            self.exit_code = ExitCode.INTERRUPTED
        elif isinstance(event, events.EngineFinished):
            self.stop_reason = event.stop_reason
            # after_run failures arrive here.
            if event.failures:
                self.statistic.record_run_check_failures(event.failures, label=RUN_CHECKS_LABEL)
                self.exit_code = ExitCode.FAILURES
            self.warning_collector.on_engine_finished()
            # Decided once the run is over, since a later success can withdraw a warning.
            if self.warning_collector.fails_the_run() and self.exit_code == ExitCode.OK:
                self.exit_code = ExitCode.FAILURES
            self.on_engine_finished(event.stop_reason)
        elif isinstance(event, events.NonFatalError):
            self.errors.add(event)
            if isinstance(event.value, ConfigError) and not event.related_to_operation:
                self.exit_code = ExitCode.ERROR
            else:
                self.exit_code = ExitCode.FAILURES

    def on_aborted(self, exit_code: int) -> None:
        """Settle the state of a run that ended abnormally, usually before the engine could stop on its own."""
        self.exit_code = exit_code
        if self.stop_reason is None and exit_code == ExitCode.INTERRUPTED:
            self.stop_reason = StopReason.INTERRUPTED

    def on_engine_finished(self, stop_reason: StopReason) -> None:
        """Settle the exit code once the engine stops."""
        if stop_reason is StopReason.INTERRUPTED:
            # An interrupted run is incomplete, so what it found so far cannot pass or fail it.
            self.exit_code = ExitCode.INTERRUPTED
        else:
            self.check_nothing_tested(stop_reason)

    def check_nothing_tested(self, stop_reason: StopReason) -> None:
        """Turn a clean run that generated no test cases into a configuration error."""
        if (
            self.exit_code != ExitCode.OK
            or stop_reason is not StopReason.COMPLETED
            or self.api_statistic is None
            or self.statistic.total_cases
        ):
            return
        operations = self.api_statistic.operations
        if operations.total == 0:
            self.nothing_tested_reason = "The schema defines no API operations"
        elif operations.selected == 0:
            self.nothing_tested_reason = self.api_statistic.unsupported_selection or "No operations matched the filters"
        else:
            self.nothing_tested_reason = self.all_skipped_reason()
        self.exit_code = ExitCode.ERROR

    def all_skipped_reason(self) -> str:
        """Why every selected operation was skipped."""
        return "Every selected operation was skipped"

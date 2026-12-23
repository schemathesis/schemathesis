from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

from schemathesis.cli.commands.run.handlers.base import EventHandler
from schemathesis.cli.constants import ExitCode
from schemathesis.config import OutputConfig
from schemathesis.engine import StopReason, events
from schemathesis.reporting.gitlab import GitLabReportWriter

if TYPE_CHECKING:
    from schemathesis.cli.context import BaseExecutionContext


class GitLabReportHandler(EventHandler["BaseExecutionContext"]):
    __slots__ = ("writer", "stop_reason")

    def __init__(self, output: Path, config: OutputConfig, preserve_bytes: bool) -> None:
        self.writer = GitLabReportWriter(
            output=output, config=config, preserve_bytes=preserve_bytes, started_at=time.time()
        )
        # `None` until the engine finishes.
        self.stop_reason: StopReason | None = None

    def handle_event(self, ctx: BaseExecutionContext, event: events.EngineEvent) -> None:
        if isinstance(event, (events.ScenarioFinished, events.FuzzScenarioFinished)):
            self.writer.write(event.recorder)
        elif isinstance(event, events.EngineFinished):
            self.stop_reason = event.stop_reason

    def shutdown(self, ctx: BaseExecutionContext) -> None:
        # Failures and limits the user set are normal ways to end a scan. The exit code adds problems the engine
        # does not see, such as a crashed event handler or a run that tested nothing.
        completed = self.stop_reason in (
            StopReason.COMPLETED,
            StopReason.FAILURE_LIMIT,
            StopReason.MAX_TIME,
        ) and ctx.exit_code in (ExitCode.OK, ExitCode.FAILURES)
        self.writer.close(completed=completed)

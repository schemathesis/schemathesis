from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

from schemathesis.cli.commands.run.handlers.base import EventHandler
from schemathesis.config import OutputConfig
from schemathesis.engine import events
from schemathesis.reporting.gitlab import GitLabReportWriter

if TYPE_CHECKING:
    from schemathesis.cli.context import BaseExecutionContext


class GitLabReportHandler(EventHandler["BaseExecutionContext"]):
    __slots__ = ("writer",)

    def __init__(self, output: Path, config: OutputConfig, preserve_bytes: bool) -> None:
        self.writer = GitLabReportWriter(
            output=output, config=config, preserve_bytes=preserve_bytes, started_at=time.time()
        )

    def handle_event(self, ctx: BaseExecutionContext, event: events.EngineEvent) -> None:
        if isinstance(event, (events.ScenarioFinished, events.FuzzScenarioFinished)):
            self.writer.write(event.recorder)

    def shutdown(self, ctx: BaseExecutionContext) -> None:
        self.writer.close()

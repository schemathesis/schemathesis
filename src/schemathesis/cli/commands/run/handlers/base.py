from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from io import StringIO
from pathlib import Path
from queue import Queue
from typing import IO, TYPE_CHECKING, Any, Generic, TypeVar

import click

from schemathesis.cli.events import LoadingStarted
from schemathesis.cli.output import Indent, LoadingProgressManager, display_fatal_error, display_reports
from schemathesis.core.errors import HookExecutionError, LoaderError
from schemathesis.core.output.sanitization import url_or_path_for_output
from schemathesis.engine import events
from schemathesis.engine.recorder import RecordedScenario

if TYPE_CHECKING:
    from rich.console import Console

    from schemathesis.cli.context import BaseExecutionContext
    from schemathesis.config import OutputConfig

T = TypeVar("T", bound="BaseExecutionContext")
ItemT = TypeVar("ItemT")


class EventHandler(Generic[T]):
    def __init__(self, *args: Any, **params: Any) -> None: ...

    def handle_event(self, ctx: T, event: events.EngineEvent) -> None:
        raise NotImplementedError

    def start(self, ctx: T) -> None: ...

    def shutdown(self, ctx: T) -> None: ...


class BaseOutputHandler(EventHandler[T]):
    """Shared loading-spinner and fatal-error logic for CLI output handlers."""

    console: Console
    loading_manager: LoadingProgressManager | None

    def _on_loading_started(self, ctx: T, event: LoadingStarted) -> None:
        location = url_or_path_for_output(event.location, ctx.config.output.sanitization)
        assert location is not None
        self.loading_manager = LoadingProgressManager(console=self.console, location=location)
        self.loading_manager.start()

    def _finish_loading(self) -> None:
        assert self.loading_manager is not None
        self.loading_manager.stop()
        self.console.print(Indent(self.loading_manager.get_completion_message()))
        self.console.print()
        self.loading_manager = None

    def on_handler_error(self, ctx: T, handler: EventHandler, event: events.EngineEvent | None) -> None:
        """Show what the run found before `handler` failed on `event`, which is `None` for a failure in `start`."""
        try:
            if isinstance(event, events.FatalError) and handler is not self:
                self._on_fatal_error(ctx, event)
            elif handler is self or event is None or ctx.api_statistic is None:
                self.shutdown(ctx)
                display_reports(ctx)
            else:
                self._display_partial_results(ctx, event)
                click.echo()
        except click.Abort:
            # Ends the display of a fatal error.
            pass
        finally:
            self.shutdown(ctx)

    def _display_partial_results(self, ctx: T, event: events.EngineEvent) -> None:
        """Summarize an unfinished run; this handler has not seen `event` yet."""
        raise NotImplementedError

    def _on_fatal_error(self, ctx: T, event: events.FatalError) -> None:
        try:
            self.shutdown(ctx)
            report_path = None
            if not isinstance(event.exception, (LoaderError, HookExecutionError)):
                report_path = ctx.write_internal_error(event.exception)
            display_fatal_error(
                self.console,
                self.loading_manager,
                event,
                wait_for_schema=ctx.config.wait_for_schema,
                report_path=report_path,
            )
        finally:
            # Reports are written even when the run stops before testing
            display_reports(ctx)


TextOutput = IO[str] | StringIO | Path

WRITER_WORKER_JOIN_TIMEOUT = 10


class WriterWorker(threading.Thread):
    """A background thread that writes a report.

    Keeps whatever ended the thread so `join` can re-raise it, instead of silently truncating the report.
    """

    def __init__(self, *, name: str, target: Callable[..., None], kwargs: dict[str, Any]) -> None:
        super().__init__(name=name, target=target, kwargs=kwargs)
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            super().run()
        except Exception as exc:
            self.error = exc

    def join(self, timeout: float | None = WRITER_WORKER_JOIN_TIMEOUT) -> None:
        super().join(timeout)
        if self.error is not None:
            raise self.error


class BackgroundWriterHandler(EventHandler, Generic[ItemT]):
    """Hands report items to a writer thread; `None` on the queue tells the thread to finish."""

    __slots__ = ("queue", "worker")

    def __init__(self) -> None:
        self.queue: Queue[ItemT | None] = Queue()
        self.worker: WriterWorker | None = None

    def _start_writer(self, name: str, target: Callable[..., None], **kwargs: object) -> None:
        self.worker = WriterWorker(name=name, target=target, kwargs={**kwargs, "queue": self.queue})
        self.worker.start()

    def shutdown(self, ctx: BaseExecutionContext) -> None:
        self.queue.put(None)
        if self.worker is not None:
            self.worker.join()


class RecordedScenarioHandler(BackgroundWriterHandler[RecordedScenario]):
    """Hands every finished scenario's recorded interactions to a writer thread."""

    __slots__ = ("output", "config", "preserve_bytes")

    def __init__(self, output: TextOutput, config: OutputConfig, preserve_bytes: bool = False) -> None:
        super().__init__()
        self.output = output
        self.config = config
        self.preserve_bytes = preserve_bytes

    def handle_event(self, ctx: BaseExecutionContext, event: events.EngineEvent) -> None:
        # The file is created once loading ends, so a run refused after loading its schema leaves none.
        if self.worker is None and not isinstance(event, LoadingStarted):
            self.open_writer(ctx)
        if isinstance(event, (events.ScenarioFinished, events.FuzzScenarioFinished)):
            self.queue.put(event.recorder)

    def open_writer(self, ctx: BaseExecutionContext) -> None:
        raise NotImplementedError


def write_until_finished(
    writer: AbstractContextManager[object],
    open: Callable[[], None],
    write: Callable[[ItemT], None],
    queue: Queue[ItemT | None],
) -> None:
    with writer:
        open()
        while True:
            item = queue.get()
            if item is None:
                break
            write(item)

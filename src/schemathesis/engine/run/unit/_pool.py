from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from queue import Queue
from types import TracebackType
from typing import TYPE_CHECKING, Any

from schemathesis.core.errors import InvalidSchema
from schemathesis.core.result import Ok, Result
from schemathesis.engine.run import PhaseName
from schemathesis.schemas import APIOperation

if TYPE_CHECKING:
    from typing import Self

    from schemathesis.core.spec import Scheduler
    from schemathesis.engine.context import EngineContext


class DefaultScheduler:
    """Hands out operations in schema order."""

    def __init__(self, operations: list[Result[APIOperation, InvalidSchema]]) -> None:
        self.operations = iter(operations)
        self.lock = threading.Lock()

    def next_operation(self) -> Result[APIOperation, InvalidSchema] | None:
        """Thread-safe; `None` once all operations are handed out."""
        with self.lock:
            return next(self.operations, None)

    def release(self) -> None:
        """No layers, hence nothing to release."""


def split_results(
    operations: list[Result[APIOperation, InvalidSchema]],
) -> tuple[list[APIOperation], list[InvalidSchema]]:
    successes: list[APIOperation] = []
    errors: list[InvalidSchema] = []
    for result in operations:
        if isinstance(result, Ok):
            successes.append(result.ok())
        else:
            errors.append(result.err())
    return successes, errors


# Put on the events queue by each worker as it exits, so the consumer need not poll to notice.
WORKER_FINISHED = object()


class WorkerPool:
    def __init__(
        self,
        worker_count: int,
        scheduler: Scheduler,
        worker_factory: Callable,
        ctx: EngineContext,
        phase: PhaseName,
        suite_id: uuid.UUID,
    ) -> None:
        self.worker_count = worker_count
        self.scheduler = scheduler
        self.worker_factory = worker_factory
        self.ctx = ctx
        self.phase = phase
        self.suite_id = suite_id
        self.workers: list[threading.Thread] = []
        self.events_queue: Queue = Queue()

    def _run_worker(self, **kwargs: Any) -> None:
        try:
            self.worker_factory(**kwargs)
        finally:
            # A worker stopping mid-operation must not block the layer barrier forever
            self.scheduler.release()
            self.events_queue.put(WORKER_FINISHED)

    def start(self) -> None:
        for i in range(self.worker_count):
            worker = threading.Thread(
                target=self._run_worker,
                kwargs={
                    "ctx": self.ctx,
                    "phase": self.phase,
                    "events_queue": self.events_queue,
                    "scheduler": self.scheduler,
                    "suite_id": self.suite_id,
                },
                name=f"schemathesis_unit_tests_{i}",
                daemon=True,
            )
            self.workers.append(worker)
            worker.start()

    def stop(self) -> None:
        """Wait for every worker to finish."""
        for worker in self.workers:
            # A dropped stream may be closed on one of its own workers
            if worker is not threading.current_thread():
                worker.join()

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, ty: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None) -> None:
        if ty is not None:
            # The consumer stopped reading events, so wind workers down instead of running the phase to the end.
            self.ctx.stop()
        self.stop()

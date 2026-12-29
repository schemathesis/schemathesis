from __future__ import annotations

import threading
from collections.abc import Callable
from queue import Queue
from typing import TYPE_CHECKING

from schemathesis.core.errors import InvalidSchema
from schemathesis.core.result import Ok, Result
from schemathesis.schemas import APIOperation

if TYPE_CHECKING:
    from schemathesis.core.spec import Scheduler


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


# Put on the event queue by each worker as it exits, so the consumer need not poll to notice.
WORKER_FINISHED = object()


def create_workers(
    count: int, task: Callable[[], None], *, scheduler: Scheduler, event_queue: Queue
) -> list[threading.Thread]:
    def run_worker() -> None:
        try:
            task()
        finally:
            # A worker stopping mid-operation must not block the layer barrier forever
            scheduler.release()
            event_queue.put(WORKER_FINISHED)

    return [
        threading.Thread(target=run_worker, name=f"schemathesis_unit_tests_{index}", daemon=True)
        for index in range(count)
    ]

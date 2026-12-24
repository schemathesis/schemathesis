from __future__ import annotations

import threading
import time
from collections.abc import Hashable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from schemathesis.engine import StopReason


class BudgetExpired(KeyboardInterrupt):
    """Raised when the run's time budget is out, either for this operation's share or overall."""


@dataclass(slots=True)
class ExecutionControl:
    """Stop signal, time budget and failure limit of one run."""

    stop_event: threading.Event
    max_failures: int | None
    max_time: int | None
    is_continuous: bool
    _counted_failures: set[Hashable]
    has_reached_the_failure_limit: bool
    is_server_unavailable: bool
    # Set by the signal handler. A plain flag, because the lock in `stop_event` may already be held when Ctrl-C arrives.
    has_received_interrupt: bool
    _is_time_budget_spent: bool
    _start_time: float

    def __init__(
        self,
        stop_event: threading.Event,
        max_failures: int | None,
        max_time: int | None = None,
        is_continuous: bool = False,
        start_time: float | None = None,
    ) -> None:
        self.stop_event = stop_event
        self.max_failures = max_failures
        self.max_time = max_time
        self.is_continuous = is_continuous
        self._counted_failures = set()
        self.has_reached_the_failure_limit = False
        self.is_server_unavailable = False
        self.has_received_interrupt = False
        self._is_time_budget_spent = False
        self._start_time = time.monotonic() if start_time is None else start_time

    @property
    def deadline(self) -> float | None:
        """Monotonic instant the run must stop at; `None` when unbounded."""
        if self.max_time is None:
            return None
        return self._start_time + self.max_time

    @property
    def remaining_time(self) -> float | None:
        """Seconds left before the run must stop; `None` when unbounded."""
        deadline = self.deadline
        if deadline is None:
            return None
        if self._is_time_budget_spent:
            return 0.0
        return max(deadline - time.monotonic(), 0.0)

    @property
    def has_reached_time_limit(self) -> bool:
        if self.max_time is None:
            return False
        return self._is_time_budget_spent or time.monotonic() - self._start_time >= self.max_time

    def spend_time_budget(self) -> None:
        """Treat the time budget as spent, e.g. when a request timed out at the deadline a little early."""
        self._is_time_budget_spent = True

    @property
    def is_stopped(self) -> bool:
        return (
            self.is_interrupted
            or self.is_server_unavailable
            or self.has_reached_the_failure_limit
            or self.has_reached_time_limit
        )

    @property
    def can_start_testing(self) -> bool:
        """Whether a new phase may test anything; a spent time budget still buys continuous fuzzing one scenario."""
        if self.is_interrupted or self.is_server_unavailable or self.has_reached_the_failure_limit:
            return False
        return self.is_continuous or not self.has_reached_time_limit

    @property
    def is_interrupted(self) -> bool:
        return self.has_received_interrupt or self.stop_event.is_set()

    def stop(self) -> None:
        self.stop_event.set()

    def raise_dropped_interrupt(self) -> None:
        """Raise Ctrl-C again if the run goes on after it.

        Python drops exceptions raised in some places, such as garbage collection callbacks and `__del__`.
        """
        if self.has_received_interrupt and not self.stop_event.is_set():
            raise KeyboardInterrupt

    def count_failure(self, key: Hashable) -> None:
        """Count one failure towards the limit; a repeat under a time budget must not spend it twice."""
        if self.max_failures is not None:
            self._counted_failures.add(key)
            if len(self._counted_failures) >= self.max_failures:
                self.has_reached_the_failure_limit = True

    def reach_failure_limit(self) -> None:
        """Stop the run as if the failure budget were spent, e.g. on a failure without `continue-on-failure`."""
        self.has_reached_the_failure_limit = True

    @property
    def stop_reason(self) -> StopReason:
        from schemathesis.engine import StopReason

        # A user stop wins over the clock: an interrupt that lands past the deadline is still an interrupt.
        if self.is_interrupted:
            return StopReason.INTERRUPTED
        # Winding down after the server went away takes time; the clock must not take the credit for stopping.
        if self.is_server_unavailable:
            return StopReason.SERVER_UNAVAILABLE
        # Same for failures: workers may still be finishing when the deadline passes.
        if self.has_reached_the_failure_limit:
            return StopReason.FAILURE_LIMIT
        if self.has_reached_time_limit:
            return StopReason.MAX_TIME
        return StopReason.COMPLETED

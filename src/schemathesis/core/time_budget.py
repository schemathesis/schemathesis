"""Time limit of a test run, applied to every request the run sends and every wait before one."""

from __future__ import annotations

import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import NoReturn

from schemathesis.core.errors import is_read_timeout


class BudgetExpired(KeyboardInterrupt):
    """Raised when the run's time budget is out, either for this operation's share or overall."""


@dataclass(slots=True)
class TimeBudget:
    """Time a run may take; without a limit, requests keep their own timeouts."""

    limit: float | None = None
    start: float = field(default_factory=time.monotonic)
    # Lets requests through after the limit, under their usual timeout.
    allows_overtime: bool = False
    _is_cut: bool = field(init=False, default=False)

    @property
    def deadline(self) -> float | None:
        """Monotonic instant the run must stop at; `None` when unbounded."""
        return None if self.limit is None else self.start + self.limit

    @property
    def remaining(self) -> float | None:
        """Seconds left before the run must stop; `None` when unbounded."""
        deadline = self.deadline
        if deadline is None:
            return None
        return 0.0 if self._is_cut else max(deadline - time.monotonic(), 0.0)

    @property
    def is_spent(self) -> bool:
        return self.remaining == 0.0

    def ensure_time_left(self) -> None:
        """Raise `BudgetExpired` if no request may start anymore."""
        if self.is_spent and not self.allows_overtime:
            raise BudgetExpired

    def end(self) -> NoReturn:
        """Stop the run at its time limit."""
        # The clock may still show a few milliseconds left; every later check must agree the run is over.
        self._is_cut = True
        self.allows_overtime = False
        raise BudgetExpired from None

    def wait(self, seconds: float) -> None:
        """Sleep before a request; raises `BudgetExpired` at the time limit if that comes first."""
        remaining = self.remaining
        if remaining is None or seconds < remaining:
            time.sleep(seconds)
            return
        time.sleep(remaining)
        self.end()

    @contextmanager
    def limit_request(
        self, timeout: float | tuple[float, float] | None
    ) -> Generator[float | tuple[float, float] | None]:
        """Give a request the shorter of its timeout and the remaining time.

        Raises `BudgetExpired` if the request does not finish in the remaining time, or has none left to start with.
        """
        remaining = self.remaining
        self.ensure_time_left()
        # Only the caller of `Case.call` can pass a pair of timeouts.
        if not remaining or isinstance(timeout, tuple) or (timeout is not None and timeout <= remaining):
            yield timeout
            return
        from requests import RequestException, Timeout

        try:
            yield remaining
        except RequestException as exc:
            if not (isinstance(exc, Timeout) or is_read_timeout(exc)):
                raise
            self.end()

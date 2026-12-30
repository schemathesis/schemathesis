from __future__ import annotations

import time

import pytest

import schemathesis
from schemathesis.engine import context, control


class RunClock:
    """Clock that the time limit of a run is measured with; it stands still until a test moves it."""

    def __init__(self) -> None:
        self._start = self._now = time.monotonic()

    def monotonic(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def advance_to(self, seconds: float) -> None:
        """Move to `seconds` after the start, unless the clock is already there."""
        self._now = max(self._now, self._start + seconds)

    def advance_on_responses(self, *, seconds: float) -> None:
        """Make every response take `seconds`, so the time limit ends the run after a fixed number of them."""
        schemathesis.hook("after_call")(lambda context, case, response: self.advance(seconds))


@pytest.fixture
def run_clock(monkeypatch):
    clock = RunClock()
    monkeypatch.setattr(control, "time", clock)
    monkeypatch.setattr(context, "time", clock)
    return clock

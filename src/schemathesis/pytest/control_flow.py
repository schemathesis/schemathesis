from __future__ import annotations

import unittest
from collections.abc import Callable
from functools import partial, wraps
from types import TracebackType
from typing import NoReturn

import pytest
from hypothesis.errors import UnsatisfiedAssumption

from schemathesis.core.control import SkipTest


def fail_on_no_matches(node_id: str) -> NoReturn:
    pytest.fail(f"Test function {node_id} does not match any API operations and therefore has no effect")


class FailuresWinOverSkips:
    """Raises the last failure of the test body when data generation skips the test after it."""

    __slots__ = ("_failure", "_handle", "_inner_test", "_traceback")

    def __init__(self, test: Callable) -> None:
        self._failure: BaseException | None = None
        self._traceback: TracebackType | None = None
        # Test methods are bound to their class instance with `partial`; error placeholders have no Hypothesis test.
        self._handle = getattr(test.func if isinstance(test, partial) else test, "hypothesis", None)

    def __enter__(self) -> None:
        if self._handle is None:
            return
        inner_test = self._inner_test = self._handle.inner_test

        @wraps(inner_test)
        def remember_failure(*args: object, **kwargs: object) -> object:
            __tracebackhide__ = True
            try:
                return inner_test(*args, **kwargs)
            except UnsatisfiedAssumption:
                raise
            except unittest.SkipTest:
                # The test itself decided to skip, like with `pytest.skip`.
                self._failure = None
                raise
            except (Exception, pytest.fail.Exception) as exc:
                self._failure = exc
                # Leaves out the frames the exception collects on its way through Hypothesis.
                self._traceback = exc.__traceback__
                raise

        self._handle.inner_test = remember_failure

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        __tracebackhide__ = True
        if self._handle is not None:
            self._handle.inner_test = self._inner_test
        if self._failure is not None and isinstance(exc, (SkipTest, unittest.SkipTest)):
            raise self._failure.with_traceback(self._traceback) from None

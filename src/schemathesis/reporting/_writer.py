"""Shared behaviour of report writers."""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from types import TracebackType
from typing import IO, TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Self

TextOutput = IO[str] | StringIO | Path


class ReportWriter:
    """Context manager that closes the report on exit."""

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()


class StreamWriter(ReportWriter):
    """Writer that appends to an open text stream, closing it only when it opened the file itself."""

    def __init__(self, output: TextOutput) -> None:
        self._output = output
        self._stream: IO[str] | None = None
        self._owned_file: IO[str] | None = None

    def _open_stream(self) -> IO[str]:
        if isinstance(self._output, Path):
            self._owned_file = open(self._output, "w", encoding="utf-8")  # noqa: SIM115
            self._stream = self._owned_file
        else:
            self._stream = self._output
        return self._stream

    def close(self) -> None:
        if self._owned_file is not None:
            self._owned_file.close()
            self._owned_file = None
        self._stream = None

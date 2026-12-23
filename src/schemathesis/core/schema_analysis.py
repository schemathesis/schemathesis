from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from schemathesis.core.warnings import SchemathesisWarning


class SchemaWarning(Protocol):
    operation_label: str | None

    @property
    def kind(self) -> SchemathesisWarning: ...  # pragma: no cover

    @property
    def message(self) -> str: ...  # pragma: no cover

    @property
    def group(self) -> str | None:
        """Key that collapses warnings sharing the same cause into one display block."""
        return None


@dataclass(slots=True)
class UnsupportedFieldWarning(SchemaWarning):
    """A request field Schemathesis leaves out of every generated message."""

    operation_label: str | None
    field: str
    reason: str

    @property
    def kind(self) -> SchemathesisWarning:
        return SchemathesisWarning.UNSUPPORTED_FIELD

    @property
    def message(self) -> str:
        return f"`{self.field}` - {self.reason}"

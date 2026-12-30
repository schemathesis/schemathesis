from __future__ import annotations

from dataclasses import dataclass

from schemathesis.config._diff_base import DiffBase


@dataclass(repr=False, slots=True)
class ServersConfig(DiffBase):
    variables: dict[str, str]

    def __init__(self, *, variables: dict[str, str] | None = None) -> None:
        self.variables = variables or {}

    @classmethod
    def from_dict(cls, data: dict) -> ServersConfig:
        return cls(variables=data.get("variables", {}))._mark_source_keys(data)

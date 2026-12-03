from __future__ import annotations

from enum import StrEnum, unique
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import hypothesis


@unique
class HealthCheck(StrEnum):
    data_too_large = "data_too_large"
    filter_too_much = "filter_too_much"
    too_slow = "too_slow"
    large_base_example = "large_base_example"
    function_scoped_fixture = "function_scoped_fixture"
    differing_executors = "differing_executors"
    nested_given = "nested_given"
    all = "all"

    def as_hypothesis(self) -> list[hypothesis.HealthCheck]:
        from hypothesis import HealthCheck

        if self.name == "all":
            return list(HealthCheck)

        return [HealthCheck[self.name]]

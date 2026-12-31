from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from hypothesis import settings
    from hypothesis import strategies as st


@lru_cache
def default_settings() -> settings:
    from hypothesis import HealthCheck, Phase, Verbosity, settings

    return settings(
        database=None,
        max_examples=1,
        deadline=None,
        verbosity=Verbosity.quiet,
        phases=(Phase.generate,),
        suppress_health_check=list(HealthCheck),
    )


T = TypeVar("T")


def generate_one(strategy: st.SearchStrategy[T], suppress_health_check: list | None = None) -> T:
    examples: list[T] = []
    add_single_example(strategy, examples, suppress_health_check)
    return examples[0]


@lru_cache(maxsize=512)
def can_generate(strategy: st.SearchStrategy) -> bool:
    """Whether `strategy` has values; one for conflicting constraints may reject every draw instead of being empty."""
    from hypothesis._settings import local_settings
    from hypothesis.errors import Unsatisfiable

    try:
        # Inside another test, Hypothesis reads the permission to nest tests from the current default settings.
        with local_settings(default_settings()):
            generate_one(strategy)
    except Unsatisfiable:
        return False
    return True


def generate_many(strategy: st.SearchStrategy[T], max_examples: int, *, seed: int = 0) -> list[T]:
    """Up to `max_examples` values; past the first, which is the simplest one, they are random."""
    examples: list[T] = []
    _add_examples(strategy, examples, None, max_examples, seed)
    return examples


def add_single_example(
    strategy: st.SearchStrategy[T], examples: list[T], suppress_health_check: list | None = None
) -> None:
    _add_examples(strategy, examples, suppress_health_check, 1)


def _add_examples(
    strategy: st.SearchStrategy[T],
    examples: list[T],
    suppress_health_check: list | None,
    max_examples: int,
    seed: int = 0,
) -> None:
    import hypothesis
    from hypothesis import given, settings

    applied_settings = settings(default_settings(), max_examples=max_examples)
    if suppress_health_check is not None:
        applied_settings = settings(applied_settings, suppress_health_check=suppress_health_check)

    @given(strategy)
    @applied_settings
    def example_generating_inner_function(ex: T) -> None:
        examples.append(ex)

    # Private Hypothesis attribute that sets the example database key; there is no public API for it.
    example_generating_inner_function._hypothesis_internal_database_key = b""  # type: ignore[attr-defined]

    # Seed strategy draws so `generate_one(strategy)` is deterministic across processes.
    example_generating_inner_function = hypothesis.seed(seed)(example_generating_inner_function)

    example_generating_inner_function()

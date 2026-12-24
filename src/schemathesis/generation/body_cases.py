"""Test cases for specifications that describe only the body of a request."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from hypothesis import strategies as st

from schemathesis import auths
from schemathesis.core import NotSet
from schemathesis.core.control import SkipTest
from schemathesis.core.timing import Instant
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.reporting import UnsatisfiableSchema
from schemathesis.generation.jsonschema.builder import EMPTY_STRATEGY
from schemathesis.generation.meta import PhaseInfo, TestPhase, build_phase_data, uniform_metadata
from schemathesis.hooks import HookContext, apply_to_all_dispatchers

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    from schemathesis.auths import AuthStorage
    from schemathesis.core import Body
    from schemathesis.core.parameters import ContainerName
    from schemathesis.generation.case import Case
    from schemathesis.hooks import HookDispatcher
    from schemathesis.schemas import APIOperation

# Shared by every draw, so it is built once.
_NONE_STRATEGY: st.SearchStrategy[None] = st.none()


def draw_parameters(
    draw: Callable,
    container: ContainerName,
    value: NotSet | dict[str, Any] | None,
    *,
    operation: APIOperation,
    context: HookContext,
    hooks: HookDispatcher | None,
    generation_mode: GenerationMode,
) -> dict[str, Any] | None:
    """Parameters the schema does not describe: the given `value`, if any, after hooks."""
    strategy = _NONE_STRATEGY if value is None or isinstance(value, NotSet) else st.just(value)
    return draw(
        apply_to_all_dispatchers(operation, context, hooks, strategy, container, generation_mode=generation_mode)
    )


@st.composite
def body_cases(
    draw: Callable,
    *,
    operation: APIOperation,
    bodies: SearchStrategy[Body],
    # Containers that hooks can change, with their explicitly given values.
    parameters: Mapping[ContainerName, dict[str, Any] | None],
    hooks: HookDispatcher | None,
    auth_storage: AuthStorage | None,
    phase: TestPhase,
    # Only negative test cases are requested.
    skip: bool,
    # Shown when no body is valid.
    unsatisfiable_reason: str,
) -> Case:
    """Positive test cases with a body from `bodies`."""
    if skip:
        raise SkipTest(f"Negative test cases are not available for {operation.schema.specification.name} operations")
    started_at = Instant()
    context = HookContext(operation=operation)
    bodies = apply_to_all_dispatchers(
        operation, context, hooks, bodies, "body", generation_mode=GenerationMode.POSITIVE
    )
    if bodies is EMPTY_STRATEGY:
        # Drawing from it only rejects the input, which stateful testing reads as nothing to test.
        raise UnsatisfiableSchema(f"Cannot generate test data for `{operation.label}`\n\n{unsatisfiable_reason}")
    body = draw(bodies)
    containers = {
        name: draw_parameters(
            draw,
            name,
            value,
            operation=operation,
            context=context,
            hooks=hooks,
            generation_mode=GenerationMode.POSITIVE,
        )
        for name, value in parameters.items()
    }
    case = operation.Case(
        path_parameters=containers.get("path_parameters"),
        headers=containers.get("headers"),
        cookies=containers.get("cookies"),
        query=containers.get("query"),
        body=body,
        _meta=uniform_metadata(
            mode=GenerationMode.POSITIVE,
            phase=PhaseInfo(name=phase, data=build_phase_data(phase, "Positive test case")),
            generation_time=started_at.elapsed,
        ),
    )
    auths.set_on_case(case, auths.AuthContext(operation=operation, app=operation.app), auth_storage)
    return case

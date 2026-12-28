"""Test cases for specifications that describe only the body of a request."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from hypothesis import strategies as st

from schemathesis import auths
from schemathesis.core import NotSet
from schemathesis.core.control import SkipTest
from schemathesis.core.parameters import ValueSource
from schemathesis.core.timing import Instant
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.reporting import UnsatisfiableSchema, unsatisfiable_cause
from schemathesis.generation.jsonschema.builder import EMPTY_STRATEGY
from schemathesis.generation.meta import PhaseData, PhaseInfo, TestPhase, build_phase_data, uniform_metadata
from schemathesis.hooks import HookContext, apply_container_hooks

if TYPE_CHECKING:
    from hypothesis.strategies import SearchStrategy

    from schemathesis.auths import AuthStorage
    from schemathesis.core import Body
    from schemathesis.core.parameters import ContainerName
    from schemathesis.generation.case import Case
    from schemathesis.generation.dictionaries import DictionaryDraw
    from schemathesis.hooks import HookDispatcher
    from schemathesis.python._constants.pool import ConstantDraw
    from schemathesis.schemas import APIOperation

# Shared by every draw, so it is built once.
_NONE_STRATEGY: st.SearchStrategy[None] = st.none()


def draw_case(
    draw: Callable,
    *,
    operation: APIOperation,
    context: HookContext,
    hooks: HookDispatcher | None,
    auth_storage: AuthStorage | None,
    body: Body,
    # Containers that hooks can change, with their explicitly given values.
    parameters: Mapping[ContainerName, NotSet | dict[str, Any] | None],
    mode: GenerationMode,
    phase: TestPhase,
    started_at: Instant,
    media_type: str | None = None,
    constants_draws: tuple[ConstantDraw, ...] = (),
    dictionary_draws: tuple[DictionaryDraw, ...] = (),
    # What makes the case valid or invalid, if there is more to say than its mode.
    phase_data: PhaseData | None = None,
) -> Case:
    """A case with `body` and the parameters the schema does not describe, after hooks and auth."""
    containers: dict[ContainerName, dict[str, Any] | None] = {}
    for name, value in parameters.items():
        # Hooks may change the value in place, and later cases start from the same one.
        strategy = _NONE_STRATEGY if value is None or isinstance(value, NotSet) else st.just(dict(value))
        containers[name] = draw(apply_container_hooks(operation, context, hooks, strategy, name, generation_mode=mode))
    description = "Positive test case" if mode.is_positive else "Negative test case"
    case = operation.Case(
        path_parameters=containers.get("path_parameters"),
        headers=containers.get("headers"),
        cookies=containers.get("cookies"),
        query=containers.get("query"),
        body=body,
        media_type=media_type,
        _meta=uniform_metadata(
            mode=mode,
            phase=PhaseInfo(name=phase, data=phase_data or build_phase_data(phase, description)),
            generation_time=started_at.elapsed,
            constants_draws=constants_draws,
            dictionary_draws=dictionary_draws,
        ),
    )
    headers = parameters.get("headers")
    case._record_hook_headers(headers if isinstance(headers, dict) else {}, ValueSource.DATA_GENERATION_HOOK)
    auths.set_on_case(case, auths.AuthContext(operation=operation, app=operation.app), auth_storage)
    return case


@st.composite
def body_cases(
    draw: Callable,
    *,
    operation: APIOperation,
    bodies: SearchStrategy[Body],
    parameters: Mapping[ContainerName, dict[str, Any] | None],
    hooks: HookDispatcher | None,
    auth_storage: AuthStorage | None,
    phase: TestPhase,
    # Only negative test cases are requested.
    skip: bool,
) -> Case:
    """Positive test cases with a body from `bodies`."""
    if skip:
        raise SkipTest(f"Negative test cases are not available for {operation.schema.specification.name} operations")
    started_at = Instant()
    context = HookContext(operation=operation)
    bodies = apply_container_hooks(operation, context, hooks, bodies, "body", generation_mode=GenerationMode.POSITIVE)
    if bodies is EMPTY_STRATEGY:
        # Drawing from it only rejects the input, which stateful testing reads as nothing to test.
        raise UnsatisfiableSchema(unsatisfiable_cause(operation))
    return draw_case(
        draw,
        operation=operation,
        context=context,
        hooks=hooks,
        auth_storage=auth_storage,
        body=draw(bodies),
        parameters=parameters,
        mode=GenerationMode.POSITIVE,
        phase=phase,
        started_at=started_at,
    )

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from requests.structures import CaseInsensitiveDict

from schemathesis.checks import CheckContext, ChecksConfig, collect_after_run_failures
from schemathesis.generation import overrides
from schemathesis.generation.overrides import Override

if TYPE_CHECKING:
    from schemathesis.core.failures import Failure
    from schemathesis.engine.context import EngineContext, TransportKwargs
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.engine.run import PhaseName
    from schemathesis.schemas import APIOperation


def run_after_run_checks(ctx: EngineContext, *, completed: bool) -> tuple[list[Failure], list[str]]:
    """Failures from class-based checks' `after_run`, and the names of checks it skipped on a partial run."""
    if completed:
        return collect_after_run_failures(ctx.config, ctx.checks, dict(ctx.get_transport_kwargs())), []
    return [], [name for name, _ in ctx.checks.for_run()]


@dataclass(slots=True)
class CheckContextData:
    """Per-operation configuration a check context is built from."""

    override: Override
    auth: tuple[str, str] | None
    headers: CaseInsensitiveDict | None
    config: ChecksConfig
    transport_kwargs: TransportKwargs

    def to_check_context(
        self, ctx: EngineContext, *, recorder: ScenarioRecorder, phase: PhaseName | None
    ) -> CheckContext:
        return CheckContext(
            override=self.override,
            auth=self.auth,
            headers=self.headers,
            config=self.config,
            transport_kwargs=dict(self.transport_kwargs),
            recorder=recorder,
            response_checks=ctx.checks.for_responses(),
            phase=phase,
            auth_enforced_operations=ctx.checks.auth_enforced_operations,
            followed_location_paths=ctx.checks.followed_location_paths,
        )


def collect_check_context_data(*, operation: APIOperation, ctx: EngineContext, phase: str | None) -> CheckContextData:
    headers = ctx.config.headers_for(operation=operation)
    return CheckContextData(
        override=overrides.for_operation(ctx.config, operation=operation),
        auth=ctx.config.auth_for(operation=operation),
        headers=CaseInsensitiveDict(headers) if headers else None,
        config=ctx.config.checks_config_for(operation=operation, phase=phase),
        transport_kwargs=ctx.get_transport_kwargs(operation=operation),
    )


@dataclass(slots=True)
class CheckContextCache:
    """Per-operation check contexts; operation config stays constant for the whole run."""

    _cache: dict[str, CheckContextData] = field(default_factory=dict)

    def get_or_create(self, *, operation: APIOperation, ctx: EngineContext, phase: str | None) -> CheckContextData:
        label = operation.label
        cached = self._cache.get(label)
        if cached is None:
            cached = collect_check_context_data(operation=operation, ctx=ctx, phase=phase)
            self._cache[label] = cached
        return cached

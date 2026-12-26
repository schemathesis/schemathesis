from __future__ import annotations

from typing import Any

from schemathesis.cli.commands.run.context import ExecutionContext
from schemathesis.cli.commands.run.handlers.output import OutputHandler
from schemathesis.cli.executor import execute_event_loop
from schemathesis.cli.loaders import into_event_stream
from schemathesis.config import ProjectConfig, SchemathesisWarning
from schemathesis.engine import from_schema


def execute(
    *,
    location: str,
    config: ProjectConfig,
    filter_options: dict[str, Any],
    args: list[str],
    params: dict[str, Any],
    startup_warnings: list[tuple[SchemathesisWarning | None, str]],
) -> None:
    event_stream = into_event_stream(
        location=location,
        config=config,
        filter_options=filter_options,
        engine_callback=lambda schema: from_schema(schema).execute(),
    )
    execute_event_loop(
        event_stream,
        config=config,
        args=args,
        params=params,
        output_handler=OutputHandler(config=config),
        context_factory=lambda config: ExecutionContext(
            config=config,
            startup_warnings=startup_warnings,
            baseline_update=params.get("baseline_update", False),
            baseline_prune=params.get("baseline_prune", False),
        ),
    )

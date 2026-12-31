from __future__ import annotations

import textwrap
import time
from dataclasses import dataclass, field
from json.decoder import JSONDecodeError
from pathlib import Path
from typing import TYPE_CHECKING

import click

from schemathesis.cli.commands.run.context import PHASE_STATUS_PRIORITY
from schemathesis.cli.commands.run.handlers.base import BaseOutputHandler
from schemathesis.cli.events import LoadingFinished, LoadingStarted
from schemathesis.cli.output import (
    Indent,
    LoadingProgressManager,
    SpinnerProgressManager,
    display_api_operations,
    display_errors,
    display_failures,
    display_final_line,
    display_header,
    display_section_name,
    display_summary_counts,
    display_summary_footer,
    display_warning_blocks,
    duration_phrase,
    format_duration,
    get_status_icon,
    issue_parts,
    list_block,
    make_console,
    make_progress_bar,
    print_lines,
    reauth_summary_lines,
    style,
    unmatched_filter_block,
    warning_items,
)
from schemathesis.config import ProjectConfig
from schemathesis.core import SpecificationFeature
from schemathesis.core.errors import TooDeeplyNested
from schemathesis.core.failures import case_header, reason_phrase
from schemathesis.core.output import (
    BINARY_PAYLOAD,
    EMPTY_PAYLOAD,
    escape_nonprintable,
    format_response_payload,
    pluralize,
)
from schemathesis.core.output.sanitization import url_or_path_for_output
from schemathesis.core.timing import Instant
from schemathesis.core.transport import Response, StatusClass, status_label
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.engine import Status, StopReason, events
from schemathesis.engine.errors import never_reached_server
from schemathesis.engine.run import INTERNAL_PHASES, REPEATED_PHASES, UNIT_PHASES, PhaseName
from schemathesis.engine.run.auth_bootstrap import AuthBootstrapPayload
from schemathesis.engine.run.dictionary_loading import MAX_SOURCE_REQUESTS, DictionaryLoad
from schemathesis.engine.run.probes import ProbeOutcome, ProbeRun
from schemathesis.engine.summary import WarningBlock, WarningGroup, WarningItem

if TYPE_CHECKING:
    from rich.console import Console, RenderableType
    from rich.live import Live
    from rich.progress import Progress, TaskID
    from rich.text import Text

    from schemathesis.cli.commands.run.context import ExecutionContext
    from schemathesis.config import OutputConfig
    from schemathesis.core.spec import AuthFlowSteps
    from schemathesis.engine.run.cache import CacheReport
    from schemathesis.engine.run.setup import SetupPayload
    from schemathesis.generation.stateful.state_machine import ExtractionFailure

DICTIONARY_MISMATCH_REASON = "with entries that mostly fail the bound parameter's schema"


def _auth_bootstrap_line(payload: AuthBootstrapPayload, spec: AuthFlowSteps) -> Text:
    from rich.style import Style
    from rich.text import Text

    if payload.status == Status.SUCCESS:
        icon, color = "✅  ", "green"
        text = (
            f"signed up via {spec.register_operation} and logged in; disable with `auto-signup = false` under `[auth]`"
        )
    else:
        icon, color = "🚫  ", "red"
        detail = " ".join(f"{payload.status_code or ''} {payload.message or ''}".split())[:100]
        text = {
            "sign-up": f"no valid body could be generated for {spec.register_operation}"
            + (f": {detail}" if detail else ""),
            "register": f"{spec.register_operation} failed: {detail}",
            "login": f"{spec.login_operation} failed: {detail}",
            "extract": f"no token at {spec.token_pointer} in the {spec.login_operation} response",
        }[payload.failure_stage or ""]
        text += "; continuing without authentication"
    return Text.assemble(
        (icon, Style(color=color)), ("Auth: ", Style(color="bright_white", bold=True)), (text, Style(color=color))
    )


def _dictionary_load_line(load: DictionaryLoad) -> Text:
    from rich.style import Style
    from rich.text import Text

    text = f"{pluralize(load.entries, 'value')} from {load.operation}"
    details = [
        detail
        for detail, applies in (
            (f"{load.requests} requests", load.requests > 1),
            (f"{load.failed} failed", load.failed > 0),
            (f"capped at {MAX_SOURCE_REQUESTS}", load.capped),
        )
        if applies
    ]
    if details:
        text += f" ({', '.join(details)})"
    return Text.assemble(
        ("✅  ", Style(color="green")),
        (f"Dictionary `{load.dictionary}`: ", Style(color="bright_white", bold=True)),
        (text, Style(color="green")),
    )


def _server_unreachable(probes: list[ProbeRun]) -> bool:
    """Whether no probe could connect, because the connection was refused or timed out, so none reached a server."""
    return bool(probes) and all(never_reached_server(probe.error) for probe in probes)


def _format_cache_row(report: CacheReport | None) -> Text | None:
    """Render the `Cache:` row, or `None` if there is nothing to show."""
    from rich.text import Text

    if report is None:
        return None
    if not report.available:
        return Text("unavailable, running without cache")
    parts = []
    if report.replayed:
        parts.append(f"{pluralize(report.replayed, 'request')} replayed")
    if report.dropped:
        parts.append(f"{report.dropped} stale removed")
    if not parts:
        return None
    return Text(", ".join(parts))


def format_phase_stats(
    stats: dict[Status, int], *, width: int = 0, without_checks: bool, server_unavailable: bool
) -> list[str]:
    """Outcome counts of a phase, right-aligned to `width` so live updates do not shift the line."""
    parts = []
    if stats[Status.SUCCESS]:
        if without_checks:
            parts.append(f"⏭  {stats[Status.SUCCESS]:{width}d} without checks")
        else:
            parts.append(f"✅ {stats[Status.SUCCESS]:{width}d} passed")
    if stats[Status.FAILURE]:
        parts.append(f"❌ {stats[Status.FAILURE]:{width}d} failed")
    if stats[Status.ERROR]:
        suffix = "s" if stats[Status.ERROR] > 1 else ""
        parts.append(f"🚫 {stats[Status.ERROR]:{width}d} error{suffix}")
    skipped = stats[Status.SKIP] + stats.get(Status.INTERRUPTED, 0)
    if skipped:
        parts.append(f"⏭  {skipped:{width}d} skipped")
    if server_unavailable:
        parts.append("🚫 server stopped responding")
    return parts


def phase_status_icon(status: Status, stats: dict[Status, int]) -> str | None:
    """Icon for a finished phase whose scenario counts do not convey its status."""
    # A phase errors without any operation erroring once the server stops responding.
    if status == Status.ERROR:
        return "🚫"
    if phase_without_checks(status, stats):
        return "⏭ "
    return None


def phase_without_checks(status: Status, stats: dict[Status, int]) -> bool:
    """Scenarios that passed without any check applied to them leave the phase skipped."""
    return status == Status.SKIP and stats[Status.SUCCESS] > 0


def bold(option: str) -> str:
    return click.style(option, bold=True)


def _unvalidated_responses(by_media_type: dict[str, dict[str, set[str]]]) -> str:
    # Name the media type: responses in other media types of the same operations are still validated
    if len(by_media_type) == 1:
        return f"{next(iter(by_media_type))} responses"
    return f"responses in {len(by_media_type)} media types"


def _status_name(ctx: ExecutionContext, status_code: int) -> str:
    name = ctx.status_name(status_code)
    return f"{status_code} {reason_phrase(status_code)}" if name is None else name


def _short_status(ctx: ExecutionContext, status_code: int) -> str:
    return status_label(status_code, ctx.status_name)


def _status_codes_are_uninformative(ctx: ExecutionContext) -> bool:
    return ctx.specification is not None and not ctx.specification.supports_feature(
        SpecificationFeature.STATUS_CODE_ANALYSIS
    )


def _has_dictionaries(ctx: ExecutionContext) -> bool:
    assert ctx.specification is not None
    return ctx.specification.supports_feature(SpecificationFeature.OPERATION_DICTIONARIES)


# Methods that most often create a resource, in the order they are preferred when several
# operations could produce the same one.
_CREATING_METHODS = ("post", "put", "patch")


def _preferred_producer(labels: set[str]) -> str:
    """The one producer worth naming: a creating method first, then the shortest label."""

    def rank(label: str) -> tuple[int, int, str]:
        method = label.split(" ", 1)[0].lower()
        order = _CREATING_METHODS.index(method) if method in _CREATING_METHODS else len(_CREATING_METHODS)
        return (order, len(label), label)

    return min(labels, key=rank)


def _missing_test_data_advice(
    label: str,
    *,
    linked: set[str],
    stateful_ran: bool,
    exercised: set[str],
    linked_data_usable: set[str],
    producers: dict[str, set[str]],
    parameterless: set[str],
) -> tuple[str, str, str]:
    """What actually stands between this operation and real data, and the tip that addresses it.

    The cause is given for one operation and for several, because the group it belongs to is only
    known once every operation has been asked.
    """
    if label in parameterless:
        # Nothing was generated for it, so no value can be the reason the path was not found.
        return (
            "This operation declares no parameters, so an empty request was all there was to send",
            "These operations declare no parameters, so an empty request was all there was to send",
            "Check `--url`, and whether the schema describes everything these operations need",
        )
    if label not in linked:
        # The inferred graph knows more than the declared links do.
        candidates = producers.get(label)
        if candidates:
            producer = _preferred_producer(candidates)
            return (
                f"No links point to this operation - {producer} appears to provide the data it needs",
                f"No links point to these operations - {producer} appears to provide the data they need",
                f"Add a link from {producer}, or provide the identifiers it returns in your config file",
            )
        if candidates is not None:
            return (
                "No links point to this operation - nothing in the schema appears to provide the data it needs",
                "No links point to these operations - nothing in the schema appears to provide the data they need",
                "Schemathesis found no operation that creates this data - create it outside the test run and provide the identifiers in your config file",
            )
        return (
            "No links point to this operation",
            "No links point to these operations",
            "Provide realistic parameter values in your config file so tests can access existing resources",
        )
    if not stateful_ran:
        cause = "Reachable via links, but stateful testing did not run"
        return (cause, cause, "Enable the `stateful` phase so declared links can provide real identifiers")
    if label not in exercised:
        return (
            "Reachable via links, but stateful testing never reached it",
            "Reachable via links, but stateful testing never reached them",
            "Raise `phases.stateful.max-steps` or run longer so stateful testing reaches these operations",
        )
    if label in linked_data_usable:
        cause = "Generated values pointed to missing resources, linked ones did not"
        return (
            cause,
            cause,
            "Provide realistic parameter values in your config file so tests can access existing resources",
        )
    cause = "Reached via links, but the linked data was not usable"
    return (
        cause,
        cause,
        "Check the operations that create this data - their responses do not yield usable identifiers",
    )


def _detailed_block(
    title: str, warnings: dict[str, set[str]], suffix: str, tip: str, *, short_suffix: str
) -> WarningBlock:
    items = [
        WarningItem(text=label, details=sorted(messages), operation=label)
        for label, messages in sorted(warnings.items())
    ]
    return WarningBlock(
        title=title,
        count=len(warnings),
        entity="operation",
        suffix=suffix,
        short_suffix=short_suffix,
        groups=[WarningGroup(items=items, tips=[tip])],
    )


def _missing_auth_block(ctx: ExecutionContext) -> WarningBlock:
    missing_auth = ctx.warnings.missing_auth
    groups = [
        WarningGroup(
            heading=f"{_status_name(ctx, status_code)} ({pluralize(len(labels), 'operation')})",
            items=warning_items(labels),
        )
        for status_code, labels in missing_auth.items()
    ]
    # A warning needs responses, which come after the schema is loaded.
    assert ctx.api_schema is not None
    groups[-1].tips = [
        ctx.warnings.auth_flow_suggestion
        or f"Ensure valid authentication credentials are set via {ctx.api_schema.credential_options}"
    ]
    unauthenticated = ctx.status_code_for(StatusClass.UNAUTHENTICATED)
    forbidden = ctx.status_code_for(StatusClass.FORBIDDEN)
    statuses = f"{_short_status(ctx, unauthenticated)}/{_short_status(ctx, forbidden)}"
    return WarningBlock(
        title="Authentication failed",
        count=len({label for labels in missing_auth.values() for label in labels}),
        entity="operation",
        suffix=f" returned only {statuses} responses",
        short_suffix=f"returned only {statuses} responses",
        groups=groups,
        affects_verdict=True,
    )


def _missing_deserializer_block(ctx: ExecutionContext) -> WarningBlock:
    warnings = ctx.warnings.missing_deserializer
    groups = [
        WarningGroup(
            heading=f"{media_type} ({pluralize(len(operations), 'operation')})",
            items=[
                WarningItem(text=f"{label} ({', '.join(sorted(details))})", operation=label)
                for label, details in sorted(operations.items())
            ],
        )
        for media_type, operations in sorted(warnings.items())
    ]
    groups[-1].tips = ["Register a deserializer with `@schemathesis.deserializer()` to enable validation"]
    return WarningBlock(
        title="Schema validation skipped",
        count=len({label for operations in warnings.values() for label in operations}),
        entity="operation",
        suffix=f" cannot validate {_unvalidated_responses(warnings)} due to missing deserializers",
        short_suffix=f"cannot validate {_unvalidated_responses(warnings)}",
        groups=groups,
    )


def _missing_test_data_block(ctx: ExecutionContext) -> WarningBlock:
    """Operations nothing ever served, grouped by what would make them reachable."""
    missing = ctx.warnings.missing_test_data
    if _status_codes_are_uninformative(ctx):
        if _has_dictionaries(ctx):
            tip = "Provide argument values via a fuzz dictionary so queries can return data"
        else:
            tip = "Check the URL and credentials, or set values that exist on the server with a `map_body` hook"
        return list_block(
            "Missing test data",
            missing,
            " never returned data, preventing tests from reaching your API's core logic",
            [tip],
            short_suffix="never returned data",
            affects_verdict=True,
        )
    linked = ctx.warnings.linked_operations or set()
    stateful_ran = ctx.phases[PhaseName.STATEFUL_TESTING][0] != Status.SKIP
    labels_by_advice: dict[tuple[str, str, str], set[str]] = {}
    for label in missing:
        advice = _missing_test_data_advice(
            label,
            linked=linked,
            stateful_ran=stateful_ran,
            exercised=ctx.warnings.stateful_exercised,
            linked_data_usable=ctx.warnings.linked_data_usable,
            producers=ctx.warnings.resource_producers or {},
            parameterless=ctx.warnings.parameterless,
        )
        labels_by_advice.setdefault(advice, set()).add(label)
    if len(labels_by_advice) == 1:
        (_, _, tip), labels = next(iter(labels_by_advice.items()))
        groups = [WarningGroup(items=warning_items(labels), tips=[tip])]
    else:
        groups = [
            # The list that follows says how many there are when there is more than one.
            WarningGroup(
                heading=one if len(labels) == 1 else f"{many} ({len(labels)} operations)",
                items=warning_items(labels),
                tips=[tip],
            )
            for (one, many, tip), labels in sorted(labels_by_advice.items())
        ]
    codes = sorted(ctx.warnings.missing_test_data_codes) or [ctx.status_code_for(StatusClass.NOT_FOUND)]
    names = " or ".join(_status_name(ctx, code) for code in codes)
    return WarningBlock(
        title="Missing test data",
        count=len(missing),
        entity="operation",
        suffix=f" repeatedly returned {names}, preventing tests from reaching your API's core logic",
        short_suffix=f"repeatedly returned {' or '.join(_short_status(ctx, code) for code in codes)} responses",
        groups=groups,
        affects_verdict=True,
    )


def _one_line_response(response: Response, *, config: OutputConfig) -> str | None:
    """What the API said in `response`, or `None` when it has no readable text."""
    if response.status_line is not None:
        text = response.status_line
    else:
        text = format_response_payload(response, config=config)
        if text in (EMPTY_PAYLOAD, BINARY_PAYLOAD):
            return None
    return escape_nonprintable(" ".join(text.split()))


def _state_conflict_block(ctx: ExecutionContext) -> WarningBlock:
    """Operations that refused valid requests over the state of a resource, with what the API said about it."""
    items = []
    for label, conflict in sorted(ctx.warnings.state_conflict.items()):
        text = label
        # GraphQL responds with 200 to refused requests too.
        if not _status_codes_are_uninformative(ctx):
            share = "only" if conflict.is_only else "most often"
            text += f" ({share} {', '.join(_status_name(ctx, code) for code in conflict.codes)})"
        example = _one_line_response(conflict.example, config=ctx.config.output) if conflict.example else None
        items.append(WarningItem(text=text, details=[example] if example else [], operation=label))
    if not _has_dictionaries(ctx):
        source = "a `map_body` hook"
    elif _status_codes_are_uninformative(ctx):
        source = "a fuzz dictionary"
    else:
        source = "`parameters` in your config file"
    actions = [f"Use a resource that is ready via {source}", "run the operation it depends on first"]
    if any(conflict.has_body for conflict in ctx.warnings.state_conflict.values()):
        actions.append("send unique values from a `before_call` hook")
    return WarningBlock(
        title="State conflict",
        count=len(items),
        entity="operation",
        suffix=" never returned a successful response",
        short_suffix="never returned a successful response",
        groups=[
            WarningGroup(
                items=items,
                tips=[
                    "The requests were well-formed, but the resource state did not allow them. "
                    f"{', '.join(actions[:-1])}, or {actions[-1]}"
                ],
            )
        ],
        affects_verdict=True,
    )


def _low_valid_rate_block(ctx: ExecutionContext) -> WarningBlock:
    """The share of requests each operation accepted, and what turned the rest away."""
    reported = ctx.warnings.low_valid_rate_reported
    unreachable_dominates = False
    conflicts_dominate = False
    items = []
    for label in sorted(reported):
        for phase, rate in sorted(ctx.warnings.valid_rates.get(label, {}).items()):
            if rate.accepted and rate.rate < ctx.config.warnings.low_valid_rate.threshold:
                if rate.unreachable > max(rate.rejected, rate.conflicts):
                    unreachable_dominates = True
                    cause = f"{rate.unreachable} not found"
                elif rate.conflicts > rate.rejected:
                    conflicts_dominate = True
                    cause = f"{rate.conflicts} conflicts"
                else:
                    cause = f"{rate.rejected} rejected"
                items.append(
                    WarningItem(
                        text=f"{label} ({phase}): {rate.rate:.0%} accepted ({rate.accepted}/{rate.total}, {cause})",
                        operation=label,
                    )
                )
    if _status_codes_are_uninformative(ctx):
        if _has_dictionaries(ctx):
            advice = "provide argument values via a fuzz dictionary"
        else:
            advice = "set values that the server accepts with a `map_body` hook"
        tip = f"Most requests came back with errors; {advice}"
    elif unreachable_dominates:
        if _has_dictionaries(ctx):
            advice = "provide identifiers via examples or a dictionary"
        else:
            advice = "set values that exist on the server with a `map_body` hook, or `before_call` for coverage cases"
        tip = f"Most requests addressed resources that do not exist; {advice}"
    elif conflicts_dominate:
        tip = (
            "Most requests collided with existing resources, often with values repeated across cases; "
            "a `before_call` hook can give unique fields fresh values"
        )
    else:
        tip = "Most requests were refused on their data; the schema likely omits constraints the API enforces"
    return WarningBlock(
        title="Low valid-input rate",
        count=len(reported),
        entity="operation",
        suffix=" accepted few of the requests sent to it, leaving the logic behind them untested",
        short_suffix="accepted few of the requests sent to it",
        groups=[WarningGroup(items=items, tips=[tip])],
        affects_verdict=True,
    )


def warning_blocks(ctx: ExecutionContext) -> list[WarningBlock]:
    """Every warning the run raised, in the order the terminal shows them."""
    warnings = ctx.warnings
    blocks = []
    if warnings.missing_auth:
        blocks.append(_missing_auth_block(ctx))
    if warnings.rate_limited:
        rate_limited = ctx.status_code_for(StatusClass.RATE_LIMITED)
        blocks.append(
            list_block(
                "Rate limited",
                warnings.rate_limited,
                f" mostly returned {_status_name(ctx, rate_limited)}, leaving the logic behind them untested",
                ["Send requests no faster than the API allows with `--rate-limit`, e.g. `--rate-limit=100/m`"],
                short_suffix=f"mostly returned {_short_status(ctx, rate_limited)} responses",
                affects_verdict=True,
            )
        )
    if warnings.not_served:
        blocks.append(
            list_block(
                "Not served",
                warnings.not_served,
                " returned only statuses saying the server does not serve them, leaving them untested",
                ["Point `--url` at the server that serves these operations, or exclude them from the run"],
                short_suffix="returned only not-served statuses",
                affects_verdict=True,
            )
        )
    if warnings.base_url_mismatch:
        blocks.append(
            list_block(
                "Base URL may be missing a path",
                warnings.base_url_mismatch,
                " returned only 404 Not Found",
                [f"The schema declares a base path; try `--url {warnings.base_url_suggestion}`"],
                short_suffix="returned only 404 responses",
                affects_verdict=True,
            )
        )
    if warnings.missing_test_data:
        blocks.append(_missing_test_data_block(ctx))
    if warnings.state_conflict:
        blocks.append(_state_conflict_block(ctx))
    if warnings.validation_mismatch:
        blocks.append(
            list_block(
                "Schema validation mismatch",
                warnings.validation_mismatch,
                " mostly rejected generated data due to validation errors, "
                "indicating schema constraints don't match API validation",
                ["Check your schema constraints - API validation may be stricter than documented"],
                short_suffix="mostly rejected generated data",
                affects_verdict=True,
            )
        )
    if warnings.missing_deserializer:
        blocks.append(_missing_deserializer_block(ctx))
    if warnings.unused_openapi_auth:
        blocks.append(
            list_block(
                "Unused OpenAPI auth",
                warnings.unused_openapi_auth,
                " not defined in the schema",
                [],
                entity="configured auth scheme",
                short_suffix="not used in the schema",
            )
        )
    if warnings.dictionary_mismatch:
        blocks.append(
            list_block(
                "Dictionary mismatch",
                warnings.dictionary_mismatch,
                f" {DICTIONARY_MISMATCH_REASON}",
                ["Fix the entries, or bind the dictionary to a parameter whose schema they match"],
                entity="dictionary binding",
                short_suffix=DICTIONARY_MISMATCH_REASON,
            )
        )
    if warnings.unmatched_filter:
        blocks.append(unmatched_filter_block(warnings.unmatched_filter))
    if warnings.method_not_allowed:
        blocks.append(
            list_block(
                "Method Not Allowed",
                warnings.method_not_allowed,
                " consistently returned `405 Method Not Allowed`, skipped from later phases",
                ["Verify the server actually accepts these methods, or remove them from the schema if unsupported"],
                short_suffix="skipped after consistent 405 responses",
                affects_verdict=True,
            )
        )
    if warnings.unsupported_regex:
        blocks.append(
            _detailed_block(
                "Unsupported regex patterns",
                warnings.unsupported_regex,
                " with regex patterns Schemathesis cannot use as written",
                "Provide examples for these operations, or narrow the pattern",
                short_suffix="had unusable regex patterns",
            )
        )
    if warnings.low_valid_rate_reported:
        blocks.append(_low_valid_rate_block(ctx))
    if warnings.unresolvable_reference:
        blocks.append(
            _detailed_block(
                "Unresolvable references",
                warnings.unresolvable_reference,
                " skipped parts of the schema",
                "Resolve these references so the skipped parts get tested",
                short_suffix="had parts of the schema skipped",
            )
        )
    if warnings.unsupported_field:
        blocks.append(
            _detailed_block(
                "Unsupported fields",
                warnings.unsupported_field,
                " sent requests without some fields",
                "Fill these fields with a `map_body` hook, or `before_call` for coverage cases",
                short_suffix="had fields left out",
            )
        )
    if warnings.constants_extraction:
        blocks.append(
            list_block(
                "Constant reuse skipped",
                warnings.constants_extraction,
                " could not be scanned for constant reuse",
                ["Check that each `@schemathesis.python.constants` source returns your app or modules"],
                entity="registered source",
                short_suffix="could not be scanned",
            )
        )
    return blocks


def extraction_failure_reason(failure: ExtractionFailure) -> list[str]:
    """Why a link could not take the data it needs from a response."""
    if failure.error:
        if isinstance(failure.error, (JSONDecodeError, UnicodeDecodeError)):
            return ["Failed to parse JSON from response"]
        if isinstance(failure.error, TooDeeplyNested):
            return [str(failure.error)]
        return [f"{failure.error.__class__.__name__}: {failure.error}"]
    if failure.parameter_name == "body":
        lines = [f"Could not resolve request body via {failure.expression}"]
    else:
        lines = [f"Could not resolve parameter `{failure.parameter_name}` via `{failure.expression}`"]
    prefix = "$response.body"
    if failure.expression.startswith(prefix):
        lines.append(f"Path `{failure.expression[len(prefix) :]}` not found in response")
    return lines


def extraction_failure_steps(failure: ExtractionFailure) -> list[tuple[int, str]]:
    """Requests that led to the response, oldest first, as (status code, curl command)."""
    return [
        (
            response.status_code,
            case.as_reproduction_command(headers=dict(response.request.headers), verify=response.verify),
        )
        for case, response in reversed(failure.history)
    ]


def skipped_checks_lines(event: events.EngineFinished) -> list[str]:
    """Name the checks whose `after_run` an early stop left unrun, and why the run stopped."""
    if not event.skipped_checks:
        return []
    methods = ", ".join(f"{name}.after_run" for name in event.skipped_checks)
    return [style(f"  ⏭  Skipped {methods} ({event.stop_reason.skip_explanation})", fg="yellow")]


def display_setup(console: Console, payload: SetupPayload) -> None:
    """Print what setup learned about the API: probed capabilities, the cache, and sign-up."""
    from rich.style import Style
    from rich.table import Table
    from rich.text import Text

    cache_row = _format_cache_row(payload.cache)
    # Specifications without HTTP probes have nothing to report unless the cache does.
    if payload.probes or cache_row is not None:
        unreachable = _server_unreachable(payload.probes)
        if unreachable:
            header = Text.assemble(
                ("⚠️  ", Style(color="yellow")),
                ("API capabilities: unknown, server unreachable", Style(color="bright_white")),
            )
        else:
            header = Text.assemble(
                ("✅  ", Style(color="green")),
                ("API capabilities:", Style(color="bright_white")),
            )
        console.print(Indent(header))
        console.print()

        table = Table(
            show_header=False,
            box=None,
            padding=(0, 4),
            collapse_padding=True,
        )
        table.add_column("Capability", style=Style(color="bright_white", bold=True), no_wrap=True)
        table.add_column("Status", style="cyan")
        # Without a response, a probe measured nothing about the API.
        for probe_run in [] if unreachable else payload.probes:
            icon, style = {
                ProbeOutcome.SUCCESS: ("✓", Style(color="green")),
                ProbeOutcome.FAILURE: ("✘", Style(color="red")),
                ProbeOutcome.SKIP: ("⊘", Style(color="yellow")),
            }[probe_run.outcome]

            table.add_row(f"{probe_run.probe.name}:", Text(icon, style=style))

        if cache_row is not None:
            table.add_row("Cache:", cache_row)

        if table.row_count:
            console.print(Indent(table))
            console.print()
    auth = payload.auth
    # Users who provide credentials gain nothing from hearing that sign-up was skipped.
    if auth is not None and auth.spec is not None and auth.status != Status.SKIP:
        console.print(Indent(_auth_bootstrap_line(auth, auth.spec)))
        console.print()
    # Failed loads reach the Errors section instead.
    loaded = [load for load in payload.dictionaries if load.error is None]
    for load in loaded:
        console.print(Indent(_dictionary_load_line(load)))
    if loaded:
        console.print()


@dataclass(slots=True)
class SetupProgressManager(SpinnerProgressManager):
    def __init__(self, console: Console) -> None:
        from rich.text import Text

        SpinnerProgressManager.__init__(self, console, Text("Setting up", style="bright_white"))

    def get_completion_message(self) -> Text:
        """Message for an interrupted setup; a finished one is reported by its results."""
        from rich.style import Style
        from rich.text import Text

        return Text.assemble(
            ("⚡  ", Style(color="yellow")),
            (f"Setup interrupted after {format_duration(self.started_at.elapsed_ms)}", Style(color="white")),
        )


@dataclass(slots=True)
class OperationProgress:
    """Tracks individual operation progress."""

    label: str
    start_time: float
    task_id: TaskID


@dataclass(slots=True)
class UnitTestProgressManager:
    """Manages progress display for unit tests."""

    console: Console
    title: str
    current: int
    total: int
    started_at: Instant
    elapsed_ms: int

    # Progress components
    title_progress: Progress
    progress_bar: Progress
    operations_progress: Progress
    current_operations: dict[str, OperationProgress]
    stats: dict[Status, int]
    outcomes: dict[str, Status]
    stats_progress: Progress
    suffix: str
    live: Live | None

    # Task IDs
    title_task_id: TaskID | None
    progress_task_id: TaskID | None
    stats_task_id: TaskID

    is_interrupted: bool
    server_unavailable: bool

    def __init__(
        self,
        *,
        console: Console,
        title: str,
        total: int,
    ) -> None:
        from rich.progress import (
            Progress,
            SpinnerColumn,
            TextColumn,
            TimeElapsedColumn,
        )
        from rich.style import Style

        self.console = console
        self.title = title
        self.current = 0
        self.total = total
        self.started_at = Instant()
        self.elapsed_ms = 0

        # Initialize progress displays
        self.title_progress = Progress(
            TextColumn(""),
            SpinnerColumn("clock"),
            TextColumn("{task.description}", style=Style(color="white")),
            console=self.console,
        )
        self.title_task_id = None

        self.progress_bar = make_progress_bar(self.console, indent="    ", transient=False)
        self.progress_task_id = None

        self.operations_progress = Progress(
            TextColumn("  "),
            SpinnerColumn("dots"),
            TimeElapsedColumn(),
            TextColumn(" {task.fields[label]}"),
            console=self.console,
        )

        self.current_operations = {}
        self.outcomes = {}

        self.stats_progress = Progress(
            TextColumn("    "),
            TextColumn("{task.description}"),
            console=self.console,
        )
        self.stats_task_id = self.stats_progress.add_task("")
        self.suffix = ""
        self.stats = {
            Status.SUCCESS: 0,
            Status.FAILURE: 0,
            Status.SKIP: 0,
            Status.ERROR: 0,
            Status.INTERRUPTED: 0,
        }
        self.server_unavailable = False
        self._update_stats_display()

        self.live = None
        self.is_interrupted = False

    def _get_stats_message(self, *, live: bool = True, without_checks: bool = False) -> str:
        parts = format_phase_stats(
            self.stats,
            width=len(str(self.total)),
            without_checks=without_checks,
            server_unavailable=self.server_unavailable,
        )
        if self.suffix and live:
            parts.append(self.suffix)
        return "  ".join(parts)

    def set_suffix(self, suffix: str) -> None:
        self.suffix = suffix
        self._update_stats_display()

    def _update_stats_display(self) -> None:
        """Update the statistics display."""
        self.stats_progress.update(self.stats_task_id, description=self._get_stats_message())

    def start(self, *, show_live: bool = True) -> None:
        """Start progress display."""
        from rich.console import Group
        from rich.live import Live
        from rich.text import Text

        if not show_live:
            self.title_task_id = self.title_progress.add_task(self.title, total=self.total)
            self.progress_task_id = self.progress_bar.add_task("", total=self.total)
            return

        group = Group(
            self.title_progress,
            Text(),
            self.progress_bar,
            Text(),
            self.operations_progress,
            Text(),
            self.stats_progress,
        )

        self.live = Live(group, refresh_per_second=10, console=self.console, transient=True)
        self.live.start()

        # Initialize both progress displays
        self.title_task_id = self.title_progress.add_task(self.title, total=self.total)
        self.progress_task_id = self.progress_bar.add_task(
            "",  # Empty description as it's shown in title
            total=self.total,
        )

    def update_progress(self) -> None:
        """Update progress in both displays."""
        assert self.title_task_id is not None
        assert self.progress_task_id is not None

        self.current += 1
        self.title_progress.update(self.title_task_id, completed=self.current)
        self.progress_bar.update(self.progress_task_id, completed=self.current)

    def end_pass(self) -> None:
        """Add this pass to the phase's running time."""
        self.elapsed_ms += self.started_at.elapsed_ms

    def restart_pass(self, total: int | None = None) -> None:
        """A repeat under a budget walks the operations again; the totals keep counting."""
        self.current = 0
        self.current_operations.clear()
        self.started_at = Instant()
        if total is not None:
            self.total = total
            assert self.title_task_id is not None
            assert self.progress_task_id is not None
            self.title_progress.update(self.title_task_id, description=self.title, total=total, completed=0)
            self.progress_bar.update(self.progress_task_id, total=total, completed=0)

    def start_operation(self, label: str) -> None:
        """Start tracking new operation."""
        task_id = self.operations_progress.add_task("", label=label, start_time=time.monotonic())
        self.current_operations[label] = OperationProgress(label=label, start_time=time.monotonic(), task_id=task_id)

    def finish_operation(self, label: str) -> None:
        """Finish tracking operation."""
        if operation := self.current_operations.pop(label, None):
            if not self.current_operations:
                assert self.title_task_id is not None
                if self.current == self.total - 1:
                    description = f"  {self.title}"
                else:
                    description = self.title
                self.title_progress.update(self.title_task_id, description=description)
            self.operations_progress.update(operation.task_id, visible=False)

    def update_stats(self, label: str, status: Status) -> None:
        """Record an operation's outcome; a repeat under a budget retests it rather than adding one."""
        previous = self.outcomes.get(label)
        if previous is not None:
            if PHASE_STATUS_PRIORITY[status] <= PHASE_STATUS_PRIORITY[previous]:
                return
            self.stats[previous] -= 1
        self.outcomes[label] = status
        self.stats[status] += 1
        self._update_stats_display()

    def interrupt(self) -> None:
        # Workers may each report the same interrupt.
        if self.is_interrupted:
            return
        self.is_interrupted = True
        # A repeat walks the operations again, so what is left is what never reported at all.
        self.stats[Status.SKIP] += max(self.total - len(self.outcomes), 0)
        if self.live:
            self.stop()

    def stop(self) -> None:
        """Stop all progress displays."""
        if self.live:
            self.live.stop()

    def _get_status_icon(self) -> str:
        return get_status_icon(self.stats, is_interrupted=self.is_interrupted)

    def get_completion_message(self, icon: str | None = None, *, without_checks: bool = False) -> str:
        """Complete the phase and return status message."""
        icon = icon or self._get_status_icon()
        message = self._get_stats_message(live=False, without_checks=without_checks) or "No tests were run"
        duration_message = duration_phrase(self.elapsed_ms, interrupted=self.is_interrupted)
        return f"{icon}  {self.title} ({duration_message})\n\n    {message}"


@dataclass(slots=True)
class StatefulProgressManager:
    """Manages progress display for stateful testing."""

    console: Console
    title: str
    links_selected: int
    links_inferred: int
    links_total: int
    started_at: Instant
    elapsed_ms: int

    # Progress components
    title_progress: Progress
    progress_bar: Progress
    stats_progress: Progress
    live: Live | None

    # Task IDs
    title_task_id: TaskID | None
    progress_task_id: TaskID | None
    stats_task_id: TaskID

    # State
    scenarios: int
    links_covered: set[str]
    stats: dict[Status, int]
    is_interrupted: bool
    server_unavailable: bool

    def __init__(
        self, *, console: Console, title: str, links_selected: int, links_inferred: int, links_total: int
    ) -> None:
        from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
        from rich.style import Style

        self.console = console
        self.title = title
        self.links_selected = links_selected
        self.links_inferred = links_inferred
        self.links_total = links_total
        self.started_at = Instant()
        self.elapsed_ms = 0

        self.title_progress = Progress(
            TextColumn(""),
            SpinnerColumn("clock"),
            TextColumn("{task.description}", style=Style(color="bright_white")),
            console=self.console,
        )
        self.title_task_id = None

        self.progress_bar = Progress(
            TextColumn("    "),
            TimeElapsedColumn(),
            TextColumn("{task.fields[scenarios]:3d} scenarios  •  {task.fields[links]}"),
            console=self.console,
        )
        self.progress_task_id = None

        # Initialize stats progress
        self.stats_progress = Progress(
            TextColumn("    "),
            TextColumn("{task.description}"),
            console=self.console,
        )
        self.stats_task_id = self.stats_progress.add_task("")

        self.live = None

        # Initialize state
        self.scenarios = 0
        self.links_covered = set()
        self.stats = {
            Status.SUCCESS: 0,
            Status.FAILURE: 0,
            Status.ERROR: 0,
            Status.SKIP: 0,
        }
        self.is_interrupted = False
        self.server_unavailable = False

    def start(self, *, show_live: bool = True) -> None:
        """Start progress display."""
        from rich.console import Group
        from rich.live import Live
        from rich.text import Text

        # Initialize progress displays
        self.title_task_id = self.title_progress.add_task("Stateful")
        self.progress_task_id = self.progress_bar.add_task("", scenarios=0, links=self.links_text())

        # Create live display
        group = Group(
            self.title_progress,
            Text(),
            self.progress_bar,
            Text(),
            self.stats_progress,
        )
        if not show_live:
            return
        self.live = Live(group, refresh_per_second=10, console=self.console, transient=True)
        self.live.start()

    def stop(self) -> None:
        """Stop progress display."""
        if self.live:
            self.live.stop()

    def update(self, links_covered: set[str], status: Status | None = None) -> None:
        """Update progress and stats."""
        self.scenarios += 1
        self.links_covered.update(links_covered)

        if status is not None:
            self.stats[status] += 1

        self._update_progress_display()
        self._update_stats_display()

    def _update_progress_display(self) -> None:
        """Update the progress display."""
        assert self.progress_task_id is not None
        self.progress_bar.update(self.progress_task_id, scenarios=self.scenarios, links=self.links_text())

    def links_text(self) -> str:
        text = f"{len(self.links_covered)} covered / {self.links_selected} selected / {self.links_total} total"
        if self.links_inferred:
            text += f" ({self.links_inferred} inferred)"
        return text

    def _get_stats_message(self, *, without_checks: bool = False) -> str:
        """Get formatted stats message."""
        return "  ".join(
            format_phase_stats(self.stats, without_checks=without_checks, server_unavailable=self.server_unavailable)
        )

    def _update_stats_display(self) -> None:
        """Update the statistics display."""
        self.stats_progress.update(self.stats_task_id, description=self._get_stats_message())

    def _get_status_icon(self) -> str:
        return get_status_icon(self.stats, is_interrupted=self.is_interrupted)

    def interrupt(self) -> None:
        """Handle interruption."""
        self.is_interrupted = True
        if self.live:
            self.stop()

    def end_pass(self) -> None:
        """Add this pass to the phase's running time."""
        self.elapsed_ms += self.started_at.elapsed_ms

    def restart_pass(self) -> None:
        """A repeat under a budget draws new scenarios; the totals keep counting."""
        self.started_at = Instant()

    def get_completion_message(self, icon: str | None = None, *, without_checks: bool = False) -> tuple[str, str]:
        """Complete the phase and return status message."""
        icon = icon or self._get_status_icon()
        message = self._get_stats_message(without_checks=without_checks) or "No tests were run"
        return f"{icon}  {self.title} ({duration_phrase(self.elapsed_ms, interrupted=self.is_interrupted)})", message


@dataclass
class OutputHandler(BaseOutputHandler["ExecutionContext"]):
    config: ProjectConfig

    loading_manager: LoadingProgressManager | None = None
    setup_manager: SetupProgressManager | None = None
    unit_tests_manager: UnitTestProgressManager | None = None
    stateful_tests_manager: StatefulProgressManager | None = None
    # How many times each phase has started; under a time limit they repeat.
    started_at: Instant = field(default_factory=Instant)
    cycle_live: Live | None = None
    cycle_phase: PhaseName = PhaseName.FUZZING
    cycle_bar: Progress | None = None
    cycle_bar_task_id: TaskID | None = None
    cycle_links: str = ""
    # A phase that repeats under a budget keeps one manager, so its blocks stay a single block.
    repeat_managers: dict[PhaseName, UnitTestProgressManager | StatefulProgressManager] = field(default_factory=dict)
    repeat_statuses: dict[PhaseName, Status] = field(default_factory=dict)
    cycle_context: ExecutionContext | None = None
    # Under a budget, coverage passes that run back to back report as one block, printed once another phase starts.
    pending_coverage: UnitTestProgressManager | None = None
    # Phase the cycle line showed before a coverage pass took it over.
    cycle_phase_before_coverage: PhaseName | None = None
    # When the run last found a failure it had not seen before.
    last_failure_at: Instant | None = None
    seen_failures: int = 0

    console: Console = field(default_factory=make_console)

    def handle_event(self, ctx: ExecutionContext, event: events.EngineEvent) -> None:
        if isinstance(event, events.EngineStarted):
            # The budget runs from here, not from whatever schema loading took before it.
            self.started_at = Instant()
        if isinstance(event, events.PhaseStarted):
            self._on_phase_started(ctx, event)
        elif isinstance(event, events.PhaseFinished):
            self._on_phase_finished(ctx, event)
        elif isinstance(event, events.ScenarioStarted):
            self._on_scenario_started(event)
        elif isinstance(event, events.ScenarioFinished):
            self._on_scenario_finished(ctx, event)
        if isinstance(event, events.EngineFinished):
            self._display_results(ctx, event)
        elif isinstance(event, events.Interrupted):
            self._on_interrupted(event)
        elif isinstance(event, events.FatalError):
            self._on_fatal_error(ctx, event)
        elif isinstance(event, events.RateLimitRetry):
            self._on_rate_limit_retry(event)
        elif isinstance(event, events.NonFatalError):
            self._on_non_fatal_error(event)
        elif isinstance(event, LoadingStarted):
            self._on_loading_started(ctx, event)
        elif isinstance(event, LoadingFinished):
            self._on_loading_finished(ctx, event)

    def start(self, ctx: ExecutionContext) -> None:
        display_header(SCHEMATHESIS_VERSION)
        for _, message in ctx.startup_warnings:
            click.secho(f"⚠️  {message}\n", fg="yellow")

    def shutdown(self, ctx: ExecutionContext) -> None:
        if self.cycle_live is not None:
            self.cycle_live.stop()
            self.cycle_live = None
        if self.unit_tests_manager is not None:
            self.unit_tests_manager.stop()
        if self.stateful_tests_manager is not None:
            self.stateful_tests_manager.stop()
        if self.loading_manager is not None:
            self.loading_manager.stop()
        if self.setup_manager is not None:
            self.setup_manager.stop()

    def _on_non_fatal_error(self, event: events.NonFatalError) -> None:
        from schemathesis.engine.errors import ServerUnavailable

        if isinstance(event.value, ServerUnavailable):
            manager = self.stateful_tests_manager or self.unit_tests_manager
            if manager is not None:
                manager.server_unavailable = True

    def _on_loading_finished(self, ctx: ExecutionContext, event: LoadingFinished) -> None:
        from rich.style import Style
        from rich.table import Table

        self.config = event.config

        self._finish_loading()

        table = Table(
            show_header=False,
            box=None,
            padding=(0, 4),
            collapse_padding=True,
        )
        table.add_column("Field", style=Style(color="bright_white", bold=True))
        table.add_column("Value", style="cyan", overflow="fold")

        if event.config.app is not None:
            # Requests go to the application directly; there is no address to show
            table.add_row("Application:", event.config.app)
        else:
            table.add_row("Base URL:", url_or_path_for_output(event.base_url, ctx.config.output.sanitization))
        table.add_row("Specification:", event.specification.name)
        statistic = event.statistic.operations
        table.add_row("Operations:", f"{statistic.selected} selected / {statistic.total} total")
        if event.config.config_path:
            table.add_row("Configuration:", event.config.config_path)
        baseline = event.config.load_baseline()
        if baseline is not None and event.config.baseline is not None:
            if not Path(event.config.baseline).exists():
                detail = "new file"
            else:
                entry_word = "entry" if len(baseline.entries) == 1 else "entries"
                detail = f"{len(baseline.entries)} {entry_word}"
            table.add_row("Baseline:", f"{event.config.baseline} / {detail}")
        dictionaries = event.config.dictionaries
        if dictionaries:
            total_values = sum(len(d.entries) for d in dictionaries.values())
            entry_word = "entry" if total_values == 1 else "entries"
            dict_word = "dictionary" if len(dictionaries) == 1 else "dictionaries"
            table.add_row("Dictionaries:", f"{len(dictionaries)} {dict_word} / {total_values} {entry_word}")

        message = Indent(table)
        self.console.print(message)
        self.console.print()

        if ctx.initialization_lines:
            print_lines(ctx.initialization_lines)

    def _on_phase_started(self, ctx: ExecutionContext, event: events.PhaseStarted) -> None:
        phase = event.phase
        if phase.name == PhaseName.SETUP and phase.is_enabled:
            self._start_setup()
        elif phase.name in UNIT_PHASES and phase.is_enabled:
            self._start_unit_tests(ctx, event)
        elif phase.name == PhaseName.STATEFUL_TESTING and phase.is_enabled and phase.skip_reason is None:
            self._start_stateful_tests(event)

    def _in_cycle(self, phase: PhaseName) -> bool:
        return self.config.max_time is not None and phase in REPEATED_PHASES

    def _start_cycle_line(self) -> None:
        from rich.live import Live
        from rich.progress import BarColumn, Progress, TextColumn

        if self.cycle_live is not None:
            return
        # The line exists only under a budget, which is what the bar counts down.
        max_time = self.config.max_time
        assert max_time is not None
        self.cycle_bar = Progress(
            TextColumn("    "),
            BarColumn(bar_width=None),
            TextColumn("{task.percentage:.0f}%"),
            console=self.console,
        )
        self.cycle_bar_task_id = self.cycle_bar.add_task("", total=max_time * 1000)
        # Rendered on every refresh tick so the clocks keep moving between scenarios.
        self.cycle_live = Live(
            get_renderable=self._cycle_renderable, refresh_per_second=10, console=self.console, transient=True
        )
        self.cycle_live.start()

    def _cycle_metrics(self, ctx: ExecutionContext) -> str:
        # Per-cycle pass/fail counts swing as operations flip between passes; these only grow.
        parts = [f"{ctx.statistic.total_cases} cases"]
        parts.extend(issue_parts(unique_failures=len(ctx.statistic.unique_failures_map), errors=len(ctx.errors)))
        if self.cycle_links:
            parts.append(self.cycle_links)
        extra = self._progress_suffix(ctx)
        if extra:
            parts.append(extra)
        return "  ".join(parts)

    def _cycle_renderable(self) -> RenderableType:
        from rich.console import Group
        from rich.text import Text

        metrics = self._cycle_metrics(self.cycle_context) if self.cycle_context is not None else ""
        body: list = [Text(f" 🕛  {self.cycle_phase.display}"), Text("")]
        if self.cycle_bar is not None and self.cycle_bar_task_id is not None:
            self.cycle_bar.update(self.cycle_bar_task_id, completed=self.started_at.elapsed_ms)
            body += [self.cycle_bar, Text("")]
        body.append(Text(f"     {metrics}"))
        return Group(*body)

    def _stop_cycle_line(self) -> None:
        if self.cycle_live is not None:
            self.cycle_live.stop()
            self.cycle_live = None
            self.cycle_bar = None
            self.cycle_bar_task_id = None
        # Every repeat of a phase is merged into the one block it reports at the end of the run.
        for phase in (PhaseName.FUZZING, PhaseName.STATEFUL_TESTING):
            manager = self.repeat_managers.pop(phase, None)
            status = self.repeat_statuses.pop(phase, Status.SUCCESS)
            if isinstance(manager, StatefulProgressManager):
                self._print_stateful_completion(manager, status)
            elif manager is not None:
                self._print_unit_completion(manager, status)

    def _flush_coverage(self) -> None:
        manager = self.pending_coverage
        if manager is not None:
            self.pending_coverage = None
            self._print_unit_completion(manager, self.repeat_statuses.pop(PhaseName.COVERAGE))

    def _start_setup(self) -> None:
        self.setup_manager = SetupProgressManager(console=self.console)
        self.setup_manager.start()

    def _start_unit_tests(self, ctx: ExecutionContext, event: events.PhaseStarted) -> None:
        assert ctx.api_statistic is not None
        assert self.unit_tests_manager is None
        phase = event.phase.name
        if phase == PhaseName.COVERAGE and event.operations is not None:
            self._start_coverage_repeat(len(event.operations))
            return
        self._flush_coverage()
        retained = self.repeat_managers.get(phase)
        if isinstance(retained, UnitTestProgressManager):
            self.unit_tests_manager = retained
            retained.restart_pass()
            return
        self.unit_tests_manager = UnitTestProgressManager(
            console=self.console,
            title=phase.display,
            total=ctx.api_statistic.operations.selected,
        )
        in_cycle = self._in_cycle(phase)
        if in_cycle:
            self.repeat_managers[phase] = self.unit_tests_manager
            self._start_cycle_line()
        self.unit_tests_manager.start(show_live=not in_cycle and self.cycle_live is None)

    def _start_coverage_repeat(self, total: int) -> None:
        pending = self.pending_coverage
        if pending is not None:
            # Nothing ran since the previous coverage pass, so this one continues its block.
            self.pending_coverage = None
            self.unit_tests_manager = pending
            pending.restart_pass(total)
            if pending.live is not None:
                pending.live.start()
            return
        # Its block was already printed; while the cycle runs, the pass only shows on the cycle line.
        self.cycle_phase_before_coverage = self.cycle_phase
        self.cycle_phase = PhaseName.COVERAGE
        self.unit_tests_manager = UnitTestProgressManager(
            console=self.console, title=PhaseName.COVERAGE.display, total=total
        )
        self.unit_tests_manager.start(show_live=False)

    def _start_stateful_tests(self, event: events.PhaseStarted) -> None:
        self._flush_coverage()
        payload = event.payload
        assert isinstance(payload, events.StatefulPhasePayload)
        retained = self.repeat_managers.get(PhaseName.STATEFUL_TESTING)
        if isinstance(retained, StatefulProgressManager):
            self.stateful_tests_manager = retained
            retained.restart_pass()
            # A repeat re-runs inference, which reports zero once links are already injected.
            retained.links_selected = max(retained.links_selected, payload.transitions_selected)
            retained.links_inferred = max(retained.links_inferred, payload.inferred_transitions)
            retained.links_total = max(retained.links_total, payload.transitions_total)
            return
        self.stateful_tests_manager = StatefulProgressManager(
            console=self.console,
            title=PhaseName.STATEFUL_TESTING.display,
            links_selected=payload.transitions_selected,
            links_inferred=payload.inferred_transitions,
            links_total=payload.transitions_total,
        )
        in_cycle = self._in_cycle(PhaseName.STATEFUL_TESTING)
        if in_cycle:
            self.repeat_managers[PhaseName.STATEFUL_TESTING] = self.stateful_tests_manager
            self._start_cycle_line()
        self.stateful_tests_manager.start(show_live=not in_cycle and self.cycle_live is None)

    def _on_phase_finished(self, ctx: ExecutionContext, event: events.PhaseFinished) -> None:
        phase = event.phase

        if phase.name == PhaseName.SETUP:
            # An interrupt has already closed the setup progress
            if self.setup_manager is not None:
                self.setup_manager.stop()
                self.setup_manager = None
            if event.payload is not None:
                display_setup(self.console, event.payload)
        elif phase.name == PhaseName.STATEFUL_TESTING and phase.is_enabled and self.stateful_tests_manager is not None:
            manager = self.stateful_tests_manager
            self.stateful_tests_manager = None
            if self._retain(phase.name, event.status):
                self.cycle_context = ctx
                return
            manager.stop()
            manager.end_pass()
            self._print_stateful_completion(manager, event.status)
        elif phase.name in UNIT_PHASES and phase.is_enabled and self.unit_tests_manager is not None:
            unit_manager = self.unit_tests_manager
            self.unit_tests_manager = None
            if self._retain(phase.name, event.status):
                self.cycle_context = ctx
                return
            if phase.name == PhaseName.COVERAGE and self.cycle_phase_before_coverage is not None:
                self.cycle_phase = self.cycle_phase_before_coverage
                self.cycle_phase_before_coverage = None
                return
            # Another coverage pass may follow, so the block is printed once the next phase starts.
            if phase.name == PhaseName.COVERAGE:
                unit_manager.stop()
                unit_manager.end_pass()
                self._merge_status(phase.name, event.status)
                self.pending_coverage = unit_manager
                return
            unit_manager.stop()
            unit_manager.end_pass()
            self._print_unit_completion(unit_manager, event.status)

    def _retain(self, phase: PhaseName, status: Status) -> bool:
        """Hold this phase's result back while it can still repeat."""
        if phase not in self.repeat_managers:
            return False
        self.repeat_managers[phase].end_pass()
        self._merge_status(phase, status)
        return True

    def _merge_status(self, phase: PhaseName, status: Status) -> None:
        current = self.repeat_statuses.get(phase)
        if current is None or PHASE_STATUS_PRIORITY[status] >= PHASE_STATUS_PRIORITY[current]:
            self.repeat_statuses[phase] = status

    def _print_unit_completion(self, manager: UnitTestProgressManager, status: Status) -> None:
        from rich.text import Text

        icon = phase_status_icon(status, manager.stats)
        message = manager.get_completion_message(icon, without_checks=phase_without_checks(status, manager.stats))
        self.console.print(Indent(Text(message, style="white")))
        self.console.print()

    def _print_stateful_completion(self, manager: StatefulProgressManager, status: Status) -> None:
        from rich.style import Style
        from rich.table import Table
        from rich.text import Text

        title, summary = manager.get_completion_message(
            phase_status_icon(status, manager.stats), without_checks=phase_without_checks(status, manager.stats)
        )
        self.console.print(Indent(Text(title, style="bright_white")))

        table = Table(show_header=False, box=None, padding=(0, 4), collapse_padding=True)
        table.add_column("Field", style=Style(color="bright_white", bold=True))
        table.add_column("Value", style="cyan")
        table.add_row("Scenarios:", f"{manager.scenarios}")
        table.add_row("API Links:", manager.links_text())

        self.console.print()
        self.console.print(Indent(table))
        self.console.print()
        self.console.print(Indent(Text(summary, style="bright_white"), left=5, right=0))
        self.console.print()

    def _on_scenario_started(self, event: events.ScenarioStarted) -> None:
        if event.phase in UNIT_PHASES:
            # We should display execution result + percentage in the end. For example:
            assert event.label is not None
            assert self.unit_tests_manager is not None
            self.unit_tests_manager.start_operation(event.label)

    def _note_new_failures(self, ctx: ExecutionContext) -> None:
        unique = len(ctx.statistic.unique_failures_map)
        if unique > self.seen_failures:
            self.seen_failures = unique
            self.last_failure_at = Instant()

    def _progress_suffix(self, ctx: ExecutionContext) -> str:
        max_time = self.config.max_time
        # Both clocks read against the budget; without one there is nothing to count down to.
        if max_time is None:
            return ""
        parts = [f"⏳ {format_duration(max(max_time * 1000 - self.started_at.elapsed_ms, 0))} left"]
        if self.last_failure_at is not None:
            parts.append(f"🕑 {format_duration(self.last_failure_at.elapsed_ms)} since last new failure")
        return "  ".join(parts)

    def _on_scenario_finished(self, ctx: ExecutionContext, event: events.ScenarioFinished) -> None:
        self._note_new_failures(ctx)
        if event.phase in UNIT_PHASES:
            assert self.unit_tests_manager is not None
            self.unit_tests_manager.set_suffix(self._progress_suffix(ctx))
            if event.phase == PhaseName.FUZZING:
                self.cycle_phase = event.phase
            self.cycle_context = ctx
            if event.label:
                self.unit_tests_manager.finish_operation(event.label)
            self.unit_tests_manager.update_progress()
            self.unit_tests_manager.update_stats(event.label or event.recorder.label, event.status)
        elif (
            event.phase == PhaseName.STATEFUL_TESTING
            and not event.is_final
            and event.status not in (Status.INTERRUPTED, Status.SKIP, None)
        ):
            assert self.stateful_tests_manager is not None
            manager = self.stateful_tests_manager
            self.cycle_phase = PhaseName.STATEFUL_TESTING
            links_seen = {
                case.transition.id
                for case in event.recorder.cases.values()
                if case.transition is not None and case.is_transition_applied
            }
            manager.update(links_seen, event.status)
            self.cycle_links = f"🔗 {len(manager.links_covered)}/{manager.links_total} links"
            self.cycle_context = ctx

    def _on_rate_limit_retry(self, event: events.RateLimitRetry) -> None:
        from rich.text import Text

        retry_word = "retry" if event.retries_left == 1 else "retries"
        message = Text.assemble(
            ("⏳  ", "yellow"),
            (
                f"Rate limited — waiting {event.delay:.1f}s before retrying "
                f"{event.operation} ({event.retries_left} {retry_word} left)",
                "white",
            ),
        )
        self.console.print(Indent(message))

    def _on_interrupted(self, event: events.Interrupted) -> None:

        if self.unit_tests_manager is not None:
            self.unit_tests_manager.interrupt()
        elif self.stateful_tests_manager is not None:
            self.stateful_tests_manager.interrupt()
        elif self.loading_manager is not None:
            self.loading_manager.interrupt()
            message = Indent(self.loading_manager.get_completion_message())
            self.console.print(message)
            self.console.print()
        elif self.setup_manager is not None:
            self.setup_manager.interrupt()
            message = Indent(self.setup_manager.get_completion_message())
            self.console.print(message)
            self.console.print()
            self.setup_manager = None

    def display_warnings(self, ctx: ExecutionContext) -> None:
        display_warning_blocks(warning_blocks(ctx))

    def display_extraction_failures(self, ctx: ExecutionContext) -> None:
        display_section_name("Stateful tests")

        click.echo("\nFailed to extract data from response:")

        grouped: dict[str, list[ExtractionFailure]] = {}
        for failure in ctx.statistic.extraction_failures:
            grouped.setdefault(failure.id, []).append(failure)

        for idx, (transition_id, failures) in enumerate(grouped.items(), 1):
            for failure in failures:
                click.echo(f"\n    {case_header(idx, failure.case_id)}\n")
                click.echo(f"    {transition_id}")

                indent = "        "
                click.echo("\n" + "\n".join(f"{indent}{line}" for line in extraction_failure_reason(failure)))
                click.echo()

                for status_code, curl in extraction_failure_steps(failure):
                    click.echo(f"{indent}[{_short_status(ctx, status_code)}] {curl}")

                payload = format_response_payload(failure.response, config=ctx.config.output)
                click.echo(textwrap.indent(f"\n{payload}", prefix=indent))

        click.echo()

    def display_phases(self, ctx: ExecutionContext) -> None:
        click.echo(style("Test Phases:", bold=True))

        for phase, (status, skip_reason) in ctx.phases.items():
            if phase in INTERNAL_PHASES:
                # Internal phases are not part of the test phase summary
                continue

            if status == Status.SKIP:
                click.echo(style(f"  ⏭  {phase.display}", fg="yellow"), nl=False)
                if skip_reason:
                    click.echo(style(f" ({skip_reason.display})", fg="yellow"))
                else:
                    click.echo()
            elif status == Status.SUCCESS:
                click.echo(style(f"  ✅ {phase.display}", fg="green"))
            elif status == Status.FAILURE:
                click.echo(style(f"  ❌ {phase.display}", fg="red"))
            elif status == Status.ERROR:
                click.echo(style(f"  🚫 {phase.display}", fg="red"))
            elif status == Status.INTERRUPTED:
                click.echo(style(f"  ⚡ {phase.display}", fg="yellow"))
        click.echo()

    def display_warnings_summary(self, ctx: ExecutionContext) -> None:
        click.echo(style("Warnings:", bold=True))
        for block in warning_blocks(ctx):
            plural = "" if block.count == 1 else "s"
            entry = f"{block.title}: {bold(str(block.count))} {block.entity}{plural} {block.short_suffix}"
            click.echo(style(f"  ⚠️ {entry}", fg="yellow"))
        click.echo()

    def display_final_line(self, ctx: ExecutionContext, *, running_time: float, stopped_by_error: bool) -> None:
        display_final_line(
            failures=ctx.statistic.total_failures,
            errors=len(ctx.errors),
            warnings=ctx.warnings.kind_count + len({kind for kind, _ in ctx.startup_warnings}),
            running_time=running_time,
            total_cases=ctx.statistic.total_cases,
            nothing_tested_reason=ctx.nothing_tested_reason,
            exit_code=ctx.exit_code,
            exit_reasons=ctx.exit_reason_titles,
            warnings_fail_the_run=ctx.warning_collector.fails_the_run(),
            baseline_not_saved=ctx.baseline_write_error is not None,
            no_checks_ran=ctx.statistic.no_checks_ran,
            interrupted=ctx.stop_reason == StopReason.INTERRUPTED,
            stopped_by_error=stopped_by_error,
        )

    def _display_partial_results(self, ctx: ExecutionContext, event: events.EngineEvent) -> None:
        if isinstance(event, events.EngineFinished):
            self._display_results(ctx, event, stopped_by_error=True)
            return
        self.handle_event(ctx, event)
        phase = ctx.phase_in_progress
        if phase is not None:
            if phase.skip_reason is None:
                self._on_interrupted(events.Interrupted(phase=phase.name))
            status, _ = ctx.phases[phase.name]
            self._on_phase_finished(ctx, events.PhaseFinished(phase=phase, status=status, payload=None))
        self._display_results(ctx, None, stopped_by_error=True)

    def _display_results(
        self, ctx: ExecutionContext, finished: events.EngineFinished | None, *, stopped_by_error: bool = False
    ) -> None:
        """Print everything the run found; `finished` is `None` when the engine did not get to stop on its own."""
        self._flush_coverage()
        self._stop_cycle_line()
        assert self.loading_manager is None
        assert self.setup_manager is None
        assert self.unit_tests_manager is None
        assert self.stateful_tests_manager is None
        if ctx.errors:
            display_errors(
                ctx.errors,
                base_url_is_set=ctx.base_url_is_set,
                sanitization=ctx.config.output.sanitization,
                record_crashes=ctx.config.cache.enabled,
            )
        display_failures(ctx.statistic, ctx.config.output, record_crashes=ctx.config.cache.enabled)
        if not ctx.warnings.is_empty:
            self.display_warnings(ctx)
        if ctx.statistic.extraction_failures:
            self.display_extraction_failures(ctx)
        display_section_name("SUMMARY")
        click.echo()

        summary = ctx.summary()

        if summary.operations is not None:
            display_api_operations(summary.operations)

        self.display_phases(ctx)

        display_summary_counts(summary)

        if not ctx.warnings.is_empty:
            self.display_warnings_summary(ctx)

        if finished is not None:
            ctx.summary_lines.extend(reauth_summary_lines(finished.payload))
            ctx.summary_lines.extend(skipped_checks_lines(finished))
        display_summary_footer(ctx, summary)
        running_time = finished.running_time if finished is not None else self.started_at.elapsed
        self.display_final_line(ctx, running_time=running_time, stopped_by_error=stopped_by_error)

from __future__ import annotations

import json
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlparse

import click

from schemathesis.cli.commands.replay.executor import (
    CheckOutcome,
    LinkedValue,
    ReplayOutcome,
    ReplayStatus,
    bodies_equal,
    replayed_steps,
)
from schemathesis.cli.core import get_terminal_width
from schemathesis.cli.output import (
    append_replay_command,
    display_section_name,
    duration_phrase,
    failure_formatter,
    format_summary_banner,
    make_console,
)
from schemathesis.core import NOT_SET
from schemathesis.core.failures import LabeledResponse, case_header, format_failures
from schemathesis.core.output import pluralize, truncate_text
from schemathesis.core.output.sanitization import url_or_path_for_output
from schemathesis.core.transforms import UNRESOLVABLE
from schemathesis.core.transport import StatusClass, status_label
from schemathesis.generation.meta import report_label
from schemathesis.reporting.crashes import CrashFile, CrashStep

if TYPE_CHECKING:
    from rich.console import Console
    from rich.text import Text

    from schemathesis.config import OutputConfig
    from schemathesis.schemas import BaseSchema

GLYPH_FIXED = "+"
GLYPH_FAILING = "x"
GLYPH_CHANGED = "~"
GLYPH_FLAKY = "?"
GLYPH_ERROR = "!"
ARROW = "->"


class _Badge(NamedTuple):
    glyph: str
    label: str
    style: str


BADGES: dict[ReplayStatus, _Badge] = {
    ReplayStatus.FIXED: _Badge(GLYPH_FIXED, "FIXED", "bold green"),
    ReplayStatus.FAILED: _Badge(GLYPH_FAILING, "FAILED", "bold red"),
    ReplayStatus.FLAKY: _Badge(GLYPH_FLAKY, "FLAKY", "bold yellow"),
    ReplayStatus.ERRORED: _Badge(GLYPH_ERROR, "ERROR", "bold magenta"),
}

METHOD_STYLES = {
    "GET": "bold blue",
    "POST": "bold green",
    "DELETE": "bold red",
    "PATCH": "bold yellow",
    "PUT": "bold magenta",
    "HEAD": "bold cyan",
    "OPTIONS": "bold white",
}

STEP_PATH_MAX_WIDTH = 60
LINKED_VALUE_MAX_WIDTH = 16
LINKED_VALUES_MAX = 3
BADGE_WIDTH = max(len(b.glyph) + 1 + len(b.label) for b in BADGES.values())


def render_replay(
    *,
    crashes: list[CrashFile],
    outcomes: list[ReplayOutcome],
    source: str,
    base_url: str | None,
    duration_ms: int,
    output_config: OutputConfig,
    schema: BaseSchema,
    removal_count: int = 0,
    incompatible_count: int = 0,
    interrupted: bool = False,
    console: Console | None = None,
) -> None:
    if console is None:
        console = make_console()
    _print_run_header(
        console,
        count=len(crashes),
        source=source,
        base_url=url_or_path_for_output(base_url, output_config.sanitization),
    )

    # One rollup line per case; multi-line entries set themselves off with a trailing blank.
    trailing_blank = False
    for crash, outcome in zip(crashes, outcomes, strict=True):
        trailing_blank = _print_compact_block(console, crash, outcome)
    # Separate the rollup from what follows when it printed something; the run header already ends with a blank.
    if crashes and not trailing_blank:
        console.print()

    failures: dict[str, list[tuple[CrashFile, ReplayOutcome]]] = {}
    for crash, outcome in zip(crashes, outcomes, strict=True):
        if outcome.failures and outcome.terminal_response is not None:
            failures.setdefault(_operation_label(crash), []).append((crash, outcome))

    if failures:
        display_section_name("FAILURES")
        for label, group in failures.items():
            display_section_name(label, "_", fg="red")
            for index, (crash, outcome) in enumerate(group, 1):
                sequence = replayed_steps(crash.sequence)
                if len(sequence) > 1:
                    # Set the step chain off as its own block instead of butting it against header and failure.
                    console.print()
                    _print_step_chain(console, sequence=sequence, outcome=outcome, schema=schema)
                    console.print()
                case_id = case_header(index, crash.case_id) if crash.case_id else None
                reproduce = append_replay_command(outcome.code_sample, crash.case_id)
                assert outcome.terminal_response is not None
                responses = [LabeledResponse(outcome.terminal_response), *outcome.sent_responses]
                click.echo(
                    format_failures(
                        case_id=case_id,
                        response=responses[-1].response,
                        response_label=responses[-1].label,
                        failures=outcome.failures,
                        curl=reproduce,
                        formatter=failure_formatter,
                        config=output_config,
                        earlier_responses=responses[:-1],
                    ).rstrip()
                )
                click.echo()

    if incompatible_count > 0:
        _print_incompatible_notice(console, incompatible_count)
    if removal_count > 0:
        _print_removal_notice(console, removal_count)
    _print_summary(console, crashes, outcomes, duration_ms=duration_ms, interrupted=interrupted)


def _print_run_header(console: Console, *, count: int, source: str, base_url: str | None) -> None:
    from rich.text import Text

    line = Text()
    line.append("Replaying ", style="dim")
    line.append(pluralize(count, "case"), style="bold")
    line.append(" from ", style="dim")
    line.append(source, style="cyan")
    console.print(line)
    if base_url:
        console.print()
        override = Text()
        override.append("  Base URL: ", style="bold bright_white")
        override.append(base_url, style="cyan")
        console.print(override)
    console.print()


def _print_compact_block(console: Console, crash: CrashFile, outcome: ReplayOutcome) -> bool:
    """Print the rollup line (plus a breakdown for mixed cases); return True if it ends with a blank line."""
    from rich.text import Text

    console.print(_header_line(label=_operation_label(crash), outcome=outcome))

    if not outcome.check_outcomes:
        # A case that could not be evaluated has a single explanation instead of per-check verdicts.
        if outcome.status is ReplayStatus.ERRORED:
            console.print()
            console.print(Text(f"    {outcome.error_message or 'replay aborted'}", style="magenta"))
            console.print()
            return True
        return False

    # The rollup badge already conveys a uniform verdict; only a mix or an explained verdict needs the breakdown.
    statuses = {check.status for check in outcome.check_outcomes}
    if statuses not in ({ReplayStatus.FIXED}, {ReplayStatus.FAILED}) or any(
        check.note for check in outcome.check_outcomes
    ):
        console.print()
        _print_check_rows(console, outcome.check_outcomes)
        console.print()
        return True
    return False


def _print_check_rows(console: Console, check_outcomes: list[CheckOutcome]) -> None:
    from rich.text import Text

    # Pad names into a column only when something follows them (a note), so bare rows have no trailing space.
    has_note = any(check.note for check in check_outcomes)
    width = max(len(check.name) for check in check_outcomes) if has_note else 0
    for check in check_outcomes:
        badge = BADGES[check.status]
        row = Text()
        row.append(f"    {badge.glyph} ", style=badge.style)
        row.append(check.name.ljust(width), style=badge.style)
        if check.note:
            row.append("  ")
            row.append(check.note, style="dim")
        console.print(row)


def _operation_label(crash: CrashFile) -> str:
    """The label `st run` reports the case under."""
    meta = crash.sequence[-1].meta or {}
    data = (meta.get("phase") or {}).get("data") or {}
    return report_label(
        operation_label=crash.operation, method=crash.method, path=crash.path_template, scenario=data.get("scenario")
    )


def _header_line(*, label: str, outcome: ReplayOutcome) -> Text:
    from rich.text import Text

    badge = BADGES[outcome.status]
    line = Text()
    line.append("  ")
    line.append(f"{badge.glyph} {badge.label}".ljust(BADGE_WIDTH), style=badge.style)
    line.append(" ")
    method, separator, path = label.partition(" ")
    if separator:
        line.append(method, style=METHOD_STYLES.get(method, "bold white"))
        line.append(" ")
        line.append(path, style="bold bright_white")
    else:
        line.append(label, style="bold bright_white")
    return line


def _print_step_chain(
    console: Console,
    *,
    sequence: list[CrashStep],
    outcome: ReplayOutcome,
    schema: BaseSchema,
) -> None:
    from rich.text import Text

    failing_index = len(sequence) - 1
    step_outcomes = outcome.step_outcomes
    # Size columns to the content present, with paths capped by terminal width, so short ones leave no wide gap.
    path_limit = min(STEP_PATH_MAX_WIDTH, max(20, get_terminal_width() - 36))
    paths = [truncate_text(_step_path(step), path_limit) for step in sequence]
    operation_labels: list[str | None] = []
    for step in sequence:
        label = schema.operation_label_for_display(step.operation)
        operation_labels.append(truncate_text(label, path_limit) if label is not None else None)
    method_column = max(len(step.method) for step in sequence)
    path_column = max(len(label or path) for label, path in zip(operation_labels, paths, strict=True))
    ignored_pointers = _link_source_pointers(sequence)

    rows: list[tuple[Text, str]] = []
    for index, step in enumerate(sequence, start=1):
        actual = step_outcomes[index - 1]
        # Failures come from checks, which need a response to every step.
        assert step.response_status is not None

        method = step.method
        path = paths[index - 1]
        operation_label = operation_labels[index - 1]
        change_style = _change_style(
            index=index - 1,
            failing_index=failing_index,
            original_status=step.response_status,
            actual_status=actual.status_code,
            original_body=step.response_body,
            actual_body=actual.body,
            content_type=step.response_headers.get("content-type", ""),
            ignored_pointers=ignored_pointers[index - 1],
            # Values re-extracted by this step or its ancestors may be echoed back in its body.
            linked=[value for ancestor in _lineage(sequence, index - 1) for value in step_outcomes[ancestor].links],
        )

        row = Text()
        row.append("    ")
        row.append(f"{index:>2}", style="dim")
        row.append("  ")
        if operation_label is None:
            row.append(method.ljust(method_column), style=METHOD_STYLES.get(method, "bold white"))
            row.append("  ")
            row.append(path.ljust(path_column), style="white")
        else:
            row.append(operation_label.ljust(path_column), style="white")
        row.append("  ")
        # One status when the step reproduced it; `recorded -> replayed` only when it drifted.
        row.append(
            status_label(step.response_status, schema.status_name_for_code),
            style=_status_style(schema, step.response_status),
        )
        if actual.status_code != step.response_status:
            row.append(f" {ARROW} ", style="dim")
            row.append(
                status_label(actual.status_code, schema.status_name_for_code),
                style=_status_style(schema, actual.status_code),
            )
        if change_style is not None:
            row.append("  ")
            row.append(GLYPH_CHANGED, style=change_style)
        parent = _parent(sequence, index - 1)
        # Only a step with a parent has linked values.
        links = _format_linked_values(actual.links, source=parent + 1) if parent is not None else ""
        rows.append((row, links))

    # Line up the linked values in their own column, padding only rows that have one.
    status_column = max(len(row) for row, _ in rows)
    for row, links in rows:
        if links:
            row.pad_right(status_column - len(row))
            row.append("  ")
            row.append(links, style="dim")
        console.print(row)


def _format_linked_values(links: list[LinkedValue], *, source: int) -> str:
    """Each linked value as sent, with the recorded one when it differs and the step it was extracted from."""
    shown = links[:LINKED_VALUES_MAX]
    parts = [_format_linked_value(value, source=source) for value in shown]
    if len(links) > len(shown):
        parts.append(f"+{len(links) - len(shown)} more")
    return ", ".join(parts)


def _format_linked_value(value: LinkedValue, *, source: int) -> str:
    if value.fresh is UNRESOLVABLE:
        if value.recorded is NOT_SET:
            return f"{value.name} unset (not re-extracted)"
        return f"{value.name} = {_format_value(value.recorded)} (recorded, not re-extracted)"
    details = []
    if value.recorded is not NOT_SET and value.fresh != value.recorded:
        details.append(f"was {_format_value(value.recorded)}")
    details.append(f"from step {source}")
    return f"{value.name} = {_format_value(value.fresh)} ({', '.join(details)})"


def _format_value(value: object) -> str:
    if isinstance(value, str):
        return json.dumps(truncate_text(value, LINKED_VALUE_MAX_WIDTH))
    return truncate_text(json.dumps(value, default=str), LINKED_VALUE_MAX_WIDTH)


def _parent(sequence: list[CrashStep], index: int) -> int | None:
    # Crash files without a recorded parent link each step to the previous one.
    parent = sequence[index].parent_index
    if parent is None:
        parent = index - 1
    return parent if 0 <= parent < index else None


def _lineage(sequence: list[CrashStep], index: int) -> list[int]:
    """Indices of the step at `index` and its ancestors."""
    lineage: list[int] = []
    current: int | None = index
    while current is not None:
        lineage.append(current)
        current = _parent(sequence, current)
    return lineage


def _link_source_pointers(sequence: list[CrashStep]) -> list[list[str]]:
    """For each step, the JSON Pointers into its response body that later steps' links extract from."""
    from schemathesis.specs.openapi.expressions import body_pointers

    pointers: list[list[str]] = [[] for _ in sequence]
    for index, step in enumerate(sequence):
        parent = _parent(sequence, index)
        if step.link is None or parent is None:
            continue
        pointers[parent].extend(body_pointers([*step.link.parameters.values(), step.link.request_body]))
    return pointers


def _print_incompatible_notice(console: Console, count: int) -> None:
    from rich.text import Text

    noun = "crash file" if count == 1 else "crash files"
    line = Text()
    line.append(f"Skipped {count} incompatible {noun} (could not be read; kept on disk).", style="dim")
    console.print(line)
    console.print()


def _print_removal_notice(console: Console, count: int) -> None:
    from rich.text import Text

    line = Text()
    line.append(f"Removed {pluralize(count, 'crash file')} (pass --keep to retain).", style="dim")
    console.print(line)
    console.print()


def _print_summary(
    console: Console,
    crashes: list[CrashFile],
    outcomes: list[ReplayOutcome],
    *,
    duration_ms: int,
    interrupted: bool = False,
) -> None:
    from rich.text import Text

    counts: dict[ReplayStatus, int] = dict.fromkeys(ReplayStatus, 0)
    for crash, outcome in zip(crashes, outcomes, strict=True):
        if outcome.check_outcomes:
            for check in outcome.check_outcomes:
                counts[check.status] += 1
        else:
            # No per-check verdicts (the case errored before evaluation): attribute its recorded checks.
            counts[outcome.status] += len(crash.sequence[-1].checks) or 1

    parts: list[str] = []
    for status in ReplayStatus:
        if counts[status]:
            parts.append(f"{counts[status]} {status.value}")
    duration_message = duration_phrase(duration_ms, interrupted=interrupted)
    separator = ", " if interrupted else " "
    message = f"{', '.join(parts)}{separator}{duration_message}" if parts else duration_message

    all_fixed = not interrupted and bool(outcomes) and all(o.status is ReplayStatus.FIXED for o in outcomes)
    style = "bold green" if all_fixed else "bold red"
    banner = format_summary_banner(message, width=get_terminal_width())
    console.print(Text(banner, style=style))


def _step_path(step: CrashStep) -> str:
    raw = step.url_template or step.url
    return urlparse(raw).path


def _status_style(schema: BaseSchema, status_code: int) -> str:
    status_class = schema.classify_status(status_code)
    if status_class is StatusClass.SUCCESS:
        return "green"
    if status_class.is_client_error:
        return "yellow"
    if status_class.is_server_error:
        return "red"
    return "white"


def _change_style(
    *,
    index: int,
    failing_index: int,
    original_status: int,
    actual_status: int,
    original_body: str,
    actual_body: str,
    content_type: str,
    ignored_pointers: list[str],
    linked: list[LinkedValue],
) -> str | None:
    """Style for the change glyph on a step row, or `None` when the step reproduced unchanged."""
    changed = original_status != actual_status or not bodies_equal(
        original_body, actual_body, content_type=content_type, ignored_pointers=ignored_pointers, linked=linked
    )
    if not changed:
        return None
    return "yellow" if index == failing_index else "dim"

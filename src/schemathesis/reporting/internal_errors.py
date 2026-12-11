"""Files describing internal errors, to attach to bug reports."""

from __future__ import annotations

import platform
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import schemathesis
from schemathesis.core.errors import format_exception
from schemathesis.core.output.sanitization import sanitize_text
from schemathesis.core.storage import atomic_write_text
from schemathesis.reporting._command import get_command_representation

if TYPE_CHECKING:
    from schemathesis.config import ProjectConfig

MAX_FILES = 20


def describe_seed(config: ProjectConfig) -> str:
    # The seed matters unless deterministic mode applies to every test.
    if config.seed is None or config.generation.deterministic:
        return "not used in the deterministic mode"
    return str(config.seed)


def write_internal_error(
    cache_directory: Path,
    *,
    exception: BaseException,
    config: ProjectConfig,
    phase: str | None,
    operations: list[str],
) -> Path | None:
    """Write a file describing `exception` for a bug report; `None` when it cannot be written."""
    sanitization = config.output.sanitization
    formatted = format_exception(exception, with_traceback=True)
    if sanitization.enabled:
        formatted = sanitize_text(formatted, config=sanitization)
    fields = [
        ("Schemathesis", schemathesis.__version__),
        ("Python", f"{platform.python_version()} ({platform.python_implementation()})"),
        ("Platform", platform.platform()),
        ("Command", get_command_representation(sanitization)),
        ("Seed", describe_seed(config)),
    ]
    if phase is not None:
        fields.append(("Phase", phase))
    if operations:
        fields.append(("Operations in progress", ", ".join(operations)))
    lines = [
        "# Schemathesis internal error",
        "",
        "Review this file before sharing it: exception messages can contain data from your API.",
        "",
        *(f"- {name}: {value}" for name, value in fields),
        "",
        "## Traceback",
        "",
        *(f"    {line}" if line else "" for line in formatted.splitlines()),
        "",
    ]
    directory = cache_directory / "errors"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.md"
        atomic_write_text(path, "\n".join(lines))
    except OSError:
        return None
    # The file is already written, so a failed cleanup only leaves extra files behind.
    with suppress(OSError):
        for stale in sorted(directory.glob("*.md"))[:-MAX_FILES]:
            stale.unlink(missing_ok=True)
    return path

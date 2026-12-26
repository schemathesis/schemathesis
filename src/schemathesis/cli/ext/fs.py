from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import click

from schemathesis.core.output import escape_nonprintable

if TYPE_CHECKING:
    from schemathesis.baseline import Baseline
    from schemathesis.config import ProjectConfig


def check_writable(file: Path, option: str | None) -> None:
    """Check that the report file can be written, leaving its contents and existence as they were."""
    try:
        file.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        raise click.BadParameter(
            f"Could not create parent directory for '{display_path(file)}': {describe_path_error(exc)}",
            param_hint=option,
        ) from exc
    try:
        # Before Python 3.14, `exists` raises when a parent directory is not accessible.
        existed = file.exists()
        file.open("a", encoding="utf-8").close()
    except (OSError, ValueError) as exc:
        raise click.BadParameter(
            f"Could not open file '{display_path(file)}': {describe_path_error(exc)}", param_hint=option
        ) from exc
    # Report handlers create their own files; a run refused after this check must not leave an empty one.
    if not existed:
        file.unlink()


def prepare_directory(directory: Path, option: str | None) -> None:
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        raise click.BadParameter(
            f"Could not create directory '{display_path(directory)}': {describe_path_error(exc)}", param_hint=option
        ) from exc


def load_baseline(config: ProjectConfig) -> Baseline | None:
    try:
        # Opening a directory fails with "Permission denied" on Windows, which hides the real problem.
        if config.baseline is not None and Path(config.baseline).is_dir():
            raise click.BadParameter(f"Could not load baseline file {config.baseline!r}: Is a directory")
        return config.load_baseline()
    except (OSError, ValueError) as exc:
        raise click.BadParameter(
            f"Could not load baseline file {config.baseline!r}: {describe_path_error(exc)}"
        ) from exc


def display_path(path: Path) -> str:
    return escape_nonprintable(str(path))


def describe_path_error(exc: OSError | ValueError) -> str:
    # Creating the parent directories fails this way when part of the path is a file; the OS wording differs.
    if isinstance(exc, FileExistsError):
        return "Not a directory"
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    message = str(exc)
    # Python <3.14 says "embedded null byte"; 3.14+ says "<syscall>: embedded null character in path".
    if "embedded null" in message:
        return "embedded null byte"
    return message

import json
import pathlib


def file_exists(path: str) -> bool:
    try:
        return pathlib.Path(path).is_file()
    except OSError:
        # For example, path could be too long
        return False


def path_exists(path: pathlib.Path) -> bool:
    """Whether the path exists; raises `OSError` if that cannot be checked, e.g. without access to its directory."""
    try:
        # `Path.exists()` hides permission errors on Python 3.14+.
        path.stat()
    except (FileNotFoundError, NotADirectoryError, ValueError):
        # A null byte in the path raises `ValueError`
        return False
    return True


def write_json(path: pathlib.Path, document: object) -> None:
    """Write `document` as indented JSON, creating the directories it goes to."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")

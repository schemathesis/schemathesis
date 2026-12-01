from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import os
import site
import sys
import sysconfig
from collections.abc import Iterable

from schemathesis.python._constants.pool import ConstantEntry, Origin


def _third_party_roots() -> tuple[str, ...]:
    """Install roots (site-packages, Debian dist-packages, user site) whose modules aren't local."""
    candidates: list[str] = []
    paths = sysconfig.get_paths()
    # purelib + platlib differ only on Debian/Ubuntu (dist-packages); include both to cover it.
    for key in ("purelib", "platlib"):
        path = paths.get(key)
        if path:
            candidates.append(path)
    candidates.extend(site.getsitepackages())
    user_site = site.getusersitepackages()
    if user_site:
        candidates.append(user_site)
    unique: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        for normalized in (os.path.abspath(path), os.path.realpath(path)):
            if normalized not in seen:
                seen.add(normalized)
                unique.append(normalized)
    return tuple(unique)


_THIRD_PARTY_ROOTS = _third_party_roots()
_stdlib = sysconfig.get_paths().get("stdlib")
_STDLIB_PATH = os.path.realpath(_stdlib) if _stdlib else ""


def _is_local_module(module_name: str, path: str) -> bool:
    """Whether a module is local code, not stdlib or an installed package.

    A real source `path` wins over the name, so a local `secrets.py` counts despite the stdlib name.
    """
    if not path:
        # Built-in / C-extension: rely on name-based stdlib detection.
        top_level = module_name.partition(".")[0]
        return top_level not in sys.stdlib_module_names
    if _is_installed(path, _THIRD_PARTY_ROOTS):
        return False
    return not (_STDLIB_PATH and os.path.realpath(path).startswith(_STDLIB_PATH + os.sep))


def _is_installed(path: str, roots: tuple[str, ...]) -> bool:
    # An installer may link files from a package cache, so the location counts as well as the link target.
    return any(
        candidate.startswith(root + os.sep)
        for candidate in (os.path.abspath(path), os.path.realpath(path))
        for root in roots
    )


def local_imports_of(module_name: str) -> set[str]:
    """Local modules that `module_name` imports directly, parsed from its source.

    `from x import y` hides `x` from the namespace; thin handler modules import the modules holding useful constants.
    """
    try:
        module = importlib.import_module(module_name)
    except KeyboardInterrupt:  # pragma: no cover
        raise
    except BaseException:
        return set()
    try:
        source = inspect.getsource(module)
    except (OSError, TypeError):
        return set()
    tree = ast.parse(source)

    package = module.__package__ or ""
    candidates: set[str] = set()
    for node in _module_level_imports(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                candidates.add(alias.name)
        else:
            base = _absolute_import_base(node, package)
            if base:
                candidates.add(base)
            # `from pkg import name` may import a submodule or an attribute; the local-spec check drops non-modules.
            for alias in node.names:
                candidates.add(f"{base}.{alias.name}" if base else alias.name)
    return {name for name in candidates if _is_local_import(name)}


def _module_level_imports(tree: ast.Module) -> Iterable[ast.Import | ast.ImportFrom]:
    """Module-scope imports, descending only `if`/`try` guards; `ast.walk` over every node is too slow."""
    stack: list[ast.stmt] = list(reversed(tree.body))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        elif isinstance(node, ast.If):
            stack.extend(reversed(node.body))
            stack.extend(reversed(node.orelse))
        elif isinstance(node, ast.Try):
            stack.extend(reversed(node.body))
            stack.extend(reversed(node.orelse))
            stack.extend(reversed(node.finalbody))
            for handler in node.handlers:
                stack.extend(reversed(handler.body))


def _absolute_import_base(node: ast.ImportFrom, package: str) -> str:
    """Absolute module an `ImportFrom` reads from, resolving relative imports against `package`."""
    if node.level == 0:
        return node.module or ""
    parts = package.split(".") if package else []
    prefix = ".".join(parts[: len(parts) - (node.level - 1)])
    if node.module:
        return f"{prefix}.{node.module}" if prefix else node.module
    return prefix


def _is_local_import(name: str) -> bool:
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, AttributeError, ValueError):
        return False
    if spec is None:
        return False
    return _is_local_module(name, spec.origin or "")


def extract_from_module(module_name: str, *, origin: Origin) -> Iterable[ConstantEntry]:
    """Extract typed constants from a single module via Hypothesis's helper, skipping site-packages modules.

    Hypothesis pre-filters them: small ints, short strings cap at 20, empty values, bools, infinite floats.
    """
    try:
        from hypothesis.internal.constants_ast import constants_from_module
    except ImportError:  # pragma: no cover
        return

    # Importing user code can raise anything, even `sys.exit()`; extraction failures stay non-fatal, interrupts pass.
    try:
        module = importlib.import_module(module_name)
    except KeyboardInterrupt:  # pragma: no cover
        raise
    except BaseException:
        return

    # Built-in and C-extension modules raise TypeError here; the stdlib-name check rejects them as non-local.
    try:
        source_path = inspect.getsourcefile(module) or ""
    except TypeError:
        source_path = ""
    if not _is_local_module(module_name, source_path):
        return

    result = constants_from_module(module)

    for value in sorted(result.strings):
        yield ConstantEntry(value=value, type="string", origins=(origin,))
    for integer in sorted(result.integers):
        yield ConstantEntry(value=integer, type="integer", origins=(origin,))
    for number in sorted(result.floats):
        yield ConstantEntry(value=number, type="float", origins=(origin,))
    for raw in sorted(result.bytes):
        yield ConstantEntry(value=raw, type="bytes", origins=(origin,))

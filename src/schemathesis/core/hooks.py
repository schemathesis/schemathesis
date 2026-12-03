import importlib.util
import os
import sys

from schemathesis.core.errors import HookError

HOOKS_MODULE_ENV_VAR = "SCHEMATHESIS_HOOKS"
# Executing a hooks file again would register its hooks again, unlike a cached module import.
_LOADED_FILES: set[str] = set()


def load_from_env() -> None:
    hooks = os.getenv(HOOKS_MODULE_ENV_VAR)
    if hooks:
        load_from_path(hooks)


def load_from_path(module_path: str) -> None:
    try:
        if os.sep in module_path or module_path.endswith(".py"):
            _load_from_file(module_path)
        else:
            # Hooks modules may live in the working directory, which is not always importable
            cwd = os.getcwd()
            if cwd not in sys.path:
                sys.path.append(cwd)
            __import__(module_path)
    except Exception as exc:
        raise HookError(module_path) from exc


def _load_from_file(path: str) -> None:
    resolved = os.path.realpath(path)
    if resolved in _LOADED_FILES:
        return
    # A private name, so a hooks file never replaces an importable module of the same file name.
    name = "_schemathesis_hooks"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load hooks from: {path}")
    module = importlib.util.module_from_spec(spec)
    # Code run at import time, e.g. `@dataclass`, looks the module up by name.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    _LOADED_FILES.add(resolved)

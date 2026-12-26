import os
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pytest

import schemathesis

SRC = str(Path(__file__).parent.parent / "src")


def _run_in_new_process(code):
    subprocess.run([sys.executable, "-c", code], check=True, env={**os.environ, "PYTHONPATH": SRC})


def test_dev_version(monkeypatch):
    monkeypatch.delitem(sys.modules, "schemathesis.core.version")

    def not_installed(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", not_installed)
    from schemathesis.core.version import SCHEMATHESIS_VERSION

    assert SCHEMATHESIS_VERSION == "dev"


def test_builtin_check_importable_from_checks_module():
    # Built-in checks register lazily, so a fresh interpreter catches the import-order dependency
    code = "from schemathesis.checks import content_type_conformance"
    _run_in_new_process(code)


def test_state_machine_importable_from_stateful_module():
    code = (
        "from schemathesis.stateful import APIStateMachine\n"
        "from schemathesis.generation.stateful import state_machine\n"
        "assert APIStateMachine is state_machine.APIStateMachine\n"
    )
    _run_in_new_process(code)


def test_builtin_checks_outlive_scoped_extensions():
    # The first schema load registers the built-in checks, and here it happens inside the scope
    code = (
        "import schemathesis\n"
        "from schemathesis.checks import CHECKS\n"
        "with schemathesis.scoped_extensions():\n"
        "    schemathesis.openapi.from_dict({'openapi': '3.0.2', 'info': {'title': 'T', 'version': '1'}, 'paths': {}})\n"
        "assert 'status_code_conformance' in {check.__name__ for check in CHECKS.get_all()}\n"
    )
    _run_in_new_process(code)


def test_openapi_checks_registered_without_cli():
    # Library users load schemas without importing the CLI or the pytest plugin
    code = (
        "import schemathesis\n"
        "from schemathesis.checks import CHECKS\n"
        "schemathesis.openapi.from_dict({'openapi': '3.0.2', 'info': {'title': 'T', 'version': '1'}, 'paths': {}})\n"
        "assert 'status_code_conformance' in {check.__name__ for check in CHECKS.get_all()}\n"
    )
    _run_in_new_process(code)


def test_soap_loaders_available_without_cli():
    # The CLI imports the SOAP loaders itself, so only a fresh interpreter shows whether they are public
    _run_in_new_process("import schemathesis\nschemathesis.soap.from_url")


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("from_uri", "Use `schemathesis.openapi.from_url` instead"),
        ("from_pytest_fixture", "Use `schemathesis.pytest.from_fixture` instead"),
        ("DataGenerationMethod", "Use `schemathesis.GenerationMode` instead"),
        ("from_aiohttp", "It has no replacement"),
    ],
    ids=["moved-loader", "pytest-loader", "renamed", "no-replacement"],
)
def test_removed_v3_attribute_names_replacement(name, message):
    with pytest.raises(AttributeError, match=rf"Schemathesis 4 removed `schemathesis\.{name}`\. {message}"):
        getattr(schemathesis, name)


def test_unknown_attribute_error_unchanged():
    with pytest.raises(AttributeError, match=r"^module 'schemathesis' has no attribute 'unknown'$"):
        schemathesis.unknown  # noqa: B018

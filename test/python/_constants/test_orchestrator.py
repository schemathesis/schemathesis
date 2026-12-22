import functools
import sys
from pathlib import Path

import pytest
from flask import Flask, jsonify

from schemathesis.core.warnings import SchemathesisWarning
from schemathesis.python import constants
from schemathesis.python._constants import orchestrator
from schemathesis.python._constants.orchestrator import extract_all
from schemathesis.python._constants.pool import ConstantsPool
from schemathesis.python._constants.registry import SourceRegistry
from schemathesis.python._constants.warnings import iter_constants_warnings
from test.python._constants.fixtures.dep_pkg import flask_app, shared
from test.python._constants.helpers import pool_values

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _on_path():
    sys.path.insert(0, str(FIXTURES))
    yield
    sys.path.remove(str(FIXTURES))
    for name in list(sys.modules):
        for top in ("sample_pkg", "exit_pkg", "empty_module"):
            if name == top or name.startswith(f"{top}."):
                sys.modules.pop(name)


def test_orchestrator_survives_module_that_exits_on_import():
    # `sys.exit()` or `pytest.skip` at import raises BaseException, which must not abort extraction or the run.
    registry = SourceRegistry()

    @registry.register
    def from_modules():
        return ["exit_at_import", "sample_pkg.values"]

    result = extract_all(registry=registry)
    assert "active" in pool_values(result, "string")


def test_orchestrator_survives_subpackage_that_exits_during_walk():
    # A subpackage that sys.exit()s mid-walk must not discard the whole source.
    registry = SourceRegistry()

    @registry.register
    def from_pkg():
        return ["exit_pkg"]

    result = extract_all(registry=registry)
    assert "exitpkg_ok" in pool_values(result, "string")


def test_orchestrator_extracts_from_packages_with_and_without_submodules(tmp_path, monkeypatch):
    bare = tmp_path / "bare_pkg"
    bare.mkdir()
    (bare / "__init__.py").write_text('GREETING = "bare_value"\n')
    nested = tmp_path / "nested_pkg"
    nested.mkdir()
    (nested / "__init__.py").write_text("")
    (nested / "child.py").write_text('GREETING = "child_value"\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    registry = SourceRegistry()

    @registry.register
    def from_packages():
        return ["bare_pkg", "nested_pkg"]

    result = extract_all(registry=registry)
    assert sorted(pool_values(result, "string")) == ["bare_value", "child_value"]


def test_orchestrator_runs_sources_and_builds_pool():
    registry = SourceRegistry()

    @registry.register
    def from_sample():
        return ["sample_pkg.values"]

    result = extract_all(registry=registry)
    assert isinstance(result, ConstantsPool)
    assert not result.is_empty()
    assert 12345 in pool_values(result, "integer")
    assert "active" in pool_values(result, "string")


def test_orchestrator_isolates_source_errors():
    registry = SourceRegistry()

    @registry.register
    def boom():
        raise RuntimeError("intentional")

    @registry.register
    def good():
        return ["sample_pkg.values"]

    result = extract_all(registry=registry)
    assert not result.is_empty()
    # The raising source is recorded so its silent failure can be surfaced to the user.
    assert [(f.source, "intentional" in f.reason) for f in result.failures] == [("boom", True)]


def test_registered_source_resolving_to_no_modules_is_recorded():
    registry = SourceRegistry()

    @registry.register
    def empty():
        return []

    result = extract_all(registry=registry)
    assert [f.source for f in result.failures] == ["empty"]


def test_registered_source_scanning_a_literal_free_module_is_not_recorded():
    # A scanned module without keepable literals is empty, not a failure.
    registry = SourceRegistry()

    @registry.register
    def no_literals():
        return ["empty_module"]

    result = extract_all(registry=registry)
    assert result.failures == ()


def test_app_source_failure_is_not_recorded():
    # Auto-extraction from an app is best-effort, so a raising app source stays silent.
    def failing_app():
        raise RuntimeError("boom")

    result = extract_all(registry=SourceRegistry(), extra_sources=[failing_app])
    assert result.failures == ()


def test_pool_failures_convert_to_schema_warnings():
    registry = SourceRegistry()

    @registry.register
    def boom():
        raise RuntimeError("bad")

    pool = extract_all(registry=registry)
    warnings = iter_constants_warnings(pool)
    assert [(w.kind, w.operation_label) for w in warnings] == [(SchemathesisWarning.CONSTANTS_EXTRACTION, None)]
    assert "boom" in warnings[0].message


def test_constants_extraction_warning_is_not_grouped():
    registry = SourceRegistry()

    @registry.register
    def boom():
        raise RuntimeError("bad")

    pool = extract_all(registry=registry)
    assert iter_constants_warnings(pool)[0].group is None


def test_orchestrator_falls_back_to_app_module():
    # No adapter matches a niche framework, yet the module defining the app still gets its constants collected.
    class NicheApp:
        pass

    NicheApp.__module__ = "sample_pkg.values"

    registry = SourceRegistry()

    @registry.register
    def from_niche_app():
        return NicheApp()

    assert "active" in pool_values(extract_all(registry=registry), "string")


def test_adapter_failing_to_list_handlers_is_recorded():
    app = Flask("test.python._constants.fixtures.dep_pkg")
    app.view_functions = None
    registry = SourceRegistry()

    @registry.register
    def from_app():
        return app

    result = extract_all(registry=registry)
    assert result.is_empty()
    assert [f.source for f in result.failures] == ["from_app"]


def test_orchestrator_fallback_does_not_walk_the_apps_package():
    # Walking the package imports modules the app never touches, firing their import side effects.
    class NicheApp:
        pass

    NicheApp.__module__ = "test.python._constants.fixtures.dep_pkg.flask_app"

    modules, _ = orchestrator._resolve_with_adapters(NicheApp())
    assert "test.python._constants.fixtures.dep_pkg.optional" not in modules


def test_orchestrator_isolates_generator_iteration_error():
    # A generator raising mid-iteration, after its source returned, must not stop later sources from contributing.
    registry = SourceRegistry()

    def faulty_iterator():
        yield "sample_pkg.values"
        raise RuntimeError("boom")

    @registry.register
    def from_faulty():
        return faulty_iterator()

    @registry.register
    def from_sample():
        return ["sample_pkg.values"]

    result = extract_all(registry=registry)
    assert "active" in pool_values(result, "string")
    assert [f.source for f in result.failures] == ["from_faulty"]


def test_source_without_name_is_handled():
    # A `functools.partial` (or callable instance) has no `__name__`; extraction must not crash on it.
    registry = SourceRegistry()
    registry.register(functools.partial(lambda: ["sample_pkg.values"]))
    result = extract_all(registry=registry)
    assert "active" in pool_values(result, "string")


def test_symlinked_third_party_package_is_not_user_code(tmp_path, monkeypatch):
    # `spec.origin` comes back via the symlink; roots are realpath'd, so the compare must resolve symlinks too.
    root = tmp_path / "site-packages"
    real_pkg = root / "vendored_pkg"
    real_pkg.mkdir(parents=True)
    (real_pkg / "__init__.py").touch()
    link_parent = tmp_path / "elsewhere"
    link_parent.mkdir()
    (link_parent / "vendored_pkg").symlink_to(real_pkg)

    monkeypatch.syspath_prepend(str(link_parent))
    monkeypatch.setattr(orchestrator, "_THIRD_PARTY_ROOTS", (str(root),))
    assert orchestrator._is_likely_user_package("vendored_pkg") is False


def test_package_linked_from_package_cache_is_not_user_code(tmp_path, monkeypatch):
    # Installers can symlink files from a package cache, so `spec.origin` resolves outside site-packages.
    cached_source = tmp_path / "cache" / "cached_pkg" / "__init__.py"
    cached_source.parent.mkdir(parents=True)
    cached_source.touch()
    root = tmp_path / "site-packages"
    (root / "cached_pkg").mkdir(parents=True)
    (root / "cached_pkg" / "__init__.py").symlink_to(cached_source)

    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setattr(orchestrator, "_THIRD_PARTY_ROOTS", (str(root),))
    assert orchestrator._is_likely_user_package("cached_pkg") is False


def test_module_object_source_is_collected():
    registry = SourceRegistry()

    @registry.register
    def from_module():
        return shared

    result = extract_all(registry=registry)
    assert shared.UNLOCK_TOKEN in pool_values(result, "string")


@pytest.mark.parametrize(
    "app_module",
    ["json", "__main__", "no_such_top_level_pkg_xyz", "pytest", ".weird"],
    ids=["stdlib", "dunder-main", "absent", "third-party", "empty-top-level"],
)
def test_app_from_non_user_package_yields_no_constants(app_module):
    # The fallback rejects stdlib, dunder, absent, installed and malformed module names, so nothing is collected.
    class App:
        pass

    App.__module__ = app_module

    registry = SourceRegistry()

    @registry.register
    def from_app():
        return App()

    assert extract_all(registry=registry).is_empty()


def test_orchestrator_ignores_source_returning_none():
    registry = SourceRegistry()

    @registry.register
    def nothing():
        return None

    @registry.register
    def good():
        return ["sample_pkg.values"]

    result = extract_all(registry=registry)
    assert "active" in pool_values(result, "string")


def _interrupted_source():
    raise KeyboardInterrupt


def _interrupted_module_listing():
    yield "sample_pkg.values"
    raise KeyboardInterrupt


@pytest.mark.parametrize(
    "source", [_interrupted_source, _interrupted_module_listing], ids=["source-call", "module-iteration"]
)
def test_orchestrator_reraises_keyboard_interrupt_from_source(source):
    registry = SourceRegistry()
    registry.register(source)

    with pytest.raises(KeyboardInterrupt):
        extract_all(registry=registry)


def test_orchestrator_keeps_partial_results_when_source_raises_base_exception():
    # A source raising a non-Exception like SystemExit must not abort the run; earlier sources' constants survive.
    registry = SourceRegistry()

    @registry.register
    def good():
        return ["sample_pkg.values"]

    @registry.register
    def exits():
        raise SystemExit("boom")

    result = extract_all(registry=registry)
    assert "active" in pool_values(result, "string")
    assert [f.source for f in result.failures] == ["exits"]


def test_orchestrator_follows_handler_module_local_imports():
    # The handler's constant lives in a module it imports, so extraction must follow that import.
    registry = SourceRegistry()

    @registry.register
    def from_app():
        return flask_app.app

    result = extract_all(registry=registry)
    assert "zx9secreta3f9c1e7" in pool_values(result, "string")


def test_constants_extracted_from_a_list_of_apps(tmp_path):
    class HandlerWithoutModule:
        __module__ = None

        def __call__(self):
            return "ok"

    (tmp_path / "namespace_pkg").mkdir()
    sys.path.insert(0, str(tmp_path))
    try:
        registry = SourceRegistry()

        @registry.register
        def from_apps():
            namespace_app = Flask("namespace_pkg")
            namespace_app.add_url_rule("/x", "x", HandlerWithoutModule())
            return [namespace_app, flask_app.app]

        result = extract_all(registry=registry)
    finally:
        sys.path.remove(str(tmp_path))
    assert "zx9secreta3f9c1e7" in pool_values(result, "string")
    assert result.failures == ()


def test_orchestrator_does_not_walk_package_named_by_flask_import_name():
    # Walking the app's whole package imports modules the app never touches, firing their import side effects.
    modules, _ = orchestrator._resolve_with_adapters(Flask("test.python._constants.fixtures.dep_pkg"))
    assert "test.python._constants.fixtures.dep_pkg.optional" not in modules


def test_orchestrator_does_not_scan_installed_module_of_a_library_view():
    # A library-provided view (GraphQL, admin) lives in site-packages; its module is not user code.
    app = Flask("test.python._constants.fixtures.dep_pkg.flask_app")
    app.add_url_rule("/x", "x", jsonify)

    modules, _ = orchestrator._resolve_with_adapters(app)
    assert not [name for name in modules if name == "flask" or name.startswith("flask.")]


def test_orchestrator_does_not_scan_installed_package_named_by_flask_import_name():
    # A library-built app points `import_name` at site-packages, whose constants are third-party anyway.
    modules, _ = orchestrator._resolve_with_adapters(Flask("hypothesis"))
    assert not [name for name in modules if name == "hypothesis" or name.startswith("hypothesis.")]


def test_orchestrator_merges_origins_for_overlapping_sources():
    registry = SourceRegistry()

    @registry.register
    def first_source():
        return ["sample_pkg.values"]

    @registry.register
    def second_source():
        return ["sample_pkg.values"]

    result = extract_all(registry=registry)

    entry = next(entry for entry in result.entries_for("string") if entry.value == "active")
    assert {origin.source for origin in entry.origins} == {"first_source", "second_source"}


def _make_source():
    def source():
        return ["sample_pkg.values"]

    return source


@pytest.mark.parametrize(
    ("registered", "expected"),
    [([0, 1], [0, 1]), ([0, 0], [0])],
    ids=["distinct-both-kept", "same-source-deduplicated"],
)
def test_registry_keeps_distinct_sources_and_dedups_identity(registered, expected):
    registry = SourceRegistry()
    sources = [_make_source(), _make_source()]
    for index in registered:
        registry.register(sources[index])
    assert registry.get_all() == [sources[index] for index in expected]


def test_registry_uses_identity_for_equal_callable_instances():
    class Source:
        def __call__(self):
            return []

        def __eq__(self, other):
            return isinstance(other, Source)

    registry = SourceRegistry()
    first = Source()
    second = Source()
    registry.register(first)
    registry.register(second)

    registered = registry.get_all()
    assert len(registered) == 2
    assert registered[0] is first
    assert registered[1] is second


def test_registry_clear_empties_the_registry():
    registry = SourceRegistry()
    registry.register(_make_source())
    registry.clear()
    assert registry.get_all() == []


def test_constants_decorator_rejects_non_callable():
    with pytest.raises(TypeError, match="expects a callable"):
        constants(123)

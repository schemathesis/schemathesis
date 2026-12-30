from __future__ import annotations

import os
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from random import Random
from typing import ClassVar

from schemathesis._compat import loads
from schemathesis.config._analysis import AnalysisConfig, ConstantsConfig
from schemathesis.config._auth import (
    ApiKeyAuthConfig,
    DynamicTokenAuthConfig,
    HttpBasicAuthConfig,
    HttpBearerAuthConfig,
    WSSecurityAuthConfig,
)
from schemathesis.config._cache import CacheConfig
from schemathesis.config._checks import (
    CheckConfig,
    ChecksConfig,
    NotAServerErrorConfig,
    PositiveDataAcceptanceConfig,
    SimpleCheckConfig,
)
from schemathesis.config._dictionaries import DictionaryDefinition, parse_dictionaries
from schemathesis.config._diff_base import DiffBase
from schemathesis.config._env import resolve_nested
from schemathesis.config._error import ConfigError
from schemathesis.config._fuzz import FuzzConfig
from schemathesis.config._generation import GenerationConfig
from schemathesis.config._health_check import HealthCheck
from schemathesis.config._operations import OperationConfig, OperationsConfig
from schemathesis.config._output import OutputConfig, SanitizationConfig, TruncationConfig
from schemathesis.config._phases import (
    CoveragePhaseConfig,
    ExamplesPhaseConfig,
    ExtraDataSourcesConfig,
    FuzzingPhaseConfig,
    InferenceAlgorithm,
    OperationOrdering,
    PhasesConfig,
    StatefulPhaseConfig,
)
from schemathesis.config._projects import ProjectConfig, ProjectsConfig, get_workers_count
from schemathesis.config._report import DEFAULT_REPORT_DIRECTORY, ReportConfig, ReportFormat, ReportsConfig
from schemathesis.config._warnings import SchemathesisWarning, WarningsConfig

__all__ = [
    "SchemathesisConfig",
    "ConfigError",
    "HealthCheck",
    "ReportConfig",
    "ReportsConfig",
    "ReportFormat",
    "DEFAULT_REPORT_DIRECTORY",
    "CacheConfig",
    "GenerationConfig",
    "AnalysisConfig",
    "ConstantsConfig",
    "OutputConfig",
    "SanitizationConfig",
    "TruncationConfig",
    "ChecksConfig",
    "CheckConfig",
    "NotAServerErrorConfig",
    "PositiveDataAcceptanceConfig",
    "SimpleCheckConfig",
    "PhasesConfig",
    "FuzzingPhaseConfig",
    "CoveragePhaseConfig",
    "ExamplesPhaseConfig",
    "StatefulPhaseConfig",
    "ExtraDataSourcesConfig",
    "InferenceAlgorithm",
    "OperationOrdering",
    "OperationConfig",
    "OperationsConfig",
    "ProjectsConfig",
    "ProjectConfig",
    "get_workers_count",
    "SchemathesisWarning",
    "WarningsConfig",
    "ApiKeyAuthConfig",
    "DynamicTokenAuthConfig",
    "HttpBasicAuthConfig",
    "HttpBearerAuthConfig",
    "WSSecurityAuthConfig",
    "FuzzConfig",
    "DictionaryDefinition",
]


@dataclass(repr=False, slots=True)
class SchemathesisConfig(DiffBase):
    color: bool | None
    suppress_health_check: list[HealthCheck]
    _seed: int | None
    _config_path: str | None
    wait_for_schema: float | int | None
    # In-process application to test, as `module:attribute`.
    app: str | None
    max_failures: int | None
    max_time: int | None
    reports: ReportsConfig
    cache: CacheConfig
    output: OutputConfig
    projects: ProjectsConfig
    dictionaries: dict[str, DictionaryDefinition]
    extensions: dict[str, dict[str, object]]
    # Seed for configs without an explicit one, shared by all processes of a run (e.g. pytest-xdist workers)
    shared_seed: ClassVar[int | None] = None

    def __init__(
        self,
        *,
        color: bool | None = None,
        suppress_health_check: list[HealthCheck] | None = None,
        seed: int | None = None,
        wait_for_schema: float | int | None = None,
        app: str | None = None,
        max_failures: int | None = None,
        max_time: int | None = None,
        reports: ReportsConfig | None = None,
        cache: CacheConfig | None = None,
        output: OutputConfig | None = None,
        projects: ProjectsConfig | None = None,
        dictionaries: dict[str, DictionaryDefinition] | None = None,
        extensions: dict[str, dict[str, object]] | None = None,
    ):
        self.color = color
        self.suppress_health_check = suppress_health_check or []
        self._seed = seed
        if seed is not None:
            self._mark_source_keys(("seed",))
        self._config_path = None
        self.wait_for_schema = wait_for_schema
        self.app = app
        self.max_failures = max_failures
        self.max_time = max_time
        self.reports = reports or ReportsConfig()
        self.cache = cache or CacheConfig()
        self.output = output or OutputConfig()
        self.projects = projects or ProjectsConfig()
        self.projects._set_parent(self)
        self.dictionaries = dictionaries or {}
        self.extensions = extensions or {}

    @property
    def seed(self) -> int:
        if self._seed is None:
            self._seed = self.shared_seed if self.shared_seed is not None else Random().getrandbits(128)
        return self._seed

    @property
    def has_explicit_seed(self) -> bool:
        """Whether the user provided the seed, as opposed to one generated for this run."""
        return "seed" in self._source_keys

    @property
    def config_path(self) -> str | None:
        """Filesystem path to the loaded configuration file; `None` for the default configuration."""
        return self._config_path

    @classmethod
    def discover(cls) -> SchemathesisConfig:
        """Load the nearest `schemathesis.toml` or `pyproject.toml` with `[tool.schemathesis]`, or the defaults."""
        current_dir = os.getcwd()

        while True:
            candidate = os.path.join(current_dir, "schemathesis.toml")
            if os.path.isfile(candidate):
                return cls.from_path(candidate)

            pyproject = os.path.join(current_dir, "pyproject.toml")
            if os.path.isfile(pyproject):
                with open(pyproject, encoding="utf-8") as fd:
                    table = _pyproject_table(loads(fd.read()))
                if table is not None:
                    return cls._from_file_data(table, pyproject)

            # Worktrees and submodules have a `.git` file instead of a directory
            if os.path.exists(os.path.join(current_dir, ".git")):
                break

            parent = os.path.dirname(current_dir)
            if parent == current_dir:
                break
            current_dir = parent

        return cls()

    def update(
        self,
        *,
        color: bool | None = None,
        suppress_health_check: list[HealthCheck] | None = None,
        seed: int | None = None,
        wait_for_schema: float | int | None = None,
        app: str | None = None,
        max_failures: int | None,
        max_time: int | None = None,
    ) -> None:
        """Set top-level configuration options."""
        if seed is not None:
            self._seed = seed
            self._mark_source_keys(("seed",))
        self._apply(
            color=color,
            suppress_health_check=suppress_health_check,
            wait_for_schema=wait_for_schema,
            app=app,
            max_failures=max_failures,
            max_time=max_time,
        )

    @classmethod
    def from_path(cls, path: PathLike | str) -> SchemathesisConfig:
        """Load configuration from a file path."""
        with open(path, encoding="utf-8") as fd:
            data = loads(fd.read())
        if Path(path).name == "pyproject.toml":
            table = _pyproject_table(data)
            if table is None:
                raise ConfigError(f"No [tool.schemathesis] table in {path}")
            data = table
        return cls._from_file_data(data, path)

    @classmethod
    def _from_file_data(cls, data: dict, path: PathLike | str) -> SchemathesisConfig:
        resolved_path = str(Path(path).resolve())
        config = cls.from_dict(data, base_dir=os.path.dirname(resolved_path))
        config._config_path = resolved_path
        return config

    @classmethod
    def from_str(cls, data: str, *, base_dir: str | None = None) -> SchemathesisConfig:
        """Parse configuration from a string."""
        parsed = loads(data)
        return cls.from_dict(parsed, base_dir=base_dir)

    @classmethod
    def from_dict(cls, data: dict, *, base_dir: str | None = None) -> SchemathesisConfig:
        """Create a config instance from a dictionary."""
        from jsonschema_rs import ValidationError

        from schemathesis.config._validator import CONFIG_VALIDATOR, InstancePath, without_temporal_values

        replaced: dict[InstancePath, object] = {}
        instance = without_temporal_values(data, (), replaced)
        try:
            CONFIG_VALIDATOR.validate(instance)
        except ValidationError as exc:
            raise ConfigError.from_validation_error(exc, replaced) from None
        if replaced:
            # Only free-form tables, such as `[parameters]`, accept a `null` in place of a date or time
            path, value = next(iter(replaced.items()))
            raise ConfigError.from_temporal_value(path, value)
        # The only place that resolves placeholders of a config file, so every setting supports them
        data = resolve_nested(data)
        dictionaries = parse_dictionaries(data, base_dir=base_dir)
        projects = ProjectsConfig.from_dict(data, dictionaries=dictionaries)
        return cls(
            color=data.get("color"),
            suppress_health_check=[HealthCheck(name) for name in data.get("suppress-health-check", [])],
            seed=data.get("seed"),
            wait_for_schema=data.get("wait-for-schema"),
            app=data.get("app"),
            max_failures=data.get("max-failures"),
            max_time=data.get("max-time"),
            reports=ReportsConfig.from_dict(data.get("reports", {})),
            cache=CacheConfig.from_dict(data.get("cache", {})),
            output=OutputConfig.from_dict(data.get("output", {})),
            projects=projects,
            dictionaries=dictionaries,
            extensions=data.get("extensions", {}),
        )._mark_source_keys(data)


def _pyproject_table(data: dict) -> dict | None:
    tool = data.get("tool")
    if isinstance(tool, dict):
        return tool.get("schemathesis")
    return None

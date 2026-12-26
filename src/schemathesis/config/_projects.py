from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar

from schemathesis.baseline import Baseline
from schemathesis.config._analysis import AnalysisConfig
from schemathesis.config._auth import AuthConfig, WSSecurityAuthConfig
from schemathesis.config._cache import CacheConfig
from schemathesis.config._checks import ChecksConfig
from schemathesis.config._dictionaries import DictionaryDefinition
from schemathesis.config._diff_base import DiffBase
from schemathesis.config._env import resolve, resolve_headers, resolve_nested
from schemathesis.config._error import ConfigError, invalid_workers_message
from schemathesis.config._fuzz import FuzzConfig
from schemathesis.config._generation import GenerationConfig
from schemathesis.config._health_check import HealthCheck
from schemathesis.config._operations import OperationConfig, OperationsConfig, parse_request_retries
from schemathesis.config._output import OutputConfig
from schemathesis.config._parameters import load_parameters
from schemathesis.config._phases import PhasesConfig
from schemathesis.config._rate_limit import build_limiter, resolve_rate_limit
from schemathesis.config._report import ReportsConfig
from schemathesis.config._servers import ServersConfig
from schemathesis.config._warnings import WarningsConfig
from schemathesis.core import HYPOTHESIS_IN_MEMORY_DATABASE_IDENTIFIER, NOT_SET, NotSet, hooks
from schemathesis.core.transport import DEFAULT_MAX_STREAM_EVENTS, RequestSettings
from schemathesis.core.validation import validate_base_url, validate_origin

if TYPE_CHECKING:
    from collections.abc import Callable

    import hypothesis
    from pyrate_limiter import Limiter

    from schemathesis.config import SchemathesisConfig
    from schemathesis.schemas import APIOperation

    SectionT = TypeVar("SectionT", ChecksConfig, GenerationConfig)

    class ConfigLevel(Protocol):
        """The project, an operation or a phase: each can set its own checks and generation options."""

        checks: ChecksConfig
        generation: GenerationConfig


DEFAULT_WORKERS = 1
# Generation options and the Hypothesis setting each one controls.
GENERATION_OPTION_TO_HYPOTHESIS_SETTING = {
    "max_examples": "max_examples",
    "deterministic": "derandomize",
    "database": "database",
    "no_shrink": "phases",
}


def get_workers_count() -> int:
    """Number of CPUs available to the current process, or `DEFAULT_WORKERS` when undetectable."""
    if hasattr(os, "sched_getaffinity"):
        # Unlike `os.cpu_count`, respects CPU limits on some Unix systems
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or DEFAULT_WORKERS


@dataclass(repr=False)
class ProjectConfig(DiffBase):
    _parent: SchemathesisConfig | None
    # Command-line options, which outrank every configuration level, operations and phases included.
    _override: ProjectConfig | None
    baseline: str | None
    base_url: str | None
    origin: str | None
    headers: dict | None
    hooks: str | list[str] | None
    proxy: str | None
    workers: int
    continue_on_failure: bool | None
    tls_verify: bool | str | None
    rate_limit: Limiter | Literal["auto"] | None
    max_redirects: int | None
    max_stream_events: int | None
    request_timeout: float | int | None
    request_retries: int | None
    request_cert: str | None
    request_cert_key: str | None
    parameters: dict[str, Any]
    warnings: WarningsConfig
    auth: AuthConfig
    servers: ServersConfig
    checks: ChecksConfig
    phases: PhasesConfig
    fuzz: FuzzConfig
    generation: GenerationConfig
    analysis: AnalysisConfig
    operations: OperationsConfig

    __slots__ = (
        "_parent",
        "_override",
        "baseline",
        "_baseline_cache",
        "base_url",
        "origin",
        "headers",
        "hooks",
        "proxy",
        "workers",
        "continue_on_failure",
        "tls_verify",
        "rate_limit",
        "_rate_limit",
        "max_redirects",
        "max_stream_events",
        "request_timeout",
        "request_retries",
        "request_cert",
        "request_cert_key",
        "parameters",
        "warnings",
        "auth",
        "servers",
        "checks",
        "phases",
        "fuzz",
        "generation",
        "analysis",
        "operations",
    )

    def __init__(
        self,
        *,
        parent: SchemathesisConfig | None = None,
        baseline: str | None = None,
        base_url: str | None = None,
        origin: str | None = None,
        headers: dict | None = None,
        hooks_: str | list[str] | None = None,
        workers: int | Literal["auto"] = DEFAULT_WORKERS,
        proxy: str | None = None,
        continue_on_failure: bool | None = None,
        tls_verify: bool | str = True,
        rate_limit: str | None = None,
        max_redirects: int | None = None,
        max_stream_events: int | None = None,
        request_timeout: float | int | None = None,
        request_retries: int | None = None,
        request_cert: str | None = None,
        request_cert_key: str | None = None,
        parameters: dict[str, Any] | None = None,
        warnings: WarningsConfig | None = None,
        auth: AuthConfig | None = None,
        servers: ServersConfig | None = None,
        checks: ChecksConfig | None = None,
        phases: PhasesConfig | None = None,
        fuzz: FuzzConfig | None = None,
        generation: GenerationConfig | None = None,
        analysis: AnalysisConfig | None = None,
        operations: OperationsConfig | None = None,
    ) -> None:
        self._parent = parent
        self._override = None
        if base_url is not None:
            _validate_base_url(base_url)
        self.baseline = baseline
        self._baseline_cache: Baseline | None = None
        self.base_url = base_url
        if origin is not None:
            _validate_origin(origin)
        self.origin = origin
        self.headers = headers
        self.hooks = hooks_
        hooks.load_from_env()
        for path in [hooks_] if isinstance(hooks_, str) else hooks_ or []:
            hooks.load_from_path(path)
        # The schema accepts whole floats like `2.0` as integers, but TOML keeps them apart
        if isinstance(workers, float):
            raise ConfigError(invalid_workers_message(workers))
        if isinstance(workers, int):
            self.workers = workers
        else:
            self.workers = get_workers_count()
        self.proxy = proxy
        self.continue_on_failure = continue_on_failure
        self.tls_verify = tls_verify
        self.rate_limit = resolve_rate_limit(rate_limit)
        self._rate_limit = rate_limit
        self.max_redirects = max_redirects
        self.max_stream_events = max_stream_events
        self.request_timeout = request_timeout
        self.request_retries = request_retries
        self.request_cert = request_cert
        self.request_cert_key = request_cert_key
        self.parameters = parameters or {}
        self.warnings = warnings or WarningsConfig.from_value(None)
        self.auth = auth or AuthConfig()
        self.servers = servers or ServersConfig()
        self.checks = checks or ChecksConfig()
        self.phases = phases or PhasesConfig()
        self.fuzz = fuzz or FuzzConfig()
        self.generation = generation or GenerationConfig()
        self.analysis = analysis or AnalysisConfig()
        self.operations = operations or OperationsConfig()

    @classmethod
    def from_hierarchy(cls, configs: list[ProjectConfig]) -> ProjectConfig:  # type: ignore[override]
        merged: ProjectConfig = DiffBase.from_hierarchy.__func__(cls, configs)  # type: ignore[attr-defined]
        # The target URL is a single decision, so the closest config that makes it wins entirely
        for config in configs:
            if config.base_url is not None or config.origin is not None:
                merged.base_url = config.base_url
                merged.origin = config.origin
                break
        # A certificate set without a key bundles its own, so keys from lower-priority configs do not belong to it
        for config in configs:
            if config.request_cert is not None or config.request_cert_key is not None:
                merged.request_cert_key = config.request_cert_key
                break
        return merged

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        dictionaries: dict[str, DictionaryDefinition] | None = None,
    ) -> ProjectConfig:
        dictionaries = dictionaries or {}
        if "base-url" in data and "origin" in data:
            raise ConfigError("`base-url` and `origin` are mutually exclusive - pick one.")
        return cls(
            baseline=resolve(data.get("baseline")),
            base_url=resolve(data.get("base-url")),
            origin=resolve(data.get("origin")),
            headers=resolve_headers(data),
            hooks_=resolve_nested(data.get("hooks")),
            workers=data.get("workers", DEFAULT_WORKERS),
            proxy=resolve(data.get("proxy")),
            continue_on_failure=data.get("continue-on-failure", None),
            tls_verify=resolve(data.get("tls-verify", True)),
            rate_limit=resolve(data.get("rate-limit")),
            max_redirects=data.get("max-redirects"),
            max_stream_events=data.get("max-stream-events"),
            request_timeout=data.get("request-timeout"),
            request_retries=parse_request_retries(data.get("request-retries")),
            request_cert=resolve(data.get("request-cert")),
            request_cert_key=resolve(data.get("request-cert-key")),
            parameters=load_parameters(data, dictionaries=dictionaries),
            auth=AuthConfig.from_dict(data.get("auth", {})),
            servers=ServersConfig.from_dict(data.get("servers", {})),
            warnings=WarningsConfig.from_value(data.get("warnings")),
            checks=ChecksConfig.from_dict(data.get("checks", {})),
            phases=PhasesConfig.from_dict(data.get("phases", {}), dictionaries=dictionaries),
            fuzz=FuzzConfig.from_dict(data.get("fuzz", {})),
            generation=GenerationConfig.from_dict(data.get("generation", {}), dictionaries=dictionaries),
            analysis=AnalysisConfig.from_dict(data.get("analysis", {})),
            operations=OperationsConfig(
                operations=[
                    OperationConfig.from_dict(operation, dictionaries=dictionaries)
                    for operation in data.get("operations", [])
                ]
            ),
        )._mark_source_keys(data)

    def update(
        self,
        *,
        base_url: str | None = None,
        baseline: str | None = None,
        origin: str | None = None,
        headers: dict | None = None,
        basic_auth: tuple[str, str] | None = None,
        wfc_auth: str | None = None,
        wfc_user: str | None = None,
        workers: int | Literal["auto"] | None = None,
        continue_on_failure: bool | None = None,
        rate_limit: str | None = None,
        max_redirects: int | None = None,
        request_timeout: float | int | None = None,
        request_retries: int | None = None,
        tls_verify: bool | str | None = None,
        request_cert: str | None = None,
        request_cert_key: str | None = None,
        parameters: dict[str, Any] | None = None,
        proxy: str | None = None,
        suppress_health_check: list[HealthCheck] | None = None,
        warnings: WarningsConfig | None = None,
    ) -> None:
        if base_url is not None:
            _validate_base_url(base_url)
            self.base_url = base_url
            self._mark_source_keys(("base_url",))

        if baseline is not None:
            self.baseline = baseline
            self._mark_source_keys(("baseline",))

        if origin is not None:
            _validate_origin(origin)
            self.origin = origin
            self._mark_source_keys(("origin",))

        if headers is not None:
            _headers = self.headers or {}
            _headers.update(headers)
            self.headers = _headers
            self._mark_source_keys(("headers",))

        if basic_auth is not None:
            self.auth.update(basic=basic_auth)

        if wfc_auth is not None or wfc_user is not None:
            self.auth.update(wfc_path=wfc_auth, wfc_user=wfc_user)

        if workers is not None:
            if isinstance(workers, int):
                self.workers = workers
            else:
                self.workers = get_workers_count()
            self._mark_source_keys(("workers",))

        if rate_limit is not None:
            if rate_limit != "auto":
                self.rate_limit = build_limiter(rate_limit)
            else:
                self.rate_limit = "auto"
            self._mark_source_keys(("rate_limit",))

        self._apply(
            continue_on_failure=continue_on_failure,
            max_redirects=max_redirects,
            request_timeout=request_timeout,
            request_retries=request_retries,
            tls_verify=tls_verify,
            request_cert=request_cert,
            request_cert_key=request_cert_key,
            proxy=proxy,
            parameters=parameters,
            suppress_health_check=suppress_health_check,
            warnings=warnings,
        )

    def load_baseline(self) -> Baseline | None:
        """Known failures recorded for this project, or `None` when no baseline is configured."""
        if self.baseline is None:
            return None
        if self._baseline_cache is None:
            self._baseline_cache = Baseline.load(Path(self.baseline))
        return self._baseline_cache

    @property
    def config_path(self) -> str | None:
        """Filesystem path to the loaded configuration file; `None` for the default configuration."""
        if self._parent is not None:
            return self._parent.config_path
        return None

    def _operation_config(self, operation: APIOperation | None) -> OperationConfig | None:
        if operation is None:
            return None
        return self.operations.get_for_operation(operation=operation)

    def _from_command_line(self, option: str) -> bool:
        return self._override is not None and option in self._override._source_keys

    def auth_for(self, *, operation: APIOperation | None = None) -> tuple[str, str] | None:
        """Get auth credentials, prioritizing operation-specific configs."""
        if operation is not None and operation.is_on_another_host:
            return None
        config = self._operation_config(operation)
        if (
            config is not None
            and config.auth.basic is not None
            and (self._override is None or self._override.auth.basic is None)
        ):
            return config.auth.basic
        return self.auth.basic

    @property
    def has_ws_security(self) -> bool:
        """Whether any operation has a login for SOAP messages."""
        auths = [self.auth, *(operation.auth for operation in self.operations.operations)]
        return any(auth.ws_security is not None for auth in auths)

    def ws_security_for(self, *, operation: APIOperation) -> WSSecurityAuthConfig | None:
        """Get the login for SOAP messages, prioritizing operation-specific configs."""
        config = self.operations.get_for_operation(operation=operation)
        return config.auth.ws_security or self.auth.ws_security

    def headers_for(self, *, operation: APIOperation | None = None) -> dict[str, str]:
        """Get explicitly configured headers."""
        if operation is not None and operation.is_on_another_host:
            return {}
        headers = self.headers.copy() if self.headers else {}
        config = self._operation_config(operation)
        if config is not None and config.headers is not None and not self._from_command_line("headers"):
            headers.update(config.headers)
        return headers

    def max_redirects_for(self, *, operation: APIOperation | None = None) -> int | None:
        config = self._operation_config(operation)
        if config is not None and config.max_redirects is not None and not self._from_command_line("max_redirects"):
            return config.max_redirects
        return self.max_redirects

    def max_stream_events_for(self, *, operation: APIOperation | None = None) -> int:
        config = self._operation_config(operation)
        if config is not None and config.max_stream_events is not None:
            return config.max_stream_events
        if self.max_stream_events is not None:
            return self.max_stream_events
        return DEFAULT_MAX_STREAM_EVENTS

    def request_timeout_for(self, *, operation: APIOperation | None = None) -> float | int | None:
        return self._request_timeout(self._operation_config(operation))

    def _request_timeout(self, config: OperationConfig | None) -> float | int | None:
        if config is not None and config.request_timeout is not None and not self._from_command_line("request_timeout"):
            return config.request_timeout
        return self.request_timeout

    def request_retries_for(self, *, operation: APIOperation | None = None) -> int | None:
        config = self._operation_config(operation)
        if config is not None and config.request_retries is not None and not self._from_command_line("request_retries"):
            return config.request_retries
        return self.request_retries

    def continue_on_failure_for(self, *, operation: APIOperation) -> bool:
        config = self.operations.get_for_operation(operation=operation)
        if config.continue_on_failure is not None and not self._from_command_line("continue_on_failure"):
            return config.continue_on_failure
        return bool(self.continue_on_failure)

    def tls_verify_for(self, *, operation: APIOperation | None = None) -> bool | str | None:
        return self._tls_verify(self._operation_config(operation))

    def _tls_verify(self, config: OperationConfig | None) -> bool | str | None:
        if config is not None and config.tls_verify is not None and not self._from_command_line("tls_verify"):
            return config.tls_verify
        return self.tls_verify

    def request_cert_for(self, *, operation: APIOperation | None = None) -> str | tuple[str, str] | None:
        if operation is not None and operation.is_on_another_host:
            return None
        config = self._operation_config(operation)
        if config is not None and config.request_cert is not None and not self._from_command_line("request_cert"):
            if config.request_cert_key:
                return config.request_cert, config.request_cert_key
            return config.request_cert
        if self.request_cert is not None:
            if self.request_cert_key:
                return self.request_cert, self.request_cert_key
            return self.request_cert
        return None

    def request_settings_for(self, *, operation: APIOperation | None = None) -> RequestSettings:
        config = self._operation_config(operation)
        return RequestSettings(
            timeout=self._request_timeout(config),
            verify=self._tls_verify(config),
            cert=self.request_cert_for(operation=operation),
            proxy=self._proxy(config),
        )

    def schema_request_kwargs(self) -> dict[str, object]:
        """Keyword arguments for the HTTP request that fetches the API schema."""
        settings = self.request_settings_for()
        kwargs: dict[str, object] = {"verify": settings.verify}
        if settings.cert:
            kwargs["cert"] = settings.cert
        auth = self.auth_for()
        if auth is not None:
            kwargs["auth"] = auth
        headers = self.headers_for()
        if headers:
            kwargs["headers"] = headers
        proxies = settings.proxies
        if proxies is not None:
            kwargs["proxies"] = proxies
        return kwargs

    def proxy_for(self, *, operation: APIOperation | None = None) -> str | None:
        return self._proxy(self._operation_config(operation))

    def _proxy(self, config: OperationConfig | None) -> str | None:
        if config is not None and config.proxy is not None and not self._from_command_line("proxy"):
            return config.proxy
        return self.proxy

    def rate_limit_for(self, *, operation: APIOperation | None = None) -> Limiter | Literal["auto"] | None:
        config = self._operation_config(operation)
        if config is not None and config.rate_limit is not None and not self._from_command_line("rate_limit"):
            return config.rate_limit
        return self.rate_limit

    def warnings_for(self, *, operation: APIOperation | None = None) -> WarningsConfig:
        # Some non-fatal schema parsing errors have no operation
        config = self._operation_config(operation)
        if config is None or config.warnings is None:
            return self.warnings
        warnings = WarningsConfig.from_value(True) if config.warnings is True else config.warnings
        configs = [warnings, self.warnings]
        if self._override is not None:
            configs.insert(0, self._override.warnings)
        return WarningsConfig.from_hierarchy(configs)

    def phases_for(self, *, operation: APIOperation | None) -> PhasesConfig:
        configs = []
        if operation is not None:
            for operation_config in self.operations.operations:
                if operation_config._filter_set.applies_to(operation=operation):
                    configs.append(operation_config.phases)
        if not configs:
            return self.phases
        configs.append(self.phases)
        if self._override is not None:
            configs.insert(0, self._override.phases)
        return PhasesConfig.from_hierarchy(configs)

    def generation_for(
        self,
        *,
        operation: APIOperation | None = None,
        phase: str | None = None,
    ) -> GenerationConfig:
        return self._merged_for(lambda config: config.generation, operation=operation, phase=phase)

    def checks_config_for(
        self,
        *,
        operation: APIOperation | None = None,
        phase: str | None = None,
    ) -> ChecksConfig:
        return self._merged_for(lambda config: config.checks, operation=operation, phase=phase)

    def _merged_for(
        self, section_of: Callable[[ConfigLevel], SectionT], *, operation: APIOperation | None, phase: str | None
    ) -> SectionT:
        """One section merged from the command line, matching operations, the phase and the project, in this order."""
        configs = []
        if operation is not None:
            for operation_config in self.operations.operations:
                if operation_config._filter_set.applies_to(operation=operation):
                    if phase is not None:
                        configs.append(section_of(operation_config.phases.get_by_name(name=phase)))
                    configs.append(section_of(operation_config))
        if phase is not None:
            configs.append(section_of(self.phases_for(operation=operation).get_by_name(name=phase)))
        project = section_of(self)
        if not configs:
            return project
        configs.append(project)
        if self._override is not None:
            configs.insert(0, section_of(self._override))
        return type(project).from_hierarchy(configs)

    def explicit_hypothesis_settings(
        self,
        *,
        operation: APIOperation | None = None,
        phase: str | None = None,
    ) -> set[str]:
        """Names of Hypothesis settings that a config file, CLI option or `update()` call set, whatever the value."""
        generation = self.generation_for(operation=operation, phase=phase)
        names = {
            setting
            for option, setting in GENERATION_OPTION_TO_HYPOTHESIS_SETTING.items()
            if option in generation._source_keys
        }
        if "suppress_health_check" in self._get_parent()._source_keys:
            names.add("suppress_health_check")
        return names

    def get_hypothesis_settings(
        self,
        *,
        operation: APIOperation | None = None,
        phase: str | None = None,
        apply_ci_profile: bool = True,
    ) -> hypothesis.settings:
        """Hypothesis settings for this config.

        With `apply_ci_profile=False`, the `ci` profile Hypothesis loads on its own in CI environments is skipped,
        so the same command behaves the same locally and in CI.
        """
        import hypothesis
        from hypothesis._settings import CI
        from hypothesis.database import DirectoryBasedExampleDatabase, InMemoryExampleDatabase

        config = self.generation_for(operation=operation, phase=phase)
        kwargs: dict[str, Any] = {}

        if config.max_examples is not None:
            kwargs["max_examples"] = config.max_examples
        phases = set(hypothesis.Phase) - {hypothesis.Phase.explain}
        if config.no_shrink:
            phases.discard(hypothesis.Phase.shrink)
        database = config.database
        # Examples saved by earlier runs would make the same seed send different requests
        if database is None and self.has_explicit_seed:
            database = "none"
        if database is not None:
            if database.lower() == "none":
                kwargs["database"] = None
                phases.discard(hypothesis.Phase.reuse)
            elif database == HYPOTHESIS_IN_MEMORY_DATABASE_IDENTIFIER:
                kwargs["database"] = InMemoryExampleDatabase()
            else:
                kwargs["database"] = DirectoryBasedExampleDatabase(database)

        parent = None
        if not apply_ci_profile and hypothesis.settings.default is CI:
            parent = hypothesis.settings.get_profile("default")
        return hypothesis.settings(
            parent,
            derandomize=config.deterministic,
            print_blob=False,
            deadline=None,
            verbosity=hypothesis.Verbosity.quiet,
            suppress_health_check=[check for item in self.suppress_health_check for check in item.as_hypothesis()],
            phases=phases,
            # Stateful tests span operations, so operation-specific config does not apply
            stateful_step_count=self.phases.stateful.max_steps,
            **kwargs,
        )

    def named_project_title(self, title: str | None) -> str | None:
        """Return `title` when it is the name of a `[[project]]` block."""
        if title is not None and title in self._get_parent().projects.named:
            return title
        return None

    def _get_parent(self) -> SchemathesisConfig:
        if self._parent is None:
            from schemathesis.config import SchemathesisConfig

            self._parent = SchemathesisConfig.discover()
        return self._parent

    @property
    def dictionaries(self) -> dict[str, DictionaryDefinition]:
        return self._get_parent().dictionaries

    @property
    def extensions(self) -> dict[str, dict[str, object]]:
        return self._get_parent().extensions

    @property
    def output(self) -> OutputConfig:
        return self._get_parent().output

    @property
    def wait_for_schema(self) -> float | int | None:
        return self._get_parent().wait_for_schema

    @property
    def app(self) -> str | None:
        return self._get_parent().app

    @property
    def max_failures(self) -> int | None:
        return self._get_parent().max_failures

    @max_failures.setter
    def max_failures(self, value: int) -> None:
        parent = self._get_parent()
        parent.max_failures = value

    @property
    def max_time(self) -> int | None:
        return self._get_parent().max_time

    @max_time.setter
    def max_time(self, value: int | None) -> None:
        parent = self._get_parent()
        parent.max_time = value

    @property
    def reports(self) -> ReportsConfig:
        return self._get_parent().reports

    @property
    def cache(self) -> CacheConfig:
        return self._get_parent().cache

    @property
    def suppress_health_check(self) -> list[HealthCheck]:
        return self._get_parent().suppress_health_check

    @suppress_health_check.setter
    def suppress_health_check(self, value: list[HealthCheck]) -> None:
        parent = self._get_parent()
        parent.suppress_health_check = value
        parent._mark_source_keys(("suppress_health_check",))

    @property
    def seed(self) -> int:
        return self._get_parent().seed

    @seed.setter
    def seed(self, value: int) -> None:
        parent = self._get_parent()
        parent._seed = value
        parent._mark_source_keys(("seed",))

    @property
    def has_explicit_seed(self) -> bool:
        return self._get_parent().has_explicit_seed


def _validate_base_url(base_url: str) -> None:
    try:
        validate_base_url(base_url)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None


def _validate_origin(origin: str) -> None:
    try:
        validate_origin(origin)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None


@dataclass(repr=False)
class ProjectsConfig(DiffBase):
    default: ProjectConfig
    named: dict[str, ProjectConfig]

    __slots__ = ("default", "named", "_override")

    def __init__(
        self,
        *,
        default: ProjectConfig | None = None,
        named: dict[str, ProjectConfig] | None = None,
    ) -> None:
        self.default = default or ProjectConfig()
        self.named = named or {}
        self._override: ProjectConfig | NotSet = NOT_SET

    @property
    def override(self) -> ProjectConfig:
        if isinstance(self._override, NotSet):
            self._override = ProjectConfig()
            self._override._parent = self.default._parent
        return self._override

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        dictionaries: dict[str, DictionaryDefinition] | None = None,
    ) -> ProjectsConfig:
        return cls(
            default=ProjectConfig.from_dict(data, dictionaries=dictionaries),
            named={
                project["title"]: ProjectConfig.from_dict(project, dictionaries=dictionaries)
                for project in data.get("project", [])
            },
        )._mark_source_keys(data)

    def _set_parent(self, parent: SchemathesisConfig) -> None:
        self.default._parent = parent
        for project in self.named.values():
            project._parent = parent

    def get_default(self) -> ProjectConfig:
        config = ProjectConfig.from_hierarchy([self.override, self.default])
        config._parent = self.default._parent
        config._override = self.override
        return config

    def get(self, schema: dict[str, Any]) -> ProjectConfig:
        # Priority: `override`, then the project's own config, then the default project config
        configs = []
        if not isinstance(self._override, NotSet):
            configs.append(self._override)
        info = schema.get("info")
        title = info.get("title") if isinstance(info, dict) else None
        if isinstance(title, str):
            named = self.named.get(title)
            if named is not None:
                configs.append(named)
        if not configs:
            return self.default
        configs.append(self.default)
        config = ProjectConfig.from_hierarchy(configs)
        config._parent = self.default._parent
        if not isinstance(self._override, NotSet):
            config._override = self._override
        return config

from __future__ import annotations

import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import product
from typing import TYPE_CHECKING, Any, Literal

from schemathesis.config._auth import AuthConfig
from schemathesis.config._checks import ChecksConfig
from schemathesis.config._dictionaries import DictionaryDefinition
from schemathesis.config._diff_base import DiffBase
from schemathesis.config._env import resolve, resolve_headers
from schemathesis.config._error import ConfigError
from schemathesis.config._generation import GenerationConfig
from schemathesis.config._parameters import load_parameters
from schemathesis.config._phases import PhasesConfig
from schemathesis.config._rate_limit import resolve_rate_limit
from schemathesis.config._servers import ServersConfig
from schemathesis.config._warnings import WarningsConfig
from schemathesis.core.errors import IncorrectUsage
from schemathesis.filters import (
    OPERATIONS,
    SELECTION,
    DeclaredFilter,
    FilterSet,
    HasAPIOperation,
    expression_to_filter_function,
    is_deprecated,
)

if TYPE_CHECKING:
    from pyrate_limiter import Limiter

    from schemathesis.schemas import APIOperation


def parse_request_retries(value: int | float | dict | None) -> int | None:
    if value is None:
        return None
    # The schema accepts whole floats like `2.0` as integers, but TOML keeps them apart
    if isinstance(value, float) or (isinstance(value, dict) and isinstance(value["max-attempts"], float)):
        raise ConfigError("'request-retries' must be a non-negative integer")
    if isinstance(value, int):
        return value
    # schema guarantees key exists
    return value["max-attempts"]


FILTER_ATTRIBUTES = [
    ("name", "name"),
    ("method", "method"),
    ("path", "path"),
    ("tag", "tag"),
    ("operation-id", "operation_id"),
]


def _build_filter_set(
    *,
    by: Callable[[HasAPIOperation], bool] | None,
    names: tuple[str, ...],
    methods: tuple[str, ...],
    paths: tuple[str, ...],
    tags: tuple[str, ...],
    operation_ids: tuple[str, ...],
    name_regex: tuple[str, ...],
    method_regex: tuple[str, ...],
    path_regex: tuple[str, ...],
    tag_regex: tuple[str, ...],
    operation_id_regex: tuple[str, ...],
) -> FilterSet:
    filter_set = FilterSet()
    if by:
        filter_set.include(by)
    for name in names:
        filter_set.include(name=name)
    for method in methods:
        filter_set.include(method=method)
    for path in paths:
        filter_set.include(path=path)
    for tag in tags:
        filter_set.include(tag=tag)
    for operation_id in operation_ids:
        filter_set.include(operation_id=operation_id)
    if name_regex or method_regex or path_regex or tag_regex or operation_id_regex:
        # Patterns of one attribute match any of them, while different attributes must all match.
        for name_pattern, method_pattern, path_pattern, tag_pattern, operation_id_pattern in product(
            name_regex or (None,),
            method_regex or (None,),
            path_regex or (None,),
            tag_regex or (None,),
            operation_id_regex or (None,),
        ):
            filter_set.include(
                name_regex=name_pattern,
                method_regex=method_pattern,
                path_regex=path_pattern,
                tag_regex=tag_pattern,
                operation_id_regex=operation_id_pattern,
            )
    return filter_set


@contextmanager
def reraise_filter_error(attr: str) -> Generator:
    try:
        yield
    except IncorrectUsage:
        raise ConfigError(
            f"Filter for '{attr}' already exists. You can't simultaneously include and exclude the same thing."
        ) from None
    except re.error as exc:
        raise ConfigError(
            f"Filter for '{attr}' contains an invalid regular expression: {exc.pattern!r}\n\n  {exc}"
        ) from None


@dataclass
class OperationsConfig(DiffBase):
    operations: list[OperationConfig]

    __slots__ = ("operations", "_cache")

    def __init__(self, *, operations: list[OperationConfig] | None = None):
        self.operations = operations or []
        self._cache: dict[APIOperation, OperationConfig] = {}

    def __repr__(self) -> str:
        if self.operations:
            return f"[{', '.join(DiffBase.__repr__(config) for config in self.operations)}]"
        return "[]"

    @classmethod
    def from_hierarchy(cls, configs: list[OperationsConfig]) -> OperationsConfig:  # type: ignore[override]
        return cls(operations=sum([config.operations for config in configs], []))

    def get_for_operation(self, operation: APIOperation) -> OperationConfig:
        if operation not in self._cache:
            configs = [config for config in self.operations if config._filter_set.applies_to(operation)]
            if not configs:
                self._cache[operation] = OperationConfig()
            else:
                self._cache[operation] = OperationConfig.from_hierarchy(configs)
        return self._cache[operation]

    def create_filter_set(
        self,
        *,
        include_path: tuple[str, ...],
        include_method: tuple[str, ...],
        include_name: tuple[str, ...],
        include_tag: tuple[str, ...],
        include_operation_id: tuple[str, ...],
        include_path_regex: tuple[str, ...],
        include_method_regex: tuple[str, ...],
        include_name_regex: tuple[str, ...],
        include_tag_regex: tuple[str, ...],
        include_operation_id_regex: tuple[str, ...],
        exclude_path: tuple[str, ...],
        exclude_method: tuple[str, ...],
        exclude_name: tuple[str, ...],
        exclude_tag: tuple[str, ...],
        exclude_operation_id: tuple[str, ...],
        exclude_path_regex: tuple[str, ...],
        exclude_method_regex: tuple[str, ...],
        exclude_name_regex: tuple[str, ...],
        exclude_tag_regex: tuple[str, ...],
        exclude_operation_id_regex: tuple[str, ...],
        include_by: Callable | None,
        exclude_by: Callable | None,
        exclude_deprecated: bool,
    ) -> FilterSet:
        include_set = _build_filter_set(
            by=include_by,
            names=include_name,
            methods=include_method,
            paths=include_path,
            tags=include_tag,
            operation_ids=include_operation_id,
            name_regex=include_name_regex,
            method_regex=include_method_regex,
            path_regex=include_path_regex,
            tag_regex=include_tag_regex,
            operation_id_regex=include_operation_id_regex,
        )
        exclude_set = _build_filter_set(
            by=exclude_by,
            names=exclude_name,
            methods=exclude_method,
            paths=exclude_path,
            tags=exclude_tag,
            operation_ids=exclude_operation_id,
            name_regex=exclude_name_regex,
            method_regex=exclude_method_regex,
            path_regex=exclude_path_regex,
            tag_regex=exclude_tag_regex,
            operation_id_regex=exclude_operation_id_regex,
        )

        if exclude_deprecated:
            exclude_set.include(is_deprecated)

        return self.filter_set_with(include=include_set, exclude=exclude_set)

    def filter_set_with(self, include: FilterSet, exclude: FilterSet | None = None) -> FilterSet:
        if not self.operations and exclude is None:
            return include.clone()
        operations = list(self.operations)

        final = FilterSet()
        exclude = exclude or FilterSet()

        def is_deselected(ctx: HasAPIOperation) -> bool:
            """Whether an `[[operations]]` entry turns this operation off."""
            return any(
                not operation_config.enabled and operation_config._filter_set.match(ctx)
                for operation_config in operations
            )

        def priority_filter(ctx: HasAPIOperation) -> bool:
            """Filter operations according to CLI and config priority."""
            if is_deselected(ctx):
                return False

            if not include.is_empty():
                if exclude.is_empty():
                    return include.match(ctx)
                return include.match(ctx) and not exclude.match(ctx)
            elif not exclude.is_empty():
                return not exclude.match(ctx)

            return True

        if include.is_empty() and exclude.is_empty():
            # Includes are alternatives, so one matching every enabled operation would cancel any include added later.
            final.exclude(is_deselected)
        else:
            final.include(priority_filter)
        # Matching is collapsed into `priority_filter`, which erases what the user wrote; keep it for reporting.
        final._declared = [
            *(DeclaredFilter(filter_, True, SELECTION) for filter_ in include._includes),
            *(DeclaredFilter(filter_, False, SELECTION) for filter_ in include._excludes),
            *(DeclaredFilter(filter_, False, SELECTION) for filter_ in exclude._includes),
            *(DeclaredFilter(filter_, False, SELECTION) for filter_ in exclude._excludes),
            *(
                DeclaredFilter(filter_, True, OPERATIONS)
                for operation_config in operations
                for filter_ in operation_config._filter_set._includes
            ),
        ]
        # Turning an operation off means "never send this request", including as an unexpected method.
        final._is_deselected = is_deselected

        return final


@dataclass
class OperationConfig(DiffBase):
    _filter_set: FilterSet
    enabled: bool
    headers: dict | None
    proxy: str | None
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
    warnings: WarningsConfig | Literal[True] | None
    auth: AuthConfig
    servers: ServersConfig
    checks: ChecksConfig
    phases: PhasesConfig
    generation: GenerationConfig

    __slots__ = (
        "_filter_set",
        "enabled",
        "headers",
        "proxy",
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
        "generation",
    )

    def __init__(
        self,
        *,
        filter_set: FilterSet | None = None,
        enabled: bool = True,
        headers: dict | None = None,
        proxy: str | None = None,
        continue_on_failure: bool | None = None,
        tls_verify: bool | str | None = None,
        rate_limit: str | None = None,
        max_redirects: int | None = None,
        max_stream_events: int | None = None,
        request_timeout: float | int | None = None,
        request_retries: int | None = None,
        request_cert: str | None = None,
        request_cert_key: str | None = None,
        parameters: dict[str, Any] | None = None,
        warnings: WarningsConfig | Literal[True] | None = None,
        auth: AuthConfig | None = None,
        servers: ServersConfig | None = None,
        checks: ChecksConfig | None = None,
        phases: PhasesConfig | None = None,
        generation: GenerationConfig | None = None,
    ) -> None:
        self._filter_set = filter_set or FilterSet()
        self.enabled = enabled
        self.headers = headers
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
        self.warnings = warnings
        self.auth = auth or AuthConfig()
        self.servers = servers or ServersConfig()
        self.checks = checks or ChecksConfig()
        self.phases = phases or PhasesConfig()
        self.generation = generation or GenerationConfig()

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        dictionaries: dict[str, DictionaryDefinition] | None = None,
    ) -> OperationConfig:
        filter_set = FilterSet()
        seen = set()
        for key_suffix, arg_suffix in (("", ""), ("-regex", "_regex")):
            for attr, arg_name in FILTER_ATTRIBUTES:
                key = f"include-{attr}{key_suffix}"
                if key in data:
                    seen.add(key)
                    with reraise_filter_error(attr):
                        filter_set.include(**{f"{arg_name}{arg_suffix}": data[key]})
                key = f"exclude-{attr}{key_suffix}"
                if key in data:
                    seen.add(key)
                    with reraise_filter_error(attr):
                        filter_set.exclude(**{f"{arg_name}{arg_suffix}": data[key]})
        for key, method in (("include-by", filter_set.include), ("exclude-by", filter_set.exclude)):
            if key in data:
                seen.add(key)
                expression = data[key]
                try:
                    func = expression_to_filter_function(expression)
                    method(func)
                except ValueError:
                    raise ConfigError(f"Invalid filter expression: '{expression}'") from None
        if not set(data) - seen:
            raise ConfigError("Operation filters defined, but no settings are being overridden")

        warnings_value = data.get("warnings")
        # `True` only turns warnings on, the other options come from the project.
        warnings: WarningsConfig | Literal[True] | None
        if warnings_value is True or warnings_value is None:
            warnings = warnings_value
        else:
            warnings = WarningsConfig.from_value(warnings_value)

        return cls(
            filter_set=filter_set,
            enabled=data.get("enabled", True),
            headers=resolve_headers(data),
            proxy=resolve(data.get("proxy")),
            continue_on_failure=data.get("continue-on-failure", None),
            tls_verify=resolve(data.get("tls-verify")),
            rate_limit=resolve(data.get("rate-limit")),
            max_redirects=data.get("max-redirects"),
            max_stream_events=data.get("max-stream-events"),
            request_timeout=data.get("request-timeout"),
            request_retries=parse_request_retries(data.get("request-retries")),
            request_cert=resolve(data.get("request-cert")),
            request_cert_key=resolve(data.get("request-cert-key")),
            parameters=load_parameters(data, dictionaries=dictionaries or {}),
            warnings=warnings,
            auth=AuthConfig.from_dict(data.get("auth", {})),
            servers=ServersConfig.from_dict(data.get("servers", {})),
            checks=ChecksConfig.from_dict(data.get("checks", {})),
            phases=PhasesConfig.from_dict(data.get("phases", {}), dictionaries=dictionaries),
            generation=GenerationConfig.from_dict(data.get("generation", {}), dictionaries=dictionaries),
        )._mark_source_keys(data)

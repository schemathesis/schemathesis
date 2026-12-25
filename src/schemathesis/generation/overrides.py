from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from schemathesis.config import ProjectConfig
from schemathesis.config._dictionaries import ParameterDictionaryBinding, lookup_parameter
from schemathesis.core.parameters import PARAMETER_LOCATIONS, ParameterLocation
from schemathesis.core.transforms import diff
from schemathesis.transport.prepare import params_by_name

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation, OperationParameter


@dataclass(slots=True)
class Override:
    query: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, Any] = field(default_factory=dict)
    cookies: dict[str, Any] = field(default_factory=dict)
    path_parameters: dict[str, Any] = field(default_factory=dict)
    body: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_send_kwargs(cls, kwargs: Mapping[str, Any]) -> Override:
        """The query, headers and cookies a request was sent with, as passed to the transport."""
        return cls(
            query=dict(params_by_name(kwargs.get("params"))),
            headers=kwargs.get("headers") or {},
            cookies=kwargs.get("cookies") or {},
            path_parameters={},
            body={},
        )

    def items(self) -> Iterator[tuple[ParameterLocation, dict[str, Any]]]:
        for key, value in (
            (ParameterLocation.QUERY, self.query),
            (ParameterLocation.HEADER, self.headers),
            (ParameterLocation.COOKIE, self.cookies),
            (ParameterLocation.PATH, self.path_parameters),
        ):
            if value:
                yield key, value

    def as_strategy_kwargs(self) -> dict[str, Any]:
        """Overridden parameters keyed by the `Case` container they fill; `body` is not overridable this way."""
        return {location.container_name: entry for location, entry in self.items()}

    def apply_to(self, case: Case) -> None:
        """Merge the overridden parameters into the case's containers; `body` is not overridable this way."""
        for location, entry in self.items():
            name = location.container_name
            container = getattr(case, name)
            # Keep an empty container instead of replacing it, so headers stay case-insensitive.
            if container is None:
                container = {}
            container.update(entry)
            setattr(case, name, container)

    @classmethod
    def from_components(cls, components: dict[ParameterLocation, StoredValue], case: Case) -> Override:
        return Override(
            **{
                kind.container_name: get_component_diff(stored=stored, current=case.get_container(kind))
                for kind, stored in components.items()
            }
        )


def with_config_headers(config: ProjectConfig, *, operation: APIOperation) -> Override:
    """Fixed parameter values from the project config; configured headers win over header overrides."""
    override = for_operation(config, operation=operation)
    override.headers = {**override.headers, **config.headers_for(operation=operation)}
    return override


def for_operation(config: ProjectConfig, *, operation: APIOperation) -> Override:
    operation_config = config.operations.get_for_operation(operation)

    output = Override()
    groups = [
        (output.query, operation.query),
        (output.headers, operation.headers),
        (output.cookies, operation.cookies),
        (output.path_parameters, operation.path_parameters),
    ]
    for container, params in groups:
        for param in params:
            value = None
            if operation_config:
                value = _get_override_value(param, operation_config.parameters)
            if value is None:
                value = _get_override_value(param, config.parameters)
            if value is not None:
                container[param.name] = value
    for location, container in output.items():
        _serialize_structured(container, operation.get_parameter_serializer(location.value))

    return output


def _serialize_structured(container: dict[str, Any], serialize: Callable | None) -> None:
    # Objects and arrays take the wire form of the parameter's `style`, as generated values do.
    if serialize is None:
        return
    for name, value in container.items():
        if isinstance(value, (dict, list)):
            serialized = serialize({name: value})
            # Exploded query and cookie objects spread over one key per property, which a name-keyed override can't hold.
            if serialized.keys() == {name}:
                container[name] = serialized[name]


def _get_override_value(param: OperationParameter, parameters: dict[str, Any]) -> Any:
    # Dictionary bindings go through the strategy overlay; overrides only force scalar values.
    value = lookup_parameter(parameters, name=param.name, location=param.location.value)
    if isinstance(value, ParameterDictionaryBinding):
        return None
    return value


@dataclass(slots=True)
class StoredValue:
    value: Any
    is_generated: bool


def store_original_state(value: Any) -> Any:
    if isinstance(value, Mapping):
        return dict(value)
    return value


def get_component_diff(stored: StoredValue, current: Any) -> dict[str, Any]:
    if not (current and stored.value):
        return {}
    if stored.is_generated:
        # Non-mapping bodies, e.g. GraphQL strings, are not tracked
        if isinstance(stored.value, Mapping) and isinstance(current, Mapping):
            return diff(stored.value, current)
        return {}
    if isinstance(current, Mapping):
        return dict(current)
    return {}


def store_components(case: Case) -> dict[ParameterLocation, StoredValue]:
    return {
        kind: StoredValue(
            value=store_original_state(case.get_container(kind)),
            is_generated=bool(case._meta and kind in case._meta.components),
        )
        for kind in PARAMETER_LOCATIONS
    }

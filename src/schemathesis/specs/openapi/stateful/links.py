from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from schemathesis.auths import without_configured_values
from schemathesis.core import NOT_SET, NotSet
from schemathesis.core.errors import (
    InvalidSchema,
    InvalidTransition,
    OperationNotFound,
    TransitionValidationError,
    format_transition,
)
from schemathesis.core.jsonschema.types import to_json_type_name
from schemathesis.core.output import escape_surrogates
from schemathesis.core.parameters import (
    NAMED_PARAMETER_LOCATIONS,
    ContainerName,
    ParameterLocation,
    plain_body_value,
)
from schemathesis.core.result import Err, Ok, Result
from schemathesis.core.validation import contains_lone_surrogate
from schemathesis.generation.stateful.state_machine import ExtractedParam, StepOutput, Transition
from schemathesis.schemas import APIOperation
from schemathesis.specs.openapi import expressions

if TYPE_CHECKING:
    from schemathesis.specs.openapi.schemas import OpenApiOperation, OpenApiSchema

SCHEMATHESIS_LINK_EXTENSION = "x-schemathesis"


def _ensure_string(value: object, name: str) -> None:
    if not isinstance(value, str):
        raise InvalidSchema(f"`{name}` must be a string, got {to_json_type_name(value)}")


def _object_or_empty(value: object, name: str, errors: list[TransitionValidationError]) -> dict[str, Any]:
    """An object field of a link, empty if it is absent, `null` or malformed; the latter goes to `errors`."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.append(TransitionValidationError(f"`{name}` must be an object, got {to_json_type_name(value)}"))
        return {}
    return value


def malformed_links_error(name: str, source: str, status_code: str, message: str) -> InvalidTransition:
    """Error for links that are too malformed to name their target."""
    return InvalidTransition(
        name=name, source=source, target="?", status_code=status_code, errors=[TransitionValidationError(message)]
    )


def find_link_target(
    schema: OpenApiSchema, definition: Mapping[str, Any], cache: dict[str, APIOperation]
) -> APIOperation:
    """Resolve a link's target operation, memoized per pass (resolving rebuilds it; the result is read-only)."""
    operation_id = definition.get("operationId")
    if operation_id is not None:
        _ensure_string(operation_id, "operationId")
        key = f"id:{operation_id}"
    elif "operationRef" in definition:
        _ensure_string(definition["operationRef"], "operationRef")
        key = f"ref:{definition['operationRef']}"
    else:
        raise InvalidSchema(
            "Link definition is missing both 'operationRef' and 'operationId'. "
            "At least one of these fields must be present to identify the target operation."
        )
    operation = cache.get(key)
    if operation is None:
        if operation_id is not None:
            operation = schema.find_operation_by_id(operation_id)
        else:
            operation = schema.find_operation_by_reference(definition["operationRef"])
        cache[key] = operation
    return operation


@dataclass(slots=True)
class NormalizedParameter:
    location: ParameterLocation | None
    name: str
    expression: str
    container_name: ContainerName
    is_required: bool


@dataclass(repr=False)
class OpenApiLink:
    name: str
    status_code: str
    source: APIOperation
    target: APIOperation
    parameters: list[NormalizedParameter]
    body: dict[str, Any] | NotSet
    merge_body: bool
    is_inferred: bool

    __slots__ = (
        "name",
        "status_code",
        "source",
        "target",
        "parameters",
        "body",
        "merge_body",
        "is_inferred",
        "_cached_extract",
    )

    def __init__(
        self,
        name: str,
        status_code: str,
        definition: object,
        source: OpenApiOperation,
        operation_cache: dict[str, APIOperation] | None = None,
    ):
        self.name = name
        self.status_code = status_code
        self.source = source
        errors: list[TransitionValidationError] = []
        if not isinstance(definition, dict):
            message = f"Link definition must be an object, got {to_json_type_name(definition)}"
            raise malformed_links_error(name, source.label, status_code, message)

        cache = operation_cache if operation_cache is not None else {}
        target_operation: APIOperation | None = None
        reference = definition.get("$ref")
        if reference is not None:
            target = str(reference)
            errors.append(TransitionValidationError(f"Reference '{reference}' could not be resolved"))
        else:
            try:
                target_operation = find_link_target(source.schema, definition, cache)
                self.target = target_operation
                target = target_operation.label
            except OperationNotFound:
                target = definition["operationId"] if "operationId" in definition else definition["operationRef"]
                errors.append(TransitionValidationError(f"Operation '{target}' not found"))
            except InvalidSchema as exc:
                target = "?"
                errors.append(TransitionValidationError(str(exc)))

        extension = _object_or_empty(
            definition.get(SCHEMATHESIS_LINK_EXTENSION) or None, SCHEMATHESIS_LINK_EXTENSION, errors
        )
        parameters = _object_or_empty(definition.get("parameters"), "parameters", errors)
        self.parameters = self._normalize_parameters(parameters, errors, target_operation)
        self.body = definition.get("requestBody", NOT_SET)
        self.merge_body = extension.get("merge_body", True)
        self.is_inferred = extension.get("is_inferred", False)

        if errors:
            raise InvalidTransition(
                name=self.name,
                source=self.source.label,
                target=target,
                status_code=self.status_code,
                errors=errors,
            )

        self._cached_extract = lru_cache(8)(self._extract_impl)

    @property
    def full_name(self) -> str:
        return format_transition(self.source.label, self.status_code, self.name, self.target.label)

    def _normalize_parameters(
        self,
        parameters: dict[str, str],
        errors: list[TransitionValidationError],
        target_operation: APIOperation | None,
    ) -> list[NormalizedParameter]:
        """Resolve containers from a location prefix (`path.id`) or the target operation; problems go to `errors`."""
        result = []
        for parameter, expression in parameters.items():
            location: ParameterLocation | None
            try:
                # The name may contain dots itself, e.g. `query.filter.name`
                _location, name = parameter.split(".", 1)
                location = ParameterLocation(_location)
            except ValueError:
                location = None
                name = parameter

            # Only literal text is sent as written; the rest of an expression is replaced with recorded data.
            literals: list[object] = [expression]
            if isinstance(expression, str):
                literals = []
                try:
                    parsed = expressions.parser.parse(expression)
                    literals.extend(node.value for node in parsed if isinstance(node, expressions.nodes.String))
                    for node in parsed:
                        if isinstance(node, expressions.nodes.NonBodyRequest) and not any(
                            p.name == node.parameter and p.location == node.location
                            for p in self.source.iter_parameters()
                        ):
                            errors.append(
                                TransitionValidationError(
                                    f"Expression `{expression}` references non-existent {node.location} parameter "
                                    f"`{node.parameter}` in `{self.source.label}`"
                                )
                            )
                except Exception as exc:
                    errors.append(TransitionValidationError(str(exc)))
            if contains_lone_surrogate(literals):
                errors.append(
                    TransitionValidationError(
                        f"Value `{escape_surrogates(str(expression))}` of parameter `{parameter}` "
                        "contains a lone surrogate and cannot be sent"
                    )
                )

            if target_operation is None:
                continue
            if "." in name and (
                location not in NAMED_PARAMETER_LOCATIONS
                or any(param.name == parameter for param in target_operation.iter_parameters())
            ):
                # The whole key is a name, e.g. a query parameter declared as `body.user.id`
                location = None
                name = parameter
            try:
                container_name = self._get_parameter_container(location, name, target_operation)
            except TransitionValidationError as exc:
                errors.append(exc)
                continue

            is_required = False
            for param in target_operation.iter_parameters():
                if param.name == name:
                    is_required = param.is_required
                    break
            result.append(NormalizedParameter(location, name, expression, container_name, is_required=is_required))
        return result

    def _get_parameter_container(
        self, location: ParameterLocation | None, name: str, target: APIOperation
    ) -> ContainerName:
        if location:
            return location.container_name

        for param in target.iter_parameters():
            if param.name == name:
                return param.location.container_name
        raise TransitionValidationError(f"Parameter `{name}` is not defined in API operation `{target.label}`")

    def extract(self, output: StepOutput) -> Transition:
        return self._cached_extract(StepOutputWrapper(output))

    def _extract_impl(self, wrapper: StepOutputWrapper) -> Transition:
        output = wrapper.output
        parent_id = output.case.id
        if self.target.is_on_another_host:
            output = StepOutput(output.response, without_configured_values(output.case))
        return Transition(
            id=self.full_name,
            parent_id=parent_id,
            is_inferred=self.is_inferred,
            parameters=self.extract_parameters(output),
            request_body=self.extract_body(output),
        )

    def extract_parameters(self, output: StepOutput) -> dict[ContainerName, dict[str, ExtractedParam]]:
        eval_fn = expressions.evaluate_wildcard if self.is_inferred else expressions.evaluate
        extracted: dict[ContainerName, dict[str, ExtractedParam]] = {}
        for parameter in self.parameters:
            container = extracted.setdefault(parameter.container_name, {})
            value: Result[Any, Exception]
            try:
                value = Ok(
                    eval_fn(
                        parameter.expression, output, keep_path_encoding=parameter.container_name == "path_parameters"
                    )
                )
            except Exception as exc:
                value = Err(exc)
            if parameter.container_name == "body" and isinstance(value, Ok):
                value = Ok(plain_body_value(value.ok()))
            container[parameter.name] = ExtractedParam(
                definition=parameter.expression, value=value, is_required=parameter.is_required
            )
        return extracted

    def extract_body(self, output: StepOutput) -> ExtractedParam | None:
        if not isinstance(self.body, NotSet):
            value: Result[Any, Exception]
            try:
                if self.is_inferred:
                    body = expressions.evaluate_wildcard(self.body, output)
                else:
                    body = expressions.evaluate(self.body, output, evaluate_nested=True)
                value = Ok(plain_body_value(body))
            except Exception as exc:
                value = Err(exc)
            return ExtractedParam(definition=self.body, value=value, is_required=True)
        return None


@dataclass(slots=True)
class StepOutputWrapper:
    """Hashes and compares by case id only, for caching."""

    output: StepOutput

    def __hash__(self) -> int:
        return hash(self.output.case.id)

    def __eq__(self, other: object) -> bool:
        assert isinstance(other, StepOutputWrapper)
        return self.output.case.id == other.output.case.id

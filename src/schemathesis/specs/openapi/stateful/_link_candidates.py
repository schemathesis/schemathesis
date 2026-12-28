from __future__ import annotations

from typing import TYPE_CHECKING, Any

from schemathesis.core import NOT_SET
from schemathesis.core.parameters import NAMED_PARAMETER_LOCATIONS
from schemathesis.core.result import Ok
from schemathesis.core.transforms import UNRESOLVABLE, Unresolvable
from schemathesis.generation.stateful.state_machine import LinkCandidate, StepOutput, Transition
from schemathesis.specs.openapi.stateful import LinkedBody
from schemathesis.specs.openapi.stateful.link_values import (
    count_matches,
    linked_body_definition,
    select_match,
    sendable_value,
    with_body_fields,
)
from schemathesis.specs.openapi.stateful.links import OpenApiLink

if TYPE_CHECKING:
    from collections.abc import Iterator

    from schemathesis.core.transport import Response
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation


def collect_link_candidates(
    *,
    operation: APIOperation,
    case: Case,
    response: Response,
    operations_by_label: dict[str, APIOperation],
    excluded_labels: set[str],
) -> list[LinkCandidate]:
    """Requests that links of this response make possible; links with values it does not have are left out."""
    candidates: list[LinkCandidate] = []
    response_def = operation.responses.find_by_status_code(response.status_code)
    if response_def is None:
        return candidates
    output = StepOutput(response=response, case=case)
    for name, link_def in response_def.iter_links():
        try:
            link = OpenApiLink(name, response_def.status_code, link_def, operation)
        except Exception:
            continue
        target_label = link.target.label
        if target_label not in operations_by_label or target_label in excluded_labels:
            continue
        transition = link.extract(output)
        overrides: dict[str, Any] = {}
        failed = False
        for container_name, container_params in transition.parameters.items():
            container_overrides: dict[str, Any] = {}
            for param_name, param in container_params.items():
                resolved = _resolve(param.value)
                if resolved is _FAILED_EXTRACTION:
                    failed = True
                    break
                container_overrides[param_name] = resolved
            if failed:
                break
            if container_overrides:
                overrides[container_name] = container_overrides
        if failed:
            continue
        request_body = NOT_SET
        if transition.request_body is not None:
            request_body = _resolve(transition.request_body.value)
            if request_body is _FAILED_EXTRACTION:
                continue
        candidates.extend(
            LinkCandidate(target=operations_by_label[target_label], overrides=selected, transition=transition)
            for selected in _overrides_per_match(overrides, request_body, transition, merge_body=link.merge_body)
        )
    return candidates


def _overrides_per_match(
    overrides: dict[str, Any], request_body: Any, transition: Transition, *, merge_body: bool
) -> Iterator[dict[str, Any]]:
    """Overrides for each value a wildcard link matched; linked body values keep the other generated fields."""
    fields = overrides.pop("body", {})
    definition = linked_body_definition(transition, fields)
    body = with_body_fields(request_body, fields, definition)
    if body is not NOT_SET:
        overrides["body"] = body
    # Only a linked request body can replace the generated one
    merge_body = merge_body or request_body is NOT_SET
    for index in range(count_matches(overrides)):
        selected = select_match(overrides, index)
        for location in NAMED_PARAMETER_LOCATIONS:
            container = location.container_name
            if container in selected:
                parameters = transition.parameters[container]
                sent = {
                    name: sendable_value(location, name, parameters[name].definition, value)
                    for name, value in selected[container].items()
                }
                selected[container] = {name: value for name, value in sent.items() if value is not UNRESOLVABLE}
        if merge_body and "body" in selected:
            selected["body"] = LinkedBody(selected["body"], definition, transition.is_inferred)
        yield selected


_FAILED_EXTRACTION: Any = object()


def _resolve(value: Any) -> Any:
    """Unwrap a `Result` Ok value, returning `_FAILED_EXTRACTION` if Err or `Unresolvable`."""
    if not isinstance(value, Ok):
        return _FAILED_EXTRACTION
    inner = value.ok()
    if isinstance(inner, Unresolvable):
        return _FAILED_EXTRACTION
    return inner

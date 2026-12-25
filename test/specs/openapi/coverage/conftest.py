from __future__ import annotations

import jsonschema_rs
import pytest

from schemathesis.core.jsonschema.patterns import update_quantifier
from schemathesis.core.parameters import ParameterLocation
from schemathesis.generation import GenerationMode
from schemathesis.specs.openapi.coverage._schema import CoverageContext
from schemathesis.specs.openapi.formats import get_default_format_strategies


@pytest.fixture
def ctx_factory():
    def _factory(
        *,
        location: ParameterLocation = ParameterLocation.QUERY,
        media_type: tuple[str, str] | None = None,
        generation_modes: list[GenerationMode] | None = None,
        is_required: bool = True,
        allow_extra_parameters: bool = True,
        validator_cls: type[jsonschema_rs.Validator] = jsonschema_rs.Draft4Validator,
        root_schema: dict | None = None,
        update_pattern=update_quantifier,
    ) -> CoverageContext:
        return CoverageContext(
            root_schema=root_schema or {},
            location=location,
            media_type=media_type,
            generation_modes=generation_modes,
            is_required=is_required,
            custom_formats=get_default_format_strategies(),
            validator_cls=validator_cls,
            update_pattern=update_pattern,
            allow_extra_parameters=allow_extra_parameters,
        )

    return _factory


@pytest.fixture
def positive_ctx(ctx_factory):
    return ctx_factory(generation_modes=[GenerationMode.POSITIVE])


@pytest.fixture
def negative_ctx(ctx_factory):
    return ctx_factory(generation_modes=[GenerationMode.NEGATIVE])

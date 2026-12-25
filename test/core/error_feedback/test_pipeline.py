from __future__ import annotations

import json

import pytest

import schemathesis
from schemathesis.core.error_feedback.parsers.confluent import ConfluentParser
from schemathesis.core.error_feedback.parsers.spring import SpringParser
from schemathesis.core.error_feedback.parsers.zod import ZodParser
from schemathesis.core.error_feedback.pipeline import FeedbackPipeline
from schemathesis.core.transport import Response
from schemathesis.generation.case import Case
from test.core.error_feedback.parsers.helpers import SPRING_MESSAGES
from test.core.error_feedback.parsers.test_spring import SPRING_UNHANDLED_VALIDATION_TEXT


def test_pipeline_dispatches_to_spring_parser_for_spring_shape(case_factory, response_factory):
    case = case_factory()
    response = Response.from_any(
        response_factory.requests(
            content=SPRING_MESSAGES,
            content_type="application/json",
            status_code=400,
        )
    )
    observations = FeedbackPipeline.from_registry().parse(
        operation=case.operation,
        case=case,
        response=response,
    )
    assert [o.parameter_path for o in observations] == [("zipcode",), ("city",)]


def test_pipeline_reads_plain_text_spring_validation_errors(case_factory, response_factory):
    case = case_factory()
    response = Response.from_any(
        response_factory.requests(
            content=SPRING_UNHANDLED_VALIDATION_TEXT.encode(),
            content_type="text/plain;charset=UTF-8",
            status_code=400,
        )
    )
    observations = FeedbackPipeline.from_registry().parse(operation=case.operation, case=case, response=response)
    assert [o.parameter_path for o in observations] == [("username",), ("email",)]


@pytest.mark.parametrize(
    ("content", "content_type"),
    [(b"\x00\x01\x02", "application/octet-stream"), (b'{"random": "shape"}', "application/json")],
    ids=["no-known-deserializer", "no-matching-parser"],
)
def test_pipeline_returns_empty_for_unrecognized_response(case_factory, response_factory, content, content_type):
    case = case_factory()
    response = Response.from_any(
        response_factory.requests(
            content=content,
            content_type=content_type,
            status_code=400,
        )
    )
    assert (
        FeedbackPipeline.from_registry().parse(
            operation=case.operation,
            case=case,
            response=response,
        )
        == ()
    )


@pytest.mark.parametrize("error", [ValueError, NotImplementedError])
def test_pipeline_returns_empty_when_custom_deserializer_fails(case_factory, response_factory, error):
    @schemathesis.deserializer("application/vnd.custom")
    def deserialize(ctx, response):
        raise error("Unknown format")

    case = case_factory()
    # Readable as text, but the media type says it is not.
    response = Response.from_any(
        response_factory.requests(
            content=SPRING_UNHANDLED_VALIDATION_TEXT.encode(),
            content_type="application/vnd.custom",
            status_code=400,
        )
    )
    assert FeedbackPipeline.from_registry().parse(operation=case.operation, case=case, response=response) == ()


def test_pipeline_tries_other_parsers_when_the_last_matching_one_learns_nothing(case_factory, response_factory):
    pipeline = FeedbackPipeline([ConfluentParser(), ZodParser()])

    def parse(payload):
        response = Response.from_any(response_factory.requests(content=json.dumps(payload).encode(), status_code=400))
        case = case_factory(body={"operation": ""})
        return [
            observation.parameter_path
            for observation in pipeline.parse(operation=case.operation, case=case, response=response)
        ]

    message = 'Cannot coerce empty String ("") to `Operation` value'
    assert parse({"error_code": 400, "message": message}) == [("operation",)]
    issue = {
        "code": "invalid_type",
        "expected": "string",
        "received": "undefined",
        "path": ["name"],
        "message": "Required",
    }
    assert parse({"error_code": 400, "message": "Request body is empty", "errors": [issue]}) == [("name",)]


def test_pipeline_forwards_case_to_parser(case_factory, response_factory):
    received: list[Case] = []

    class _RecordingSpringParser(SpringParser):
        def parse(self, *, operation, body, case):
            received.append(case)
            return super().parse(operation=operation, body=body, case=case)

    pipeline = FeedbackPipeline([_RecordingSpringParser()])
    case = case_factory()
    response = Response.from_any(
        response_factory.requests(
            content=SPRING_MESSAGES,
            content_type="application/json",
            status_code=400,
        )
    )
    pipeline.parse(operation=case.operation, case=case, response=response)
    assert received == [case]

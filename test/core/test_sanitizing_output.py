import json
from urllib.parse import urlencode

import pytest
from hypothesis import Phase

import schemathesis
from schemathesis import Case
from schemathesis.config import SanitizationConfig
from schemathesis.config._output import DEFAULT_KEYS_TO_SANITIZE, DEFAULT_REPLACEMENT
from schemathesis.core import NOT_SET
from schemathesis.core.output.sanitization import sanitize_headers, sanitize_url, sanitize_value
from schemathesis.core.parameters import RAW_QUERY_STRING_KEY, RawQueryString
from schemathesis.reporting.ndjson import serialize
from schemathesis.transport.requests import REQUESTS_TRANSPORT
from test.utils import run_given


@pytest.fixture
def sanitized_case_factory(case_factory):
    def factory(keys_to_sanitize=DEFAULT_KEYS_TO_SANITIZE, default_replacement=DEFAULT_REPLACEMENT, **kwargs):
        case = case_factory(**kwargs)
        config = SanitizationConfig(keys_to_sanitize=keys_to_sanitize, replacement=default_replacement)
        if case.path_parameters is not None:
            sanitize_value(case.path_parameters, config=config)
        if case.headers is not None:
            sanitize_value(case.headers, config=config)
        if case.cookies is not None:
            sanitize_value(case.cookies, config=config)
        if case.query is not None:
            sanitize_value(case.query, config=config)
        if case.body not in (None, NOT_SET):
            sanitize_value(case.body, config=config)
        return case

    return factory


@pytest.mark.parametrize(
    ("attr", "initial", "expected"),
    [
        ("path_parameters", {"password": "1234"}, {"password": "[Filtered]"}),
        ("headers", {"Authorization": "Bearer token"}, {"Authorization": "[Filtered]"}),
        ("headers", {"Authorization": ["Bearer token"]}, {"Authorization": ["[Filtered]"]}),
        ("headers", {"X-Foo-Authorization": "Bearer token"}, {"X-Foo-Authorization": "[Filtered]"}),
        ("cookies", {"session": "xyz"}, {"session": "[Filtered]"}),
        ("query", {"api_key": "5678"}, {"api_key": "[Filtered]"}),
        ("body", {"nested": {"password": "password"}}, {"nested": {"password": "[Filtered]"}}),
    ],
)
def test_sanitize_case(sanitized_case_factory, attr, initial, expected):
    case = sanitized_case_factory(**{attr: initial})
    assert getattr(case, attr) == expected


def test_sanitize_case_body_not_dict_or_not_set(sanitized_case_factory):
    assert sanitized_case_factory(body="Some string body").body == "Some string body"


def test_sanitize_case_body_is_not_set(sanitized_case_factory):
    assert sanitized_case_factory(body=NOT_SET).body is NOT_SET


def test_sanitize_case_custom_keys_to_sanitize(sanitized_case_factory):
    case = sanitized_case_factory(query={"custom_key": "sensitive"}, keys_to_sanitize=("custom_key",))
    assert case.query["custom_key"] == "[Filtered]"


def test_sanitize_case_custom_replacement(sanitized_case_factory):
    custom_replacement = "[Redacted]"
    case = sanitized_case_factory(path_parameters={"password": "1234"}, default_replacement=custom_replacement)
    assert case.path_parameters["password"] == custom_replacement


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"nested": {"secret": "reveal"}, "foo": 123}, {"nested": {"secret": "[Filtered]"}, "foo": 123}),
        ([{"secret": "reveal"}, 1], [{"secret": "[Filtered]"}, 1]),
        ("string body", "string body"),
        (123, 123),
        (NOT_SET, NOT_SET),
    ],
)
def test_sanitize_case_body_variants(sanitized_case_factory, body, expected):
    assert sanitized_case_factory(body=body).body == expected


URLENCODED_REPLACEMENT = urlencode({"": DEFAULT_REPLACEMENT})[1:]  # skip the `=` character


@pytest.mark.parametrize(
    ("input_url", "expected_url"),
    [
        (
            "http://127.0.0.1/path?param1=value1&param2=value2",
            "http://127.0.0.1/path?param1=value1&param2=value2",
        ),
        (
            "http://user:pass@127.0.0.1/path",
            f"http://{DEFAULT_REPLACEMENT}@127.0.0.1/path",
        ),
        (
            "http://127.0.0.1/path?password=secret&token=abc123",
            f"http://127.0.0.1/path?password={URLENCODED_REPLACEMENT}&token={URLENCODED_REPLACEMENT}",
        ),
        (
            "http://user:pass@127.0.0.1/path?password=secret&token=abc123",
            f"http://{DEFAULT_REPLACEMENT}@127.0.0.1/path?password={URLENCODED_REPLACEMENT}&token={URLENCODED_REPLACEMENT}",
        ),
        (
            "http://127.0.0.1/path?password=secret#fragment",
            f"http://127.0.0.1/path?password={URLENCODED_REPLACEMENT}#fragment",
        ),
        (
            "http://127.0.0.1:8080/path?password=secret",
            f"http://127.0.0.1:8080/path?password={URLENCODED_REPLACEMENT}",
        ),
        (
            "http://127.0.0.1/path?password=secret%20password",
            f"http://127.0.0.1/path?password={URLENCODED_REPLACEMENT}",
        ),
        (
            "http://127.0.0.1/path",
            "http://127.0.0.1/path",
        ),
    ],
)
def test_sanitize_url(input_url, expected_url):
    assert sanitize_url(input_url, config=SanitizationConfig()) == expected_url


@pytest.mark.parametrize(
    ("input_url", "expected_url"),
    [
        ("http://127.0.0.1/path?a=1&b=2&a=3", "http://127.0.0.1/path?a=1&b=2&a=3"),
        ("http://127.0.0.1/path?flag", "http://127.0.0.1/path?flag"),
        ("http://127.0.0.1/path?q=%FF", "http://127.0.0.1/path?q=%FF"),
        ("http://127.0.0.1/path?q=a+b%20c", "http://127.0.0.1/path?q=a+b%20c"),
        (
            "http://127.0.0.1/path?a=1&token=secret&b=%FF&flag&a=3",
            f"http://127.0.0.1/path?a=1&token={URLENCODED_REPLACEMENT}&b=%FF&flag&a=3",
        ),
        ("http://127.0.0.1/path?a=1&token", "http://127.0.0.1/path?a=1&token"),
    ],
    ids=[
        "repeated-keys",
        "bare-flag",
        "invalid-utf8",
        "mixed-space-encoding",
        "sensitive-among-others",
        "bare-sensitive-key",
    ],
)
def test_sanitize_url_preserves_query(input_url, expected_url):
    assert sanitize_url(input_url, config=SanitizationConfig()) == expected_url


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Cookie": "token=a=b; lang=en"}, {"Cookie": "token=[Filtered]; lang=en"}),
        ({"cookie": ["sessionid=abc", "lang=en"]}, {"cookie": ["sessionid=[Filtered]", "lang=en"]}),
        ({"Cookie": " sessionid = abc ;lang=en;"}, {"Cookie": " sessionid =[Filtered];lang=en;"}),
        ({"Cookie": ""}, {"Cookie": ""}),
        ({"Cookie": 42}, {"Cookie": "[Filtered]"}),
        (
            {"Set-Cookie": ["sessionid=xyz; Path=/; HttpOnly", "lang=en; Path=/"]},
            {"Set-Cookie": ["sessionid=[Filtered]; Path=/; HttpOnly", "lang=en; Path=/"]},
        ),
        (
            {"set-cookie": "sessionid=xyz; Expires=Wed, 21 Oct 2026 07:28:00 GMT; Path=/"},
            {"set-cookie": "sessionid=[Filtered]; Expires=Wed, 21 Oct 2026 07:28:00 GMT; Path=/"},
        ),
        ({"Set-Cookie": "lang=en"}, {"Set-Cookie": "lang=en"}),
        ({"Set-Cookie": "lang=en; Path=/, sessionid=xyz; Path=/"}, {"Set-Cookie": "[Filtered]"}),
        ({"Set-Cookie": "sessionid; Path=/"}, {"Set-Cookie": "[Filtered]"}),
        (
            {"Authorization": ["Bearer a", "Bearer b"], "X-Trace": "1"},
            {"Authorization": ["[Filtered]"], "X-Trace": "1"},
        ),
    ],
    ids=[
        "equals-in-value",
        "repeated-cookie-headers",
        "whitespace-and-trailing-separator",
        "empty",
        "non-string",
        "set-cookie-attributes",
        "set-cookie-expires",
        "set-cookie-without-attributes",
        "set-cookie-joined",
        "set-cookie-without-value",
        "other-headers",
    ],
)
def test_sanitize_headers(headers, expected):
    sanitize_headers(headers, config=SanitizationConfig())
    assert headers == expected


SECRET = "s3cret"
FORM_URLENCODED = "application/x-www-form-urlencoded"
RENAMED_FIELDS = "application/x-renamed-fields"
SIGNED_TEXT = "application/x-signed-text"
# The first media type of every built-in serializer
BODY_MEDIA_TYPES = sorted(
    {
        serializer: media_type
        for media_type, serializer in reversed(list(REQUESTS_TRANSPORT.get_matching_media_types("*/*")))
    }.values()
)


def render_ndjson(case):
    sanitization = case.operation.schema.config.output.sanitization
    return json.dumps(serialize(case, sanitization=sanitization if sanitization.enabled else None))


RENDERERS = {"curl": Case.as_curl_command, "repr": repr, "ndjson": render_ndjson}
PARAMETER_FORMS = {
    "query-mapping": {"query": {"api_key": SECRET}},
    "query-list-value": {"query": {"api_key": [SECRET, SECRET]}},
    "query-nested": {"query": {"filter": {"api_key": SECRET}}},
    "query-list-of-pairs": {"query": [("page", "1"), ("api_key", SECRET)]},
    "query-tuple-of-pairs": {"query": (("page", "1"), ("api_key", [SECRET]))},
    "query-text": {"query": f"page=1&api%5Fkey={SECRET}"},
    "query-raw": {"query": {RAW_QUERY_STRING_KEY: RawQueryString(f"page=1&api%5Fkey={SECRET}")}},
    "headers": {"headers": {"X-API-Key": SECRET}},
    "cookie-header": {"headers": {"Cookie": f"lang=en; session={SECRET}"}},
    "cookies": {"cookies": {"session": SECRET}},
}
BODY_FORMS = {
    **{f"{media_type}-object": (media_type, {"password": SECRET}) for media_type in BODY_MEDIA_TYPES},
    **{f"{media_type}-array": (media_type, [{"password": SECRET}]) for media_type in BODY_MEDIA_TYPES},
    # A form holds only the names of a nested object
    **{
        f"{media_type}-nested": (media_type, {"user": {"password": SECRET}})
        for media_type in BODY_MEDIA_TYPES
        if media_type != FORM_URLENCODED
    },
    f"{FORM_URLENCODED}-pairs": (FORM_URLENCODED, [("password", SECRET)]),
    RENAMED_FIELDS: (RENAMED_FIELDS, {"value": SECRET}),
    SIGNED_TEXT: (SIGNED_TEXT, {"password": SECRET}),
}
OBJECT_STYLES = [
    ("query", "form", False),
    ("query", "form", True),
    ("query", "deepObject", True),
    ("query", "pipeDelimited", False),
    ("query", "spaceDelimited", False),
    ("header", "simple", False),
    ("header", "simple", True),
    ("path", "simple", False),
    ("path", "label", True),
    ("path", "matrix", True),
    ("cookie", "form", False),
]
# Sent as one text, where field names are not recognized
TEXT_BODY_MEDIA_TYPES = [
    "application/json-seq",
    "application/jsonl",
    "application/octet-stream",
    "application/xml",
    "text/event-stream",
    "text/plain",
    "text/yaml",
]
JOINED_OBJECT_STYLES = [
    "query-form-joined",
    "header-simple-joined",
    "header-simple-exploded",
    "path-simple-joined",
    "path-label-exploded",
    "path-matrix-exploded",
    "cookie-form-joined",
]
KNOWN_LEAKS = {
    "query-nested-curl",
    *(f"{media_type}-{shape}-curl" for media_type in TEXT_BODY_MEDIA_TYPES for shape in ("object", "array", "nested")),
    f"{SIGNED_TEXT}-curl",
    f"{FORM_URLENCODED}-array-curl",
    f"{FORM_URLENCODED}-pairs-curl",
    f"{FORM_URLENCODED}-pairs-repr",
    "multipart/form-data-array-curl",
    "multipart/form-data-nested-curl",
    *(f"{style}-{renderer}" for style in JOINED_OBJECT_STYLES for renderer in RENDERERS),
    "query-pipeDelimited-joined-curl",
    "query-spaceDelimited-joined-curl",
}


def masking_case(*values, name, renderer):
    is_known = f"{name}-{renderer}" in KNOWN_LEAKS
    marks = [pytest.mark.xfail(raises=AssertionError, reason="Not masked yet")] if is_known else []
    return pytest.param(*values, renderer, id=f"{name}-{renderer}", marks=marks)


def assert_masked(case, renderer):
    render = RENDERERS[renderer]
    assert SECRET not in render(case)
    case.operation.schema.config.output.sanitization.update(enabled=False)
    assert SECRET in render(case), "The secret does not reach this output"


@pytest.mark.parametrize(
    ("kwargs", "renderer"),
    [
        masking_case(kwargs, name=name, renderer=renderer)
        for name, kwargs in PARAMETER_FORMS.items()
        for renderer in RENDERERS
    ],
)
def test_sensitive_parameter_is_masked_in_every_form(ctx, kwargs, renderer):
    assert_masked(ctx.openapi.load_operation("GET /items").Case(**kwargs), renderer)


# NDJSON reports store request bodies as they were sent
@pytest.mark.parametrize(
    ("media_type", "body", "renderer"),
    [
        masking_case(media_type, body, name=name, renderer=renderer)
        for name, (media_type, body) in BODY_FORMS.items()
        for renderer in ("curl", "repr")
        if (name, renderer) != (RENAMED_FIELDS, "repr")
    ],
)
def test_sensitive_body_field_is_masked_in_every_form(ctx, media_type, body, renderer):
    @schemathesis.serializer(RENAMED_FIELDS)
    def serialize_renamed_fields(ctx, value):
        return {"password": value["value"]}

    @schemathesis.serializer(SIGNED_TEXT)
    def serialize_signed_text(ctx, value):
        return f"password={value['password']}&signature=1"

    operation = ctx.openapi.load_operation(
        "POST /items", {"requestBody": ctx.openapi.request_body({}, media_type=media_type)}
    )
    assert_masked(operation.Case(body=body, media_type=media_type), renderer)


@pytest.mark.parametrize(
    ("location", "style", "explode", "renderer"),
    [
        masking_case(
            location,
            style,
            explode,
            name=f"{location}-{style}-{'exploded' if explode else 'joined'}",
            renderer=renderer,
        )
        for location, style, explode in OBJECT_STYLES
        for renderer in RENDERERS
    ],
)
def test_sensitive_property_of_generated_parameter_is_masked(ctx, location, style, explode, renderer):
    schema = {
        "type": "object",
        "properties": {"password": {"type": "string", "enum": [SECRET]}},
        "required": ["password"],
        "additionalProperties": False,
    }
    parameter = {**ctx.openapi.parameter(location, "X-Data", schema), "style": style, "explode": explode}
    path = "/items/{X-Data}" if location == "path" else "/items"
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [parameter]})

    @run_given(operation.as_strategy(), max_examples=1, phases=[Phase.generate])
    def check(case):
        assert_masked(case, renderer)

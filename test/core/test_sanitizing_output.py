import json
from urllib.parse import quote, quote_plus, urlencode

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
        (
            "http://127.0.0.1/path?" + quote('{"api_key":"secret","page":1,"user":{"password":"secret"}}'),
            "http://127.0.0.1/path?" + quote('{"api_key":"[Filtered]","page":1,"user":{"password":"[Filtered]"}}'),
        ),
        (
            "http://127.0.0.1/path?" + quote('[{"token":"secret"},2]') + "&page=1",
            "http://127.0.0.1/path?" + quote('[{"token":"[Filtered]"},2]') + "&page=1",
        ),
        (
            "http://127.0.0.1/path?page=1&filter=" + quote_plus('{"q": "a b", "token": "secret"}'),
            "http://127.0.0.1/path?page=1&filter=" + quote('{"q":"a b","token":"[Filtered]"}'),
        ),
        (
            "http://127.0.0.1/path?" + quote_plus('{"q": "a b", "token": "secret"}'),
            "http://127.0.0.1/path?" + quote('{"q":"a b","token":"[Filtered]"}'),
        ),
        (
            "http://127.0.0.1/path?" + quote(r'{"q":"\ud800","token":"secret"}'),
            "http://127.0.0.1/path?%7B%22q%22%3A%22%ED%A0%80%22%2C%22token%22%3A%22%5BFiltered%5D%22%7D",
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
        ("http://127.0.0.1/path?%7B%22q%22:+%22a%20b%22%7D", "http://127.0.0.1/path?%7B%22q%22:+%22a%20b%22%7D"),
        ("http://127.0.0.1/path?%7B%22token%22", "http://127.0.0.1/path?%7B%22token%22"),
        ("http://127.0.0.1/path?f=%7B%22q%22:+1%7D&b=[1", "http://127.0.0.1/path?f=%7B%22q%22:+1%7D&b=[1"),
    ],
    ids=[
        "repeated-keys",
        "bare-flag",
        "invalid-utf8",
        "mixed-space-encoding",
        "sensitive-among-others",
        "bare-sensitive-key",
        "json-without-sensitive-keys",
        "malformed-json",
        "json-values-without-sensitive-keys",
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
        (
            {"X-Filter": '{"api_key": "abc", "page": 1}', "X-List": ['[{"token": "abc"}]', "1"]},
            {"X-Filter": '{"api_key":"[Filtered]","page":1}', "X-List": ['[{"token":"[Filtered]"}]', "1"]},
        ),
        (
            {"X-Filter": {"api_key": "abc", "items": [{"token": "abc"}]}},
            {"X-Filter": {"api_key": "[Filtered]", "items": [{"token": "[Filtered]"}]}},
        ),
        (
            {"Cookie": 'lang=en; a={"token": "abc"}; b=%7B%22token%22:%20%22a+b%22%7D'},
            {"Cookie": 'lang=en; a={"token":"[Filtered]"}; b=%7B%22token%22%3A%22%5BFiltered%5D%22%7D'},
        ),
        (
            {"Set-Cookie": r'filter="{\"token\": \"abc\"\054 \"page\": 1}"; Path=/'},
            {"Set-Cookie": "filter=%7B%22token%22%3A%22%5BFiltered%5D%22%2C%22page%22%3A1%7D; Path=/"},
        ),
        (
            {"X-Filter": '{"page": 1}', "Cookie": "a=%7B%22page%22:%201%7D; b=100%", "Set-Cookie": 'c={"page": 1}'},
            {"X-Filter": '{"page": 1}', "Cookie": "a=%7B%22page%22:%201%7D; b=100%", "Set-Cookie": 'c={"page": 1}'},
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
        "json",
        "typed-object",
        "json-in-cookies",
        "json-in-quoted-set-cookie",
        "json-without-sensitive-keys",
    ],
)
def test_sanitize_headers(headers, expected):
    sanitize_headers(headers, config=SanitizationConfig())
    assert headers == expected


SECRET = "s3cret"
FORM_URLENCODED = "application/x-www-form-urlencoded"
RENAMED_FIELDS = "application/x-renamed-fields"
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
    "query-json": {"query": {"filter": json.dumps({"page": 1, "api_key": SECRET})}},
    "query-list-of-json": {"query": {"filter": [json.dumps({"api_key": SECRET}), "1"]}},
    "query-pairs-with-json": {"query": [("page", "1"), ("filter", json.dumps([{"api_key": SECRET}]))]},
    "query-raw": {"query": {RAW_QUERY_STRING_KEY: RawQueryString(f"page=1&api%5Fkey={SECRET}")}},
    "headers": {"headers": {"X-API-Key": SECRET}},
    "headers-json": {"headers": {"X-Filter": json.dumps({"api_key": SECRET})}},
    "headers-nested": {"headers": {"X-Filter": {"user": {"api_key": SECRET}}}},
    "cookie-header": {"headers": {"Cookie": f"lang=en; session={SECRET}"}},
    "cookies": {"cookies": {"session": SECRET}},
    "cookies-json": {"cookies": {"filter": json.dumps([{"api_key": SECRET}])}},
    "cookies-nested": {"cookies": {"filter": {"user": {"api_key": SECRET}}}},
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
}
# Bodies with field names that the curl command keeps apart from the values
CURL_BODY_FORMS = [
    "application/json-object",
    "application/json-array",
    "application/json-nested",
    f"{FORM_URLENCODED}-object",
    "multipart/form-data-object",
]
QUERY_OBJECT_STYLES = [
    ("form", True, RENDERERS),
    ("deepObject", True, RENDERERS),
    ("pipeDelimited", False, ("repr", "ndjson")),
    ("spaceDelimited", False, ("repr", "ndjson")),
]


def assert_masked(case, renderer):
    render = RENDERERS[renderer]
    assert SECRET not in render(case)
    case.operation.schema.config.output.sanitization.update(enabled=False)
    assert SECRET in render(case), "The secret does not reach this output"


@pytest.mark.parametrize(
    ("kwargs", "renderer"),
    [
        pytest.param(kwargs, renderer, id=f"{name}-{renderer}")
        for name, kwargs in PARAMETER_FORMS.items()
        for renderer in RENDERERS
        if (name, renderer) not in (("query-nested", "curl"), ("headers-nested", "curl"))
    ],
)
def test_sensitive_parameter_is_masked_in_every_form(ctx, kwargs, renderer):
    assert_masked(ctx.openapi.load_operation("GET /items").Case(**kwargs), renderer)


# NDJSON reports store request bodies as they were sent
@pytest.mark.parametrize(
    ("media_type", "body", "renderer"),
    [
        *(pytest.param(*form, "repr", id=f"{name}-repr") for name, form in BODY_FORMS.items()),
        *(pytest.param(*BODY_FORMS[name], "curl", id=f"{name}-curl") for name in CURL_BODY_FORMS),
        pytest.param(RENAMED_FIELDS, {"value": SECRET}, "curl", id=f"{RENAMED_FIELDS}-curl"),
    ],
)
def test_sensitive_body_field_is_masked_in_every_form(ctx, media_type, body, renderer):
    @schemathesis.serializer(RENAMED_FIELDS)
    def serialize_renamed_fields(ctx, value):
        return {"password": value["value"]}

    operation = ctx.openapi.load_operation(
        "POST /items", {"requestBody": ctx.openapi.request_body({}, media_type=media_type)}
    )
    assert_masked(operation.Case(body=body, media_type=media_type), renderer)


@pytest.mark.parametrize(
    ("style", "explode", "renderer"),
    [
        pytest.param(style, explode, renderer, id=f"query-{style}-{'exploded' if explode else 'joined'}-{renderer}")
        for style, explode, renderers in QUERY_OBJECT_STYLES
        for renderer in renderers
    ],
)
def test_sensitive_property_of_generated_parameter_is_masked(ctx, style, explode, renderer):
    schema = {
        "type": "object",
        "properties": {"password": {"type": "string", "enum": [SECRET]}},
        "required": ["password"],
        "additionalProperties": False,
    }
    parameter = {**ctx.openapi.parameter("query", "X-Data", schema), "style": style, "explode": explode}
    operation = ctx.openapi.load_operation("GET /items", {"parameters": [parameter]})

    @run_given(operation.as_strategy(), max_examples=1, phases=[Phase.generate])
    def check(case):
        assert_masked(case, renderer)

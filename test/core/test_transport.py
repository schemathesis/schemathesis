import json
import subprocess
import sys

import httpx
import pytest
import requests
from werkzeug.test import Client

from schemathesis.core.transport import Response, StatusClass, expand_status_code, http_status_class


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (500, [500]),
        ("500", [500]),
        ("50X", list(range(500, 510))),
        ("50x", list(range(500, 510))),
        ("0-", []),
        ("", []),
        ("2XXX", []),
        ("default", []),
    ],
)
def test_expand_status_code(value, expected):
    assert expand_status_code(value) == expected


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (101, StatusClass.OTHER),
        (204, StatusClass.SUCCESS),
        (302, StatusClass.REDIRECT),
        (410, StatusClass.NOT_FOUND),
        (422, StatusClass.CLIENT_ERROR),
        (429, StatusClass.RATE_LIMITED),
        (500, StatusClass.INTERNAL_ERROR),
        (503, StatusClass.SERVER_ERROR),
        (600, StatusClass.OTHER),
    ],
    ids=[
        "informational",
        "success",
        "redirect",
        "gone",
        "client-error",
        "rate-limited",
        "internal",
        "server-error",
        "beyond",
    ],
)
def test_http_status_class(status_code, expected):
    assert http_status_class(status_code) is expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [([("Content-Type", "text/plain; charset=latin-1")], "latin-1"), ([], "utf-8")],
    ids=["declared-charset", "no-charset"],
)
def test_empty_wsgi_response_encoding(headers, expected):
    def app(environ, start_response):
        start_response("204 No Content", headers)
        return []

    response = Response.from_any(Client(app).get("/"))
    assert (response.status_code, response.content, response.encoding) == (204, b"", expected)


def _empty_wsgi_app(environ, start_response):
    start_response("204 No Content", [])
    return []


@pytest.mark.parametrize(
    ("send", "expected"),
    [
        (
            lambda: httpx.Client(transport=httpx.WSGITransport(app=_empty_wsgi_app)).get(
                "http://127.0.0.1/items?q=v&q=w"
            ),
            "http://127.0.0.1/items?q=v&q=w",
        ),
        (lambda: Client(_empty_wsgi_app).get("/items?q=v&q=w"), "http://localhost/items?q=v&q=w"),
    ],
    ids=["httpx", "wsgi"],
)
def test_converted_request_keeps_query_as_sent(send, expected):
    assert Response.from_any(send()).request.url == expected


@pytest.mark.parametrize("client", ["httpx", "httpx2"])
def test_repeated_response_headers_keep_one_value_per_line(response_factory, client):
    raw = getattr(response_factory, client)(
        headers=[("Set-Cookie", "a=1; Path=/"), ("X-Single", "v"), ("Set-Cookie", "b=2; Path=/")], content_type=None
    )
    headers = Response.from_any(raw).headers
    assert (headers["set-cookie"], headers["x-single"]) == (["a=1; Path=/", "b=2; Path=/"], ["v"])


def test_wsgi_response_encoding(response_factory):
    raw = response_factory.wsgi(content="café".encode("latin-1"), content_type="text/plain; charset=latin-1")
    response = Response.from_wsgi(raw)
    assert (response.encoding, response.text) == ("latin-1", "café")


@pytest.mark.parametrize(
    ("content", "charset", "expected"),
    [
        (b"hello world", "bogus-xyz", "hello world"),
        (b"hello world", "undefined", "hello world"),
        (b"hello world", "ab\x00cd", "hello world"),
        (b"\xff\xfe", "utf-8", "��"),
    ],
    ids=["unknown-charset", "undefined-codec", "nul-in-charset", "undecodable-bytes"],
)
def test_text_lossy_never_raises(response_factory, content, charset, expected):
    raw = response_factory.requests(content=content, content_type=f"text/plain; charset={charset}")
    # Derive `encoding` from headers as the requests adapter does for real responses.
    raw.encoding = requests.utils.get_encoding_from_headers(raw.headers)
    response = Response.from_requests(raw, verify=False)
    assert response.encoding == charset
    assert response.text_lossy() == expected


def test_truncated_copy_drops_values_derived_from_full_body(response_factory):
    response = response_factory.core(content=b'{"a": 1}')
    assert (response.json(), response.encoded_body) == ({"a": 1}, "eyJhIjogMX0=")
    truncated = response.truncated(4)
    with pytest.raises(json.JSONDecodeError):
        truncated.json()
    assert truncated.encoded_body == "eyJhIg=="


@pytest.mark.parametrize("client", ["httpx", "httpx2"])
def test_httpx_http_version_without_prefix(response_factory, client):
    assert Response.from_any(getattr(response_factory, client)()).http_version == "1.1"


VALIDATE_WITHOUT_MODULES = """
import sys

_, schema_url, response_kind, *modules = sys.argv
for name in modules:
    sys.modules[name] = None

import schemathesis

case = schemathesis.openapi.from_url(schema_url)["/api/failure"]["GET"].Case()
if response_kind == "httpx2":
    import httpx2

    response = httpx2.get(case.as_transport_kwargs()["url"])
else:
    response = {"status": 500}
try:
    case.validate_response(response, checks=[schemathesis.checks.not_a_server_error])
except Exception as exc:
    print(f"{type(exc).__name__}: {exc}")
"""


@pytest.mark.parametrize(
    ("response", "modules", "expected"),
    [
        ("httpx2", ["httpx"], "FailureGroup: Schemathesis found 1 distinct failure"),
        (
            "unsupported",
            ["httpx", "httpx2"],
            "IncorrectUsage: Unsupported response type: `dict`. Expected one of: `requests.Response`, "
            "`httpx.Response`, `httpx2.Response`, `werkzeug.test.TestResponse` or `schemathesis.Response`.",
        ),
    ],
    ids=["httpx2-response", "unsupported-response"],
)
def test_validate_response_without_optional_clients(ctx, response, modules, expected):
    api = ctx.openapi.apps.failure()
    result = subprocess.run(
        [sys.executable, "-c", VALIDATE_WITHOUT_MODULES, api.schema_url, response, *modules],
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines()[0] == expected, result.stderr

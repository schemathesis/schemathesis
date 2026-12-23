import io
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, RedirectResponse
from flask import Flask, Response, request

import schemathesis
from schemathesis.config import SchemathesisConfig
from schemathesis.core.errors import IncorrectUsage, NoLinksFound, OperationNotFound, SerializationError
from schemathesis.errors import LoaderError
from test.apps.catalog.soap import orders

TYPES_PATH = "/types.xsd"
IMPORTING_WSDL = """<definitions xmlns="http://schemas.xmlsoap.org/wsdl/" xmlns:xs="http://www.w3.org/2001/XMLSchema"
  xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/" xmlns:tns="urn:remote" targetNamespace="urn:remote" name="Remote">
  <types><xs:schema targetNamespace="urn:holder">
    <xs:import namespace="urn:remote" schemaLocation="{location}"/>
  </xs:schema></types>
  <message name="PingIn"><part name="body" element="tns:Ping"/></message>
  <portType name="RemotePort"><operation name="Ping"><input message="tns:PingIn"/></operation></portType>
  <binding name="RemoteBinding" type="tns:RemotePort">
    <soap:binding style="document" transport="http://schemas.xmlsoap.org/soap/http"/>
    <operation name="Ping"><soap:operation soapAction="urn:remote/Ping"/><input><soap:body use="literal"/></input></operation>
  </binding>
  <service name="Remote"><port name="RemotePort" binding="tns:RemoteBinding">
    <soap:address location="{address}"/>
  </port></service>
</definitions>"""
REMOTE_TYPES = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:remote">
  <xs:element name="Ping" type="xs:int"/>
</xs:schema>"""

INCLUDING_SCHEMA = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:remote">
  <xs:include schemaLocation="{location}"/>
</xs:schema>"""
IMPORTING_SCHEMA = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:middle">
  <xs:import namespace="urn:remote" schemaLocation="{location}"/>
</xs:schema>"""
XLINK_TYPES = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xlink="http://www.w3.org/1999/xlink"
  targetNamespace="urn:remote">
  <xs:import namespace="http://www.w3.org/1999/xlink"/>
  <xs:element name="Ping"><xs:complexType><xs:attribute ref="xlink:href"/></xs:complexType></xs:element>
</xs:schema>"""
WSDL_IMPORTING_WSDL = """<definitions xmlns="http://schemas.xmlsoap.org/wsdl/" targetNamespace="urn:main">
  <import namespace="urn:remote" location="{location}"/>
</definitions>"""


def labels(schema):
    return [result.ok().label for result in schema.get_all_operations()]


def load_for_any_host(url, **kwargs):
    # The addresses in these documents are not on the host that serves them.
    schema = schemathesis.soap.from_url(url, **kwargs)
    schema.config.update(base_url="http://127.0.0.1:1/soap")
    return schema


ORDERS_LABELS = ["Orders.CreateOrder", "Orders.GetOrder", "Orders.GetCustomer", "Orders.CancelOrder"]


def test_from_url(ctx):
    server = ctx.soap.serve(orders.orders())
    schema = schemathesis.soap.from_url(server.wsdl_url)
    assert labels(schema) == ORDERS_LABELS
    assert schema.get_base_url() == server.base_url
    assert schema["Orders"]["GetOrder"].path == "/soap"
    assert schema.specification.name == "SOAP"


def test_from_path(tmp_path):
    path = tmp_path / "orders.wsdl"
    path.write_text(orders.orders_wsdl("http://127.0.0.1:1/soap"))
    schema = schemathesis.soap.from_path(path)
    assert labels(schema) == ORDERS_LABELS
    assert schema.declared_base_url == "http://127.0.0.1:1/soap"


def test_from_path_without_a_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        schemathesis.soap.from_path(tmp_path / "orders.wsdl")


def test_from_path_with_a_missing_import(tmp_path):
    path = tmp_path / "main.wsdl"
    path.write_text(WSDL_IMPORTING_WSDL.format(location="service.wsdl"))
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_path(path)
    assert (tmp_path / "service.wsdl").as_uri() in "".join(exc.value.extras)


def test_from_file():
    schema = schemathesis.soap.from_file(io.StringIO(orders.orders_wsdl("http://127.0.0.1:1/soap")))
    assert labels(schema) == ORDERS_LABELS


CHINESE_WSDL = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace("Calculator", "\u8ba1\u7b97").encode("gb2312")
CHINESE_WSDL = b'<?xml version="1.0" encoding="GB2312"?>' + CHINESE_WSDL.partition(b"?>")[2]


def test_wsdl_in_a_multi_byte_encoding(tmp_path, remote_document):
    path = tmp_path / "service.wsdl"
    path.write_bytes(CHINESE_WSDL)
    schemas = [
        schemathesis.soap.from_file(CHINESE_WSDL),
        schemathesis.soap.from_path(path),
        load_for_any_host(remote_document(CHINESE_WSDL)),
    ]
    assert [labels(schema) for schema in schemas] == [["\u8ba1\u7b97.Add"]] * 3


@pytest.mark.parametrize("encoding", [b"unknown", b"hex", b"shift_jis"])
def test_wsdl_that_its_declared_encoding_cannot_read(encoding):
    with pytest.raises(LoaderError, match="valid WSDL"):
        schemathesis.soap.from_file(CHINESE_WSDL.replace(b"GB2312", encoding))


@pytest.mark.parametrize("encoding", ["iso-8859-1", "utf-16"])
@pytest.mark.parametrize("content_type", [str, bytes], ids=["text", "bytes"])
def test_from_file_with_a_declared_encoding(encoding, content_type):
    _, body = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace("Calculator", "Calculator\xe9").split("?>", 1)
    document = f'<?xml version="1.0" encoding="{encoding}"?>{body}'
    schema = schemathesis.soap.from_file(document if content_type is str else document.encode(encoding))
    assert labels(schema) == ["Calculator\xe9.Add"]


def test_from_wsgi():
    app = orders.orders().server
    schema = schemathesis.soap.from_wsgi("/soap?wsdl", app)
    assert labels(schema) == ORDERS_LABELS
    operation = schema["Orders"]["GetCustomer"]
    response = operation.Case(body={"code": "AB123"}).call()
    assert response.status_code == 200
    assert operation.validate_response(response) is None
    with pytest.raises(SerializationError, match="`id` is not a member"):
        operation.Case(body={"id": 7}).call()


def test_from_wsgi_with_a_schema_on_another_host(remote_types):
    location, requests = remote_types
    app = Flask("service")

    @app.route("/service")
    def wsdl():
        document = IMPORTING_WSDL.format(location=location, address="http://localhost/")
        return Response(document, content_type="text/xml")

    assert labels(schemathesis.soap.from_wsgi("/service?wsdl", app)) == ["Remote.Ping"]
    assert [url for url, _ in requests] == [location]


def test_from_asgi_with_a_schema_on_another_host(remote_types):
    location, requests = remote_types
    app = FastAPI()

    @app.get("/service", response_class=PlainTextResponse)
    def wsdl():
        return IMPORTING_WSDL.format(location=location, address="http://testserver/")

    assert labels(schemathesis.soap.from_asgi("/service?wsdl", app)) == ["Remote.Ping"]
    assert [url for url, _ in requests] == [location]


def test_wsdl_documents_that_import_each_other(tmp_path):
    first, second = tmp_path / "first.wsdl", tmp_path / "second.wsdl"
    link = '<import namespace="urn:any" location="{}"/>'
    document = IMPORTING_WSDL.format(location="types.xsd", address="http://127.0.0.1:1/")
    first.write_text(document.replace("  <types>", link.format("second.wsdl") + "<types>"))
    second.write_text(
        f'<definitions xmlns="http://schemas.xmlsoap.org/wsdl/" targetNamespace="urn:any">{link.format("first.wsdl")}'
        "</definitions>"
    )
    (tmp_path / "types.xsd").write_text(REMOTE_TYPES)
    assert labels(schemathesis.soap.from_path(first)) == ["Remote.Ping"]


def test_wsdl_import_without_a_location():
    document = orders.orders_wsdl("http://127.0.0.1:1/soap").replace(
        "<wsdl:types>", '<wsdl:import namespace="urn:policies"/><wsdl:types>'
    )
    assert labels(schemathesis.soap.from_file(document)) == ORDERS_LABELS


def test_state_machine_without_links():
    schema = schemathesis.soap.from_file(orders.calculator_wsdl("http://127.0.0.1:1/soap"))
    with pytest.raises(NoLinksFound, match="No operations pass values to each other"):
        schema.as_state_machine()


def test_services_of_a_schema():
    schema = schemathesis.soap.from_file(orders.orders_wsdl("http://127.0.0.1:1/soap"))
    assert (repr(schema), list(schema)) == ("<SoapSchema>", ["Orders"])


def test_unknown_service():
    schema = schemathesis.soap.from_file(orders.orders_wsdl("http://127.0.0.1:1/soap"))
    with pytest.raises(OperationNotFound, match="Did you mean `Orders`"):
        schema["Order"]


def test_from_asgi():
    app = FastAPI()

    @app.get("/soap", response_class=PlainTextResponse)
    def wsdl():
        return orders.orders_wsdl("http://testserver/soap")

    schema = schemathesis.soap.from_asgi("/soap?wsdl", app)
    assert labels(schema) == ORDERS_LABELS


def test_from_asgi_with_a_config():
    app = FastAPI()

    @app.get("/soap", response_class=PlainTextResponse)
    def wsdl():
        return orders.orders_wsdl("http://testserver/soap")

    config = SchemathesisConfig.from_dict({"output": {"sanitization": {"enabled": False}}})
    schema = schemathesis.soap.from_asgi("/soap?wsdl", app, config=config)
    case = schema["Orders"]["GetOrder"].Case(body={"id": 1}, headers={"Authorization": "Bearer north"})
    assert "Bearer north" in case.as_curl_command()


@pytest.fixture
def remote_types(app_runner):
    # Serves a schema document and records the URL and headers it was asked with.
    app = Flask("types")
    requests = []

    @app.route(TYPES_PATH)
    def types():
        requests.append((request.url, dict(request.headers)))
        return Response(REMOTE_TYPES, content_type="text/xml")

    port = app_runner.run_flask_app(app)
    return f"http://127.0.0.1:{port}{TYPES_PATH}", requests


CREDENTIALS = [
    {"headers": {"X-Token": "secret"}},
    {"auth": ("user", "secret")},
    {"cookies": {"session": "secret"}},
    {"params": {"api_key": "secret"}},
]


@pytest.mark.parametrize("kwargs", CREDENTIALS, ids=["headers", "auth", "cookies", "params"])
def test_imported_schema_is_downloaded_without_credentials_of_another_host(remote_types, app_runner, kwargs):
    location, requests = remote_types
    app = Flask("wsdl")

    @app.route("/service")
    def wsdl():
        return Response(IMPORTING_WSDL.format(location=location, address=request.base_url), content_type="text/xml")

    port = app_runner.run_flask_app(app)
    schema = schemathesis.soap.from_url(f"http://127.0.0.1:{port}/service?wsdl", **kwargs)
    assert labels(schema) == ["Remote.Ping"]
    ((url, headers),) = requests
    assert url == location
    assert headers.keys().isdisjoint({"X-Token", "Authorization", "Cookie"})


def test_imported_schema_on_the_same_host_is_downloaded_with_credentials(app_runner):
    app = Flask("wsdl")
    headers = []

    @app.route("/service")
    def wsdl():
        return Response(
            IMPORTING_WSDL.format(location=f"{request.host_url}types.xsd", address=request.base_url),
            content_type="text/xml",
        )

    @app.route(TYPES_PATH)
    def types():
        headers.append(request.headers.get("Authorization"))
        return Response(REMOTE_TYPES, content_type="text/xml")

    port = app_runner.run_flask_app(app)
    schema = schemathesis.soap.from_url(f"http://127.0.0.1:{port}/service?wsdl", headers={"Authorization": "secret"})
    assert labels(schema) == ["Remote.Ping"]
    assert headers == ["secret"]


@pytest.fixture
def service_documents(app_runner):
    # Serves documents by path and query, or redirects to another URL, and records the requests.
    def serve(documents):
        app = Flask("documents")
        requests = []

        @app.route("/<path:path>")
        def document(path):
            url = request.full_path.removesuffix("?")
            requests.append((url, request.headers))
            if url not in documents:
                return Response(status=404)
            content = documents[url]
            if content.startswith("<"):
                return Response(content, content_type="text/xml")
            return Response(status=302, headers={"Location": content})

        return f"http://127.0.0.1:{app_runner.run_flask_app(app)}", requests

    return serve


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("types.xsd", "/ws/types.xsd"),
        ("/schemas/types.xsd", "/schemas/types.xsd"),
        ("?xsd=1", "/ws/service?xsd=1"),
        ("types?name=a+b&amp;path=%2Fx", "/ws/types?name=a+b&path=%2Fx"),
    ],
    ids=["relative", "absolute-path", "query", "escapes"],
)
def test_schema_locations_are_relative_to_the_wsdl(service_documents, location, expected):
    documents = {
        "/ws/service?wsdl": IMPORTING_WSDL.format(location=location, address="http://127.0.0.1:1/"),
        expected: INCLUDING_SCHEMA.format(location="?part=2"),
        f"{expected.partition('?')[0]}?part=2": REMOTE_TYPES,
    }
    base_url, requests = service_documents(documents)
    assert labels(load_for_any_host(f"{base_url}/ws/service?wsdl")) == ["Remote.Ping"]
    assert [url for url, _ in requests] == list(documents)


def test_locations_are_relative_to_the_redirect_target(service_documents):
    base_url, _ = service_documents(
        {
            "/service?wsdl": "/v2/main?wsdl",
            "/v2/main?wsdl": WSDL_IMPORTING_WSDL.format(location="latest.wsdl"),
            "/v2/latest.wsdl": "/v2/files/service.wsdl",
            "/v2/files/service.wsdl": IMPORTING_WSDL.format(location="types.xsd", address="http://127.0.0.1:1/"),
            "/v2/files/types.xsd": "/v2/schemas/types.xsd",
            "/v2/schemas/types.xsd": INCLUDING_SCHEMA.format(location="ping.xsd"),
            "/v2/schemas/ping.xsd": REMOTE_TYPES,
        }
    )
    assert labels(load_for_any_host(f"{base_url}/service?wsdl")) == ["Remote.Ping"]


def test_wsdl_that_redirects_endlessly(service_documents):
    base_url, _ = service_documents({"/service?wsdl": "/service?wsdl"})
    with pytest.raises(LoaderError, match="redirects"):
        schemathesis.soap.from_url(f"{base_url}/service?wsdl")


@pytest.mark.parametrize("loader", ["from_wsgi", "from_asgi"])
def test_application_that_redirects_to_its_wsdl(loader):
    content = orders.calculator_wsdl("http://127.0.0.1:1/soap")
    if loader == "from_wsgi":
        app = Flask("service")

        @app.route("/service")
        def redirect():
            return Response(status=302, headers={"Location": "/v2/service?wsdl"})

        @app.route("/v2/service")
        def wsdl():
            return Response(content, content_type="text/xml")

        schema = schemathesis.soap.from_wsgi("/service?wsdl", app)
    else:
        app = FastAPI()

        @app.get("/service")
        def redirect():
            return RedirectResponse("/v2/service?wsdl")

        @app.get("/v2/service", response_class=PlainTextResponse)
        def wsdl():
            return content

        schema = schemathesis.soap.from_asgi("/service?wsdl", app)
    assert labels(schema) == ["Calculator.Add"]


@pytest.mark.parametrize("kwargs", CREDENTIALS, ids=["headers", "auth", "cookies", "params"])
def test_credentials_do_not_follow_a_redirect_to_another_host(service_documents, kwargs):
    other_url, requests = service_documents({"/service": orders.calculator_wsdl("http://127.0.0.1:1/soap")})
    redirecting_url, _ = service_documents(
        dict.fromkeys(("/service?wsdl", "/service?wsdl&api_key=secret"), f"{other_url}/service")
    )
    assert labels(load_for_any_host(f"{redirecting_url}/service?wsdl", **kwargs)) == ["Calculator.Add"]
    ((url, headers),) = requests
    assert url == "/service"
    assert {"X-Token", "Authorization", "Cookie"}.isdisjoint(dict(headers))


@pytest.mark.parametrize("host", ["LocalHost", "other@localhost"], ids=["letter-case", "user-name"])
def test_credentials_are_sent_to_the_same_host_written_differently(service_documents, host):
    documents = {"/types.xsd": REMOTE_TYPES}
    base_url, requests = service_documents(documents)
    port = base_url.rpartition(":")[2]
    documents["/service?wsdl"] = IMPORTING_WSDL.format(
        location=f"http://{host}:{port}/types.xsd", address="http://127.0.0.1:1/"
    )
    schema = load_for_any_host(f"http://localhost:{port}/service?wsdl", headers={"X-Token": "secret"})
    assert labels(schema) == ["Remote.Ping"]
    assert [headers.get("X-Token") for _, headers in requests] == ["secret"] * 2


def test_user_name_and_password_of_the_wsdl_url_are_sent_for_its_schemas(service_documents):
    documents = {"/types.xsd": REMOTE_TYPES}
    base_url, requests = service_documents(documents)
    documents["/service?wsdl"] = IMPORTING_WSDL.format(location=f"{base_url}/types.xsd", address="http://127.0.0.1:1/")
    url = base_url.replace("://", "://user:secret@")
    assert labels(load_for_any_host(f"{url}/service?wsdl")) == ["Remote.Ping"]
    assert len({headers["Authorization"] for _, headers in requests}) == 1


@pytest.mark.parametrize("location", ["classpath:types.xsd", "urn:types", "ftp://127.0.0.1/types.xsd", "http://["])
@pytest.mark.parametrize("statement", ["import", "include"])
@pytest.mark.parametrize("is_remote", [True, False], ids=["remote", "local"])
def test_schema_location_that_cannot_be_downloaded(tmp_path, service_documents, location, statement, is_remote):
    wsdl = IMPORTING_WSDL.format(location=location, address="http://127.0.0.1:1/")
    if statement == "include":
        wsdl = wsdl.replace('<xs:import namespace="urn:remote"', "<xs:include").replace("urn:holder", "urn:remote")
    if is_remote:
        base_url, _ = service_documents({"/service?wsdl": wsdl})
        schema = load_for_any_host(f"{base_url}/service?wsdl")
    else:
        path = tmp_path / "service.wsdl"
        path.write_text(wsdl)
        schema = schemathesis.soap.from_path(path)
    (result,) = schema.get_all_operations()
    message = result.err().message
    assert "`Ping` is not declared in the loaded schemas; imported schemas could not be loaded" in message
    assert message.count(location) == 1


@pytest.mark.parametrize("location", ["classpath:service.wsdl", "http://["])
def test_wsdl_location_that_cannot_be_downloaded(tmp_path, location):
    path = tmp_path / "main.wsdl"
    path.write_text(WSDL_IMPORTING_WSDL.format(location=location))
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_path(path)
    assert location in "".join(exc.value.extras)


def test_files_named_by_a_downloaded_wsdl_are_not_read(tmp_path, app_runner):
    types = tmp_path / "types.xsd"
    types.write_text(REMOTE_TYPES)
    app = Flask("wsdl")

    @app.route("/service")
    def wsdl():
        return Response(
            IMPORTING_WSDL.format(location=types.as_uri(), address=request.base_url), content_type="text/xml"
        )

    port = app_runner.run_flask_app(app)
    schema = schemathesis.soap.from_url(f"http://127.0.0.1:{port}/service?wsdl")
    (result,) = schema.get_all_operations()
    message = result.err().message
    assert "`Ping` is not declared in the loaded schemas; imported schemas could not be loaded" in message
    assert types.as_uri() in message


def test_local_wsdl_reads_the_local_files_it_names(tmp_path):
    (tmp_path / "types.xsd").write_text(INCLUDING_SCHEMA.format(location="ping.xsd"))
    (tmp_path / "ping.xsd").write_text(REMOTE_TYPES)
    (tmp_path / "service.wsdl").write_text(IMPORTING_WSDL.format(location="types.xsd", address="http://127.0.0.1:1/"))
    (tmp_path / "main.wsdl").write_text(WSDL_IMPORTING_WSDL.format(location="service.wsdl"))
    schema = schemathesis.soap.from_path(tmp_path / "main.wsdl")
    assert labels(schema) == ["Remote.Ping"]


SCHEMA_IMPORT = '<import namespace="urn:remote" location="types.xsd"/>'


@pytest.mark.parametrize("keep_types", [False, True], ids=["wsdl-import", "wsdl-and-schema-import"])
def test_wsdl_imports_a_schema_file(tmp_path, keep_types):
    (tmp_path / "types.xsd").write_text(INCLUDING_SCHEMA.format(location="ping.xsd"))
    (tmp_path / "ping.xsd").write_text(REMOTE_TYPES)
    wsdl = IMPORTING_WSDL.format(location="types.xsd", address="http://127.0.0.1:1/")
    types = wsdl[wsdl.index("<types>") : wsdl.index("<message")]
    path = tmp_path / "service.wsdl"
    path.write_text(wsdl.replace(types, SCHEMA_IMPORT + types if keep_types else SCHEMA_IMPORT))
    assert labels(schemathesis.soap.from_path(path)) == ["Remote.Ping"]


@pytest.fixture
def remote_document(app_runner):
    # Serves one document and returns its URL.
    def serve(content):
        app = Flask("remote")

        @app.route("/document")
        def document():
            return Response(content, content_type="text/xml")

        return f"http://127.0.0.1:{app_runner.run_flask_app(app)}/document"

    return serve


@pytest.mark.parametrize("remote", [INCLUDING_SCHEMA, IMPORTING_SCHEMA], ids=["include", "import"])
def test_files_named_by_a_downloaded_schema_are_not_read(tmp_path, remote_document, remote):
    types = tmp_path / "types.xsd"
    types.write_text(REMOTE_TYPES)
    location = remote_document(remote.format(location=types.as_uri()))
    wsdl = IMPORTING_WSDL.format(location=location, address="http://127.0.0.1:1/")
    if remote is IMPORTING_SCHEMA:
        wsdl = wsdl.replace('import namespace="urn:remote"', 'import namespace="urn:middle"')
    path = tmp_path / "service.wsdl"
    path.write_text(wsdl)
    (result,) = schemathesis.soap.from_path(path).get_all_operations()
    message = result.err().message
    assert "`Ping` is not declared in the loaded schemas; imported schemas could not be loaded" in message
    assert types.as_uri() in message


def test_schema_files_named_by_a_wsdl_downloaded_for_a_local_one_are_not_read(tmp_path, remote_document):
    types = tmp_path / "types.xsd"
    types.write_text(REMOTE_TYPES)
    remote = remote_document(IMPORTING_WSDL.format(location=types.as_uri(), address="http://127.0.0.1:1/"))
    path = tmp_path / "main.wsdl"
    path.write_text(WSDL_IMPORTING_WSDL.format(location=remote))
    (result,) = schemathesis.soap.from_path(path).get_all_operations()
    assert types.as_uri() in result.err().message


def test_wsdl_files_named_by_a_wsdl_downloaded_for_a_local_one_are_not_read(tmp_path, remote_document):
    secret = tmp_path / "secret.wsdl"
    secret.write_text(orders.orders_wsdl("http://127.0.0.1:1/soap"))
    path = tmp_path / "main.wsdl"
    path.write_text(
        WSDL_IMPORTING_WSDL.format(location=remote_document(WSDL_IMPORTING_WSDL.format(location=secret.as_uri())))
    )
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_path(path)
    assert secret.as_uri() in "".join(exc.value.extras)


@pytest.mark.parametrize("to_url", [Path.as_uri, str], ids=["file-url", "path"])
def test_from_url_does_not_read_local_files(tmp_path, to_url):
    path = tmp_path / "orders.wsdl"
    path.write_text(orders.orders_wsdl("http://127.0.0.1:1/soap"))
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_url(to_url(path))
    assert exc.value.extras == [f"refused to read the local file {path.as_uri()}"]


def test_files_named_by_wsdl_text_are_not_read(tmp_path):
    types = tmp_path / "types.xsd"
    types.write_text(REMOTE_TYPES)
    schema = schemathesis.soap.from_file(IMPORTING_WSDL.format(location=types.as_uri(), address="http://127.0.0.1:1/"))
    (result,) = schema.get_all_operations()
    assert types.as_uri() in result.err().message


# XLink has a well-known schema, so documents import it without saying where it is.
@pytest.mark.parametrize("source", ["url", "text", "path"])
def test_well_known_schema_imported_without_a_location(tmp_path, remote_document, source):
    wsdl = IMPORTING_WSDL.format(location=remote_document(XLINK_TYPES), address="http://127.0.0.1:1/")
    if source == "url":
        schema = schemathesis.soap.from_url(remote_document(wsdl))
    elif source == "text":
        schema = schemathesis.soap.from_file(wsdl)
    else:
        path = tmp_path / "service.wsdl"
        path.write_text(wsdl)
        schema = schemathesis.soap.from_path(path)
    schema.config.update(base_url="http://127.0.0.1:1")
    case = schema["Remote"]["Ping"].Case(body={"@{http://www.w3.org/1999/xlink}href": "/orders"})
    assert b'xmlns:a0="http://www.w3.org/1999/xlink" a0:href="/orders"' in case.as_transport_kwargs()["data"]


def test_unavailable_import_is_named_in_operation_errors(app_runner):
    app = Flask("wsdl")

    @app.route("/service")
    def wsdl():
        return Response(
            IMPORTING_WSDL.format(location=f"{request.host_url}missing.xsd", address=request.base_url),
            content_type="text/xml",
        )

    port = app_runner.run_flask_app(app)
    schema = schemathesis.soap.from_url(f"http://127.0.0.1:{port}/service?wsdl")
    (result,) = schema.get_all_operations()
    assert f"http://127.0.0.1:{port}/missing.xsd" in result.err().message


UNDECLARED_ATTRIBUTE = """<xs:element name="Broken" xmlns:remote="urn:remote"><xs:complexType>
  <xs:attribute ref="remote:missing"/>
</xs:complexType></xs:element></xs:schema>"""
SECOND_IMPORTING_SCHEMA = IMPORTING_SCHEMA.format(location="missing.xsd")


@pytest.mark.parametrize("other_schemas", ["", SECOND_IMPORTING_SCHEMA], ids=["one-schema", "two-schemas"])
def test_unavailable_import_is_named_once(tmp_path, other_schemas):
    path = tmp_path / "service.wsdl"
    path.write_text(
        IMPORTING_WSDL.format(location="missing.xsd", address="http://127.0.0.1:1/").replace(
            "</xs:schema>", UNDECLARED_ATTRIBUTE + other_schemas
        )
    )
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_path(path)
    assert [line.partition(": ")[0] for line in exc.value.extras].count("missing.xsd") == 1


@pytest.mark.parametrize("path", ["/service?wsdl", "/my service?wsdl"], ids=["plain", "with-space"])
def test_unavailable_wsdl(app_runner, path):
    port = app_runner.run_flask_app(Flask("empty"))
    with pytest.raises(LoaderError, match="404"):
        schemathesis.soap.from_url(f"http://127.0.0.1:{port}{path}")


def test_wsdl_is_requested_by_the_given_url(app_runner):
    app = Flask("wsdl")
    queries = []

    @app.route("/my service")
    def wsdl():
        queries.append(request.query_string)
        if len(queries) == 1:
            return Response(status=503)
        return Response(orders.orders_wsdl(f"{request.host_url}soap"), content_type="text/xml")

    port = app_runner.run_flask_app(app)
    schema = schemathesis.soap.from_url(
        f"http://127.0.0.1:{port}/my service?wsdl&tenant=north+west", wait_for_schema=10
    )
    assert labels(schema) == ORDERS_LABELS
    assert queries == [b"wsdl&tenant=north+west"] * 2


def test_wsdl_without_types():
    document = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace("tns:Pair", "xs:int")
    schema = schemathesis.soap.from_file(re.sub("<wsdl:types>.*</wsdl:types>", "", document, flags=re.DOTALL))
    case = schema["Calculator"]["Add"].Case(body={"pair": 1, "scale": 2})
    assert b"<pair>1</pair><scale>2</scale>" in case.as_transport_kwargs()["data"]


def test_operations_of_two_ports_with_the_same_name():
    document = orders.two_port_calculator_wsdl("http://127.0.0.1:1/first", "http://127.0.0.1:1/second")
    calculator = schemathesis.soap.from_file(document)["Calculator"]
    assert {name: (operation.label, operation.path) for name, operation in calculator.items()} == {
        "CalculatorPort.Add": ("Calculator.CalculatorPort.Add", "/first"),
        "SecondPort.Add": ("Calculator.SecondPort.Add", "/second"),
    }


def test_operation_without_an_address():
    document = re.sub(
        "<wsdl:service.*</wsdl:service>", "", orders.calculator_wsdl("http://127.0.0.1:1/"), flags=re.DOTALL
    )
    schema = schemathesis.soap.from_file(document)
    (result,) = schema.get_all_operations()
    assert "Pass the address of the service with `--url`" in result.err().message
    schema.config.update(base_url="http://127.0.0.1:1/soap")
    assert labels(schema) == ["CalculatorBinding.Add"]


def test_base_url_replaces_every_address_when_the_config_has_an_origin():
    document = orders.two_port_calculator_wsdl("http://127.0.0.1:1/first", "http://127.0.0.1:1/second")
    config = schemathesis.Config.from_dict({"origin": "http://127.0.0.1:2"})
    schema = schemathesis.soap.from_file(document, config=config)
    schema.config.update(base_url="http://127.0.0.1:2/soap")
    assert {operation.path for operation in schema["Calculator"].values()} == {"/soap"}


def test_address_that_spells_the_same_host_differently():
    schema = schemathesis.soap.from_file(orders.orders_wsdl("http://LocalHost:80/soap"))
    schema.location = "http://localhost/service?wsdl"
    assert schema.get_base_url() == "http://localhost"


@pytest.mark.parametrize(
    ("address", "location", "expected"),
    [
        ("https://localhost/soap", "http://localhost/service?wsdl", "https://localhost"),
        ("http://localhost/soap", "https://localhost/service?wsdl", "https://localhost"),
        ("https://localhost/soap", "https://localhost/service?wsdl", "https://localhost"),
    ],
    ids=["https-address", "https-wsdl", "both"],
)
def test_https_is_kept(address, location, expected):
    schema = schemathesis.soap.from_file(orders.orders_wsdl(address))
    schema.location = location
    assert schema.get_base_url() == expected


def test_address_with_a_placeholder_port(service_documents):
    base_url, _ = service_documents({"/service?wsdl": orders.calculator_wsdl("http://HOST:PORT/soap")})
    schema = schemathesis.soap.from_url(f"{base_url}/service?wsdl")
    assert schema.declared_base_url is None
    with pytest.raises(IncorrectUsage, match="Pass the address of the service with `--url`"):
        schema.get_base_url()
    schema.config.update(base_url=f"{base_url}/soap")
    assert labels(schema) == ["Calculator.Add"]


def test_address_that_is_not_a_url():
    schema = schemathesis.soap.from_file(orders.calculator_wsdl("http://[HOST]/soap"))
    (result,) = schema.get_all_operations()
    assert "Pass the address of the service with `--url`" in result.err().message


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("http://127.0.0.1:2/other", "http://127.0.0.1:2/other"),
        ("http://127.0.0.1:2/other?tenant=a", "http://127.0.0.1:2/other?tenant=a"),
        ("http://127.0.0.1:2", "http://127.0.0.1:2/soap?v=1"),
        ("http://127.0.0.1:2/", "http://127.0.0.1:2/soap?v=1"),
    ],
    ids=["path", "path-and-query", "host", "slash"],
)
def test_base_url_of_one_request(base_url, expected):
    schema = schemathesis.soap.from_file(orders.calculator_wsdl("http://127.0.0.1:1/soap?v=1"))
    schema.location = "http://127.0.0.1:1/service?wsdl"
    case = schema["Calculator"]["Add"].Case(body={})
    assert case.as_transport_kwargs(base_url=base_url)["url"] == expected


def test_address_on_another_host_needs_an_explicit_url(app_runner):
    app = Flask("wsdl")

    @app.route("/service")
    def wsdl():
        return Response(orders.orders_wsdl("http://production.example/soap"), content_type="text/xml")

    port = app_runner.run_flask_app(app)
    schema = schemathesis.soap.from_url(f"http://127.0.0.1:{port}/service?wsdl")
    with pytest.raises(IncorrectUsage, match="--url http://production.example/soap"):
        schema.get_base_url()


def test_several_addresses_on_another_host_need_an_explicit_origin(app_runner):
    app = Flask("wsdl")

    @app.route("/service")
    def wsdl():
        document = orders.two_port_calculator_wsdl(
            "http://production.example/first", "http://production.example/second"
        )
        return Response(document, content_type="text/xml")

    port = app_runner.run_flask_app(app)
    schema = schemathesis.soap.from_url(f"http://127.0.0.1:{port}/service?wsdl")
    with pytest.raises(IncorrectUsage, match="--origin http://production.example`"):
        schema.get_base_url()


@pytest.mark.parametrize(
    "document",
    ["<html/>", "not xml", '<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"/>'],
    ids=["other-xml", "not-xml", "no-bindings"],
)
def test_invalid_document(document):
    with pytest.raises(LoaderError, match="WSDL"):
        schemathesis.soap.from_file(document)

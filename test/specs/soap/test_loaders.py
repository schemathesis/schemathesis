import io
import re
import subprocess
import sys

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, RedirectResponse
from flask import Flask, Response, request

import schemathesis
import schemathesis.soap
from schemathesis.core.errors import IncorrectUsage, OperationNotFound
from schemathesis.errors import LoaderError
from schemathesis.generation.hypothesis.examples import generate_one
from test.apps.catalog.soap import orders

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
ADDRESS = "http://127.0.0.1:1/soap"


def labels(schema):
    return [result.ok().label for result in schema.get_all_operations()]


def test_from_path(tmp_path):
    path = tmp_path / "orders.wsdl"
    path.write_text(orders.orders_wsdl(ADDRESS))
    schema = schemathesis.soap.from_path(path)
    assert tuple(schema["Orders"]) == orders.ORDERS_OPERATIONS
    assert schema.declared_base_url == ADDRESS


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
    schema = schemathesis.soap.from_file(io.StringIO(orders.orders_wsdl(ADDRESS)))
    assert tuple(schema["Orders"]) == orders.ORDERS_OPERATIONS


CHINESE_WSDL = orders.calculator_wsdl(ADDRESS).replace("Calculator", "\u8ba1\u7b97").encode("gb2312")
CHINESE_WSDL = b'<?xml version="1.0" encoding="GB2312"?>' + CHINESE_WSDL.partition(b"?>")[2]


def test_wsdl_in_a_multi_byte_encoding(tmp_path):
    path = tmp_path / "service.wsdl"
    path.write_bytes(CHINESE_WSDL)
    schemas = [schemathesis.soap.from_file(CHINESE_WSDL), schemathesis.soap.from_path(path)]
    assert [labels(schema) for schema in schemas] == [["\u8ba1\u7b97.Add"]] * 2


@pytest.mark.parametrize("encoding", [b"unknown", b"undefined", b"hex", b"shift_jis"])
def test_wsdl_that_its_declared_encoding_cannot_read(encoding):
    with pytest.raises(LoaderError, match="valid WSDL"):
        schemathesis.soap.from_file(CHINESE_WSDL.replace(b"GB2312", encoding))


@pytest.mark.parametrize("encoding", ["iso-8859-1", "utf-16"])
@pytest.mark.parametrize("content_type", [str, bytes], ids=["text", "bytes"])
def test_from_file_with_a_declared_encoding(encoding, content_type):
    _, body = orders.calculator_wsdl(ADDRESS).replace("Calculator", "Calculator\xe9").split("?>", 1)
    document = f'<?xml version="1.0" encoding="{encoding}"?>{body}'
    schema = schemathesis.soap.from_file(document if content_type is str else document.encode(encoding))
    assert labels(schema) == ["Calculator\xe9.Add"]


@pytest.mark.parametrize(
    "document",
    [
        "<html/>",
        "not xml",
        '<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"/>',
        b'<?xml version="1.0"\xa0 encoding="latin-1"?><definitions xmlns="http://schemas.xmlsoap.org/wsdl/"/>',
    ],
    ids=["other-xml", "not-xml", "no-bindings", "damaged-declaration"],
)
def test_invalid_document(document):
    with pytest.raises(LoaderError, match="WSDL"):
        schemathesis.soap.from_file(document)


def test_schema_types_that_cannot_be_read():
    # Such types are valid, but the schema library fails on them.
    types = """<xs:complexType name="Mixed" mixed="true"><xs:sequence>
      <xs:element name="note" type="xs:string" minOccurs="0"/></xs:sequence></xs:complexType>
    <xs:complexType name="Text"><xs:simpleContent><xs:restriction base="tns:Mixed">
      <xs:simpleType><xs:restriction base="xs:string"/></xs:simpleType></xs:restriction></xs:simpleContent></xs:complexType>"""
    document = orders.calculator_wsdl(ADDRESS).replace("</xs:schema>", f"{types}</xs:schema>")
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_file(document)
    assert exc.value.extras == ["The `xmlschema` library cannot read the schemas"]


@pytest.mark.parametrize(
    ("types", "expected"),
    [
        (
            '<xs:element name="Size" type="xs:int"/><xs:element name="Size" type="xs:int"/>',
            "duplicated value 'Size' for key `xs:element`:",
        ),
        (
            '<xs:simpleType name="Sold"><xs:restriction base="xs:date"><xs:minInclusive value="2020-01-01"/>'
            '</xs:restriction></xs:simpleType><xs:simpleType name="Early"><xs:restriction base="tns:Sold">'
            '<xs:minInclusive value="2019-01-01"/></xs:restriction></xs:simpleType>',
            "invalid restriction: value has to be greater or equal than 2020-01-01:",
        ),
        (
            '<xs:element name="Size" type="xs:int"/><xs:element name="Day" substitutionGroup="tns:Size" type="xs:date"/>',
            "element `tns:Day` type is not of the same or a derivation of the head element `tns:Size` type:",
        ),
        (
            '<xs:element name="Size"><xs:complexType/><xs:key name="id"><xs:selector xpath="!!"/>'
            '<xs:field xpath="@id"/></xs:key></xs:element>',
            "invalid XPath expression for a key:",
        ),
        (
            '<xs:simpleType name="Size"><xs:restriction base="xs:int"><xs:minInclusive value="big"/></xs:restriction></xs:simpleType>',
            "invalid restriction: invalid value 'big':",
        ),
        (
            '<xs:simpleType name="Sold"><xs:restriction base="xs:gYear"><xs:minInclusive value="new"/></xs:restriction></xs:simpleType>',
            "invalid restriction: invalid value 'new':",
        ),
        (
            '<xs:simpleType name="Kind"><xs:restriction base="xs:QName"><xs:enumeration value="a b"/></xs:restriction></xs:simpleType>',
            "failed validating 'a b':",
        ),
        (
            '<xs:element name="Size" type="tns:Unknown"><xs:annotation><xs:documentation>Date(2020, 13, 45) or '
            "Duration(months=99999999999999999999)</xs:documentation></xs:annotation></xs:element>",
            "unknown type 'tns:Unknown':",
        ),
    ],
    ids=["same-name", "date-limit", "substitution", "key", "number", "year", "qualified-name", "documentation"],
)
def test_schema_mistakes_are_described_in_plain_words(types, expected):
    document = orders.calculator_wsdl(ADDRESS).replace("</xs:schema>", f"{types}</xs:schema>")
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_file(document)
    assert exc.value.extras[0] == expected


def test_malformed_pattern_is_named_as_the_document_has_it():
    types = r"""<xs:simpleType name="Code"><xs:restriction base="xs:string">
      <xs:pattern value="\w("/></xs:restriction></xs:simpleType>"""
    document = orders.calculator_wsdl(ADDRESS).replace("</xs:schema>", f"{types}</xs:schema>")
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_file(document)
    assert r'value="\w("' in "".join(exc.value.extras)


HTTP_TRANSPORT = 'transport="http://schemas.xmlsoap.org/soap/http"'
JMS_TRANSPORT = 'transport="http://www.w3.org/2010/soapjms/"'


def test_wsdl_without_http_bindings_is_refused():
    document = orders.calculator_wsdl("jms:queue:calculator").replace(HTTP_TRANSPORT, JMS_TRANSPORT)
    with pytest.raises(LoaderError, match="no SOAP 1.1 or SOAP 1.2 binding over HTTP"):
        schemathesis.soap.from_file(document)


def test_entity_declarations_are_refused(tmp_path, service_documents):
    entity = '<!DOCTYPE d [<!ENTITY e "x">]>'
    document = orders.calculator_wsdl(ADDRESS)
    path = tmp_path / "service.wsdl"
    path.write_text(document.replace("?>", f"?>{entity}", 1))
    for load, source in ((schemathesis.soap.from_path, path), (schemathesis.soap.from_file, path.read_text())):
        with pytest.raises(LoaderError) as exc:
            load(source)
        assert "forbidden" in "".join(exc.value.extras)
    base_url, _ = service_documents({"/types.xsd": entity + REMOTE_TYPES})
    location = f"{base_url}/types.xsd"
    schema = schemathesis.soap.from_file(IMPORTING_WSDL.format(location=location, address=ADDRESS))
    (result,) = schema.get_all_operations()
    assert "forbidden" in result.err().message


def test_services_of_a_schema():
    schema = schemathesis.soap.from_file(orders.orders_wsdl(ADDRESS))
    assert (repr(schema), schema.title, schema.specification.name) == ("<SoapSchema>", "Orders", "SOAP")
    assert list(schema) == ["Orders"]


def test_unknown_service():
    schema = schemathesis.soap.from_file(orders.orders_wsdl(ADDRESS))
    with pytest.raises(OperationNotFound, match="Did you mean `Orders`"):
        schema["Order"]


def test_wsdl_documents_that_import_each_other(tmp_path):
    first, second = tmp_path / "first.wsdl", tmp_path / "second.wsdl"
    link = '<import namespace="urn:any" location="{}"/>'
    document = IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS)
    first.write_text(document.replace("  <types>", link.format("second.wsdl") + "<types>"))
    second.write_text(
        f'<definitions xmlns="http://schemas.xmlsoap.org/wsdl/" targetNamespace="urn:any">{link.format("first.wsdl")}'
        "</definitions>"
    )
    (tmp_path / "types.xsd").write_text(REMOTE_TYPES)
    assert labels(schemathesis.soap.from_path(first)) == ["Remote.Ping"]


def test_wsdl_import_without_a_location():
    document = orders.orders_wsdl(ADDRESS).replace(
        "<wsdl:types>", '<wsdl:import namespace="urn:policies"/><wsdl:types>'
    )
    assert tuple(schemathesis.soap.from_file(document)["Orders"]) == orders.ORDERS_OPERATIONS


def test_local_wsdl_reads_the_local_files_it_names(tmp_path):
    (tmp_path / "types.xsd").write_text(INCLUDING_SCHEMA.format(location="ping.xsd"))
    (tmp_path / "ping.xsd").write_text(REMOTE_TYPES)
    (tmp_path / "service.wsdl").write_text(IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS))
    (tmp_path / "main.wsdl").write_text(WSDL_IMPORTING_WSDL.format(location="service.wsdl"))
    schema = schemathesis.soap.from_path(tmp_path / "main.wsdl")
    assert labels(schema) == ["Remote.Ping"]


SCHEMA_IMPORT = '<import namespace="urn:remote" location="types.xsd"/>'


@pytest.mark.parametrize("keep_types", [False, True], ids=["wsdl-import", "wsdl-and-schema-import"])
def test_wsdl_imports_a_schema_file(tmp_path, keep_types):
    (tmp_path / "types.xsd").write_text(INCLUDING_SCHEMA.format(location="ping.xsd"))
    (tmp_path / "ping.xsd").write_text(REMOTE_TYPES)
    wsdl = IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS)
    types = wsdl[wsdl.index("<types>") : wsdl.index("<message")]
    path = tmp_path / "service.wsdl"
    path.write_text(wsdl.replace(types, SCHEMA_IMPORT + types if keep_types else SCHEMA_IMPORT))
    assert labels(schemathesis.soap.from_path(path)) == ["Remote.Ping"]


@pytest.mark.parametrize("location", [' schemaLocation="types.xsd"', ""], ids=["location", "no-location"])
def test_schema_that_imports_its_own_namespace(tmp_path, location):
    (tmp_path / "types.xsd").write_text(REMOTE_TYPES)
    declaration = '<xs:element name="Ping" type="xs:int"/>' if not location else ""
    schema = (
        '<xs:schema targetNamespace="urn:remote">'
        f'<xs:import namespace="urn:remote"{location}/>{declaration}</xs:schema>'
    )
    wsdl = IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS)
    types = wsdl[wsdl.index("<xs:schema") : wsdl.index("</types>")]
    path = tmp_path / "service.wsdl"
    path.write_text(wsdl.replace(types, schema))
    assert labels(schemathesis.soap.from_path(path)) == ["Remote.Ping"]


@pytest.mark.parametrize(
    ("target", "imported"),
    [("urn:holder", " urn:remote "), ("urn:remote", " urn:remote "), (" urn:remote ", "urn:remote")],
    ids=["other-namespace", "own-namespace", "own-namespace-in-the-schema"],
)
def test_whitespace_around_namespaces_of_schemas_is_ignored(tmp_path, target, imported):
    (tmp_path / "types.xsd").write_text(REMOTE_TYPES)
    document = (
        IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS)
        .replace('targetNamespace="urn:holder"', f'targetNamespace="{target}"')
        .replace('<xs:import namespace="urn:remote"', f'<xs:import namespace="{imported}"')
    )
    path = tmp_path / "service.wsdl"
    path.write_text(document)
    assert labels(schemathesis.soap.from_path(path)) == ["Remote.Ping"]


def importing_schemas_of(location):
    schema = f'<types>{IMPORTING_SCHEMA.format(location=location)}</types><import namespace="urn:remote"'
    return WSDL_IMPORTING_WSDL.format(location=location).replace('<import namespace="urn:remote"', schema)


def test_schema_that_imports_a_wsdl(tmp_path):
    (tmp_path / "types.xsd").write_text(REMOTE_TYPES)
    (tmp_path / "service.wsdl").write_text(IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS))
    (tmp_path / "main.wsdl").write_text(importing_schemas_of("service.wsdl"))
    assert labels(schemathesis.soap.from_path(tmp_path / "main.wsdl")) == ["Remote.Ping"]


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


def load_for_any_host(url, **kwargs):
    # The addresses in these documents are not on the host that serves them.
    schema = schemathesis.soap.from_url(url, **kwargs)
    schema.config.update(base_url=ADDRESS)
    return schema


def test_from_url(service_documents):
    documents = {}
    base_url, _ = service_documents(documents)
    documents["/service?wsdl"] = orders.orders_wsdl(f"{base_url}/soap")
    schema = schemathesis.soap.from_url(f"{base_url}/service?wsdl")
    assert tuple(schema["Orders"]) == orders.ORDERS_OPERATIONS
    assert schema.get_base_url() == base_url
    assert schema["Orders"]["GetOrder"].path == "/soap"


def test_downloaded_schemas_that_import_wsdl_documents(service_documents):
    # The second document is behind a redirect, and its schema imports the first one.
    base_url, _ = service_documents(
        {
            "/main.wsdl": importing_schemas_of("service"),
            "/service": "/v1/service.wsdl",
            "/v1/service.wsdl": IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS).replace(
                "</xs:schema>", '<xs:import namespace="urn:middle" schemaLocation="../main.wsdl"/></xs:schema>'
            ),
            "/v1/types.xsd": REMOTE_TYPES,
        }
    )
    assert labels(load_for_any_host(f"{base_url}/main.wsdl")) == ["Remote.Ping"]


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
    assert tuple(schema["Orders"]) == orders.ORDERS_OPERATIONS
    assert queries == [b"wsdl&tenant=north+west"] * 2


@pytest.mark.parametrize("path", ["/service?wsdl", "/my service?wsdl"], ids=["plain", "with-space"])
def test_unavailable_wsdl(service_documents, path):
    base_url, _ = service_documents({})
    with pytest.raises(LoaderError, match="404"):
        schemathesis.soap.from_url(f"{base_url}{path}")


def test_from_url_does_not_read_local_files(tmp_path):
    path = tmp_path / "orders.wsdl"
    path.write_text(orders.orders_wsdl(ADDRESS))
    with pytest.raises(LoaderError):
        schemathesis.soap.from_url(path.as_uri())


# Serve text by path, or redirect to another path.
def wsgi_application(documents):
    app = Flask("service")

    @app.route("/<path:path>")
    def document(path):
        content = documents[f"/{path}"]
        if content.startswith("<"):
            return Response(content, content_type="text/xml")
        return Response(status=302, headers={"Location": content})

    return app


def asgi_application(documents):
    app = FastAPI()

    @app.get("/{path:path}", response_class=PlainTextResponse)
    def document(path: str):
        content = documents[f"/{path}"]
        return content if content.startswith("<") else RedirectResponse(content)

    return app


IN_PROCESS = pytest.mark.parametrize(
    ("load", "application"),
    [(schemathesis.soap.from_wsgi, wsgi_application), (schemathesis.soap.from_asgi, asgi_application)],
    ids=["wsgi", "asgi"],
)


@IN_PROCESS
def test_from_an_application(load, application):
    app = application(
        {
            "/service": "/v2/service?wsdl",
            "/v2/service": IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS),
            "/v2/types.xsd": REMOTE_TYPES,
        }
    )
    config = schemathesis.Config.from_dict({"output": {"sanitization": {"enabled": False}}})
    for path in ("/service?wsdl", "service?wsdl"):
        schema = load(path, app, config=config)
        assert not schema.config.output.sanitization.enabled
        assert labels(schema) == ["Remote.Ping"]
        assert (schema.app, schema.get_base_url()) == (app, "")


@IN_PROCESS
def test_application_with_a_schema_on_another_host(service_documents, load, application):
    base_url, requests = service_documents({"/types.xsd": REMOTE_TYPES})
    wsdl = IMPORTING_WSDL.format(location=f"{base_url}/types.xsd", address=ADDRESS)
    schema = load("/service?wsdl", application({"/service": wsdl}), headers={"X-Token": "secret"})
    assert labels(schema) == ["Remote.Ping"]
    ((_, headers),) = requests
    assert "X-Token" not in headers


CREDENTIALS = pytest.mark.parametrize(
    "kwargs",
    [
        {"headers": {"X-Token": "secret"}},
        {"auth": ("user", "secret")},
        {"cookies": {"session": "secret"}},
        {"params": {"api_key": "secret"}},
    ],
    ids=["headers", "auth", "cookies", "params"],
)


@CREDENTIALS
@pytest.mark.parametrize("is_redirect", [True, False], ids=["redirect", "import"])
def test_credentials_are_not_sent_to_another_host(service_documents, kwargs, is_redirect):
    other_url, requests = service_documents({"/service": orders.calculator_wsdl(ADDRESS), "/types.xsd": REMOTE_TYPES})
    if is_redirect:
        path, document = "/service", f"{other_url}/service"
    else:
        path, document = "/types.xsd", IMPORTING_WSDL.format(location=f"{other_url}/types.xsd", address=ADDRESS)
    base_url, _ = service_documents(dict.fromkeys(("/service?wsdl", "/service?wsdl&api_key=secret"), document))
    assert len(labels(load_for_any_host(f"{base_url}/service?wsdl", **kwargs))) == 1
    ((url, headers),) = requests
    assert url == path
    assert {"X-Token", "Authorization", "Cookie"}.isdisjoint(dict(headers))


@pytest.mark.parametrize(
    "host", ["localhost", "LocalHost", "other@localhost"], ids=["same", "letter-case", "user-name"]
)
def test_credentials_are_sent_to_the_host_of_the_wsdl(service_documents, host):
    documents = {"/types.xsd": REMOTE_TYPES}
    base_url, requests = service_documents(documents)
    port = base_url.rpartition(":")[2]
    documents["/service?wsdl"] = IMPORTING_WSDL.format(location=f"http://{host}:{port}/types.xsd", address=ADDRESS)
    schema = load_for_any_host(f"http://localhost:{port}/service?wsdl", headers={"X-Token": "secret"})
    assert labels(schema) == ["Remote.Ping"]
    assert [headers.get("X-Token") for _, headers in requests] == ["secret"] * 2


def test_configured_headers_are_sent_for_the_wsdl(service_documents):
    base_url, requests = service_documents({"/service": orders.calculator_wsdl(ADDRESS)})
    config = schemathesis.Config.from_dict({"headers": {"X-Token": "secret"}})
    assert labels(load_for_any_host(f"{base_url}/service", config=config)) == ["Calculator.Add"]
    assert [headers.get("X-Token") for _, headers in requests] == ["secret"]


def test_user_name_and_password_of_the_wsdl_url_are_sent_for_its_schemas(service_documents):
    documents = {"/types.xsd": REMOTE_TYPES}
    base_url, requests = service_documents(documents)
    documents["/service?wsdl"] = IMPORTING_WSDL.format(location=f"{base_url}/types.xsd", address=ADDRESS)
    url = base_url.replace("://", "://user:secret@")
    assert labels(load_for_any_host(f"{url}/service?wsdl")) == ["Remote.Ping"]
    assert len({headers["Authorization"] for _, headers in requests}) == 1


def test_password_of_the_wsdl_url_is_not_in_error_messages(service_documents):
    base_url, _ = service_documents({"/service": IMPORTING_WSDL.format(location="missing.xsd", address=ADDRESS)})
    url = base_url.replace("://", "://user:secret@")
    schema = load_for_any_host(f"{url}/service")
    (result,) = schema.get_all_operations()
    assert f"{base_url}/missing.xsd" in result.err().message
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_url(f"{url}/other")
    assert "secret" not in f"{result.err().message} {schema.location} {exc.value.url}"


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
        "/ws/service?wsdl": IMPORTING_WSDL.format(location=location, address=ADDRESS),
        expected: INCLUDING_SCHEMA.format(location="?part=2"),
        f"{expected.partition('?')[0]}?part=2": REMOTE_TYPES,
    }
    base_url, requests = service_documents(documents)
    assert labels(load_for_any_host(f"{base_url}/ws/service?wsdl")) == ["Remote.Ping"]
    assert [url for url, _ in requests] == list(documents)


def test_wsdl_that_redirects_endlessly(service_documents):
    base_url, _ = service_documents({"/service?wsdl": "/service?wsdl"})
    with pytest.raises(LoaderError, match="redirects"):
        schemathesis.soap.from_url(f"{base_url}/service?wsdl")


def test_files_named_by_a_downloaded_wsdl_are_not_read(tmp_path, service_documents):
    types = tmp_path / "types.xsd"
    types.write_text(REMOTE_TYPES)
    base_url, _ = service_documents({"/service": IMPORTING_WSDL.format(location=types.as_uri(), address=ADDRESS)})
    (result,) = load_for_any_host(f"{base_url}/service").get_all_operations()
    message = result.err().message
    assert "`Ping` is not declared in the loaded schemas; imported schemas could not be loaded" in message
    assert types.as_uri() in message


def test_locations_are_relative_to_the_redirect_target(tmp_path, service_documents):
    base_url, _ = service_documents(
        {
            "/service?wsdl": "/v2/main?wsdl",
            "/v2/main?wsdl": WSDL_IMPORTING_WSDL.format(location="latest.wsdl"),
            "/v2/latest.wsdl": "/v2/files/service.wsdl",
            "/v2/files/service.wsdl": IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS),
            "/v2/files/types.xsd": "/v2/schemas/types.xsd",
            "/v2/schemas/types.xsd": INCLUDING_SCHEMA.format(location="ping.xsd"),
            "/v2/schemas/ping.xsd": REMOTE_TYPES,
        }
    )
    path = tmp_path / "main.wsdl"
    path.write_text(WSDL_IMPORTING_WSDL.format(location=f"{base_url}/service?wsdl"))
    for schema in (load_for_any_host(f"{base_url}/service?wsdl"), schemathesis.soap.from_path(path)):
        assert labels(schema) == ["Remote.Ping"]


def test_imported_documents_are_requested_without_the_configured_credentials(service_documents):
    base_url, requests = service_documents({"/types.xsd": REMOTE_TYPES})
    config = schemathesis.Config.from_dict(
        {"headers": {"X-Token": "secret"}, "auth": {"basic": {"username": "user", "password": "secret"}}}
    )
    document = IMPORTING_WSDL.format(location=f"{base_url}/types.xsd", address=ADDRESS)
    assert labels(schemathesis.soap.from_file(document, config=config)) == ["Remote.Ping"]
    ((_, headers),) = requests
    assert {"X-Token", "Authorization"}.isdisjoint(dict(headers))


@pytest.mark.parametrize("location", ["classpath:types.xsd", "urn:types", "ftp://127.0.0.1/types.xsd", "http://["])
@pytest.mark.parametrize("statement", ["import", "include"])
def test_schema_location_that_cannot_be_downloaded(tmp_path, location, statement):
    wsdl = IMPORTING_WSDL.format(location=location, address=ADDRESS)
    if statement == "include":
        wsdl = wsdl.replace('<xs:import namespace="urn:remote"', "<xs:include").replace("urn:holder", "urn:remote")
    path = tmp_path / "service.wsdl"
    path.write_text(wsdl)
    (result,) = schemathesis.soap.from_path(path).get_all_operations()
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


@pytest.mark.parametrize("remote", [INCLUDING_SCHEMA, IMPORTING_SCHEMA], ids=["include", "import"])
def test_files_named_by_a_downloaded_schema_are_not_read(tmp_path, service_documents, remote):
    types = tmp_path / "types.xsd"
    types.write_text(REMOTE_TYPES)
    base_url, _ = service_documents({"/types.xsd": remote.format(location=types.as_uri())})
    wsdl = IMPORTING_WSDL.format(location=f"{base_url}/types.xsd", address=ADDRESS)
    if remote is IMPORTING_SCHEMA:
        wsdl = wsdl.replace('import namespace="urn:remote"', 'import namespace="urn:middle"')
    path = tmp_path / "service.wsdl"
    path.write_text(wsdl)
    (result,) = schemathesis.soap.from_path(path).get_all_operations()
    message = result.err().message
    assert "`Ping` is not declared in the loaded schemas; imported schemas could not be loaded" in message
    assert types.as_uri() in message


def test_schema_files_named_by_a_wsdl_downloaded_for_a_local_one_are_not_read(tmp_path, service_documents):
    types = tmp_path / "types.xsd"
    types.write_text(REMOTE_TYPES)
    base_url, _ = service_documents({"/service": IMPORTING_WSDL.format(location=types.as_uri(), address=ADDRESS)})
    path = tmp_path / "main.wsdl"
    path.write_text(WSDL_IMPORTING_WSDL.format(location=f"{base_url}/service"))
    (result,) = schemathesis.soap.from_path(path).get_all_operations()
    assert types.as_uri() in result.err().message


def test_wsdl_files_named_by_a_wsdl_downloaded_for_a_local_one_are_not_read(tmp_path, service_documents):
    secret = tmp_path / "secret.wsdl"
    secret.write_text(orders.orders_wsdl(ADDRESS))
    base_url, _ = service_documents({"/service": WSDL_IMPORTING_WSDL.format(location=secret.as_uri())})
    path = tmp_path / "main.wsdl"
    path.write_text(WSDL_IMPORTING_WSDL.format(location=f"{base_url}/service"))
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_path(path)
    assert secret.as_uri() in "".join(exc.value.extras)


def test_files_named_by_wsdl_text_are_not_read(tmp_path):
    types = tmp_path / "types.xsd"
    types.write_text(REMOTE_TYPES)
    schema = schemathesis.soap.from_file(IMPORTING_WSDL.format(location=types.as_uri(), address=ADDRESS))
    (result,) = schema.get_all_operations()
    assert types.as_uri() in result.err().message


TYPES_WITH_TWO_WILDCARDS = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns="urn:remote"
  targetNamespace="urn:remote">
  <xs:complexType name="Request"><xs:sequence>
    <xs:any processContents="lax" minOccurs="0" maxOccurs="unbounded"/>
  </xs:sequence></xs:complexType>
  <xs:element name="Ping"><xs:complexType><xs:complexContent><xs:extension base="Request"><xs:sequence>
    <xs:any processContents="lax" minOccurs="0" maxOccurs="unbounded"/>
  </xs:sequence></xs:extension></xs:complexContent></xs:complexType></xs:element>
</xs:schema>"""
TYPES_WITH_AN_ELEMENT_AND_ITS_SUBSTITUTE = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns="urn:remote"
  targetNamespace="urn:remote">
  <xs:element name="Transition" type="xs:string"/>
  <xs:element name="DateTransition" type="xs:string" substitutionGroup="Transition"/>
  <xs:element name="Ping"><xs:complexType><xs:sequence>
    <xs:element ref="DateTransition" minOccurs="0" maxOccurs="unbounded"/>
    <xs:element ref="Transition" minOccurs="0" maxOccurs="unbounded"/>
  </xs:sequence></xs:complexType></xs:element>
</xs:schema>"""


@pytest.mark.parametrize(
    "types",
    [TYPES_WITH_TWO_WILDCARDS, TYPES_WITH_AN_ELEMENT_AND_ITS_SUBSTITUTE],
    ids=["two-wildcards", "element-and-its-substitute"],
)
def test_ambiguous_content_is_accepted(tmp_path, types):
    # XML Schema forbids it, but widely used services publish such types.
    (tmp_path / "types.xsd").write_text(types)
    path = tmp_path / "service.wsdl"
    path.write_text(IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS))
    assert labels(schemathesis.soap.from_path(path)) == ["Remote.Ping"]


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ('<xs:element name="Pong" type="Missing"/>', "unknown type 'Missing'"),
        ('<xs:element name="Pong" minimum="1"/>', "attribute 'minimum' not allowed"),
    ],
    ids=["unknown-type", "unknown-attribute"],
)
def test_ambiguous_content_does_not_hide_other_schema_errors(tmp_path, declaration, message):
    types = TYPES_WITH_TWO_WILDCARDS.replace("</xs:schema>", f"{declaration}</xs:schema>")
    (tmp_path / "types.xsd").write_text(types)
    path = tmp_path / "service.wsdl"
    path.write_text(IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS))
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_path(path)
    assert message in "".join(exc.value.extras)


def test_schemas_with_ambiguous_content_are_downloaded_once(service_documents):
    documents = {"/service?wsdl": IMPORTING_WSDL.format(location="types.xsd", address=ADDRESS)}
    documents["/types.xsd"] = TYPES_WITH_TWO_WILDCARDS
    base_url, requests = service_documents(documents)
    assert labels(load_for_any_host(f"{base_url}/service?wsdl")) == ["Remote.Ping"]
    assert [url for url, _ in requests] == list(documents)


# XLink has a well-known schema, so documents import it without saying where it is.
@pytest.mark.parametrize("is_file", [True, False], ids=["path", "text"])
def test_well_known_schema_imported_without_a_location(tmp_path, service_documents, is_file):
    base_url, _ = service_documents({"/types.xsd": XLINK_TYPES})
    wsdl = IMPORTING_WSDL.format(location=f"{base_url}/types.xsd", address=ADDRESS)
    path = tmp_path / "service.wsdl"
    path.write_text(wsdl)
    schema = schemathesis.soap.from_path(path) if is_file else schemathesis.soap.from_file(wsdl)
    assert labels(schema) == ["Remote.Ping"]


def test_unavailable_import_is_named_in_operation_errors(service_documents):
    base_url, _ = service_documents({})
    location = f"{base_url}/missing.xsd"
    schema = schemathesis.soap.from_file(IMPORTING_WSDL.format(location=location, address=ADDRESS))
    (result,) = schema.get_all_operations()
    assert location in result.err().message


UNDECLARED_ATTRIBUTE = """<xs:element name="Broken" xmlns:remote="urn:remote"><xs:complexType>
  <xs:attribute ref="remote:missing"/>
</xs:complexType></xs:element></xs:schema>"""
SECOND_IMPORTING_SCHEMA = IMPORTING_SCHEMA.format(location="missing.xsd")


@pytest.mark.parametrize("other_schemas", ["", SECOND_IMPORTING_SCHEMA], ids=["one-schema", "two-schemas"])
def test_unavailable_import_is_named_once(tmp_path, other_schemas):
    path = tmp_path / "service.wsdl"
    path.write_text(
        IMPORTING_WSDL.format(location="missing.xsd", address=ADDRESS).replace(
            "</xs:schema>", UNDECLARED_ATTRIBUTE + other_schemas
        )
    )
    with pytest.raises(LoaderError) as exc:
        schemathesis.soap.from_path(path)
    assert [line.partition(": ")[0] for line in exc.value.extras].count("missing.xsd") == 1


def test_wsdl_without_types():
    document = orders.calculator_wsdl(ADDRESS).replace("tns:Pair", "xs:int")
    schema = schemathesis.soap.from_file(re.sub("<wsdl:types>.*</wsdl:types>", "", document, flags=re.DOTALL))
    assert labels(schema) == ["Calculator.Add"]


def test_operations_of_two_ports_with_the_same_name():
    document = orders.two_port_calculator_wsdl("http://127.0.0.1:1/first", "http://127.0.0.1:1/second")
    calculator = schemathesis.soap.from_file(document)["Calculator"]
    assert {name: (operation.label, operation.path) for name, operation in calculator.items()} == {
        "CalculatorPort.Add": ("Calculator.CalculatorPort.Add", "/first"),
        "SecondPort.Add": ("Calculator.SecondPort.Add", "/second"),
    }


def test_one_port_per_port_type_is_tested():
    document = orders.orders_wsdl(ADDRESS).replace(
        "</wsdl:service>",
        '<wsdl:port name="Second" binding="tns:OrdersBinding"><soap:address location="http://127.0.0.1:2/other"/>'
        "</wsdl:port></wsdl:service>",
    )
    schema = schemathesis.soap.from_file(document)
    paths = {name: operation.path for name, operation in schema["Orders"].items()}
    assert paths == dict.fromkeys(orders.ORDERS_OPERATIONS, "/soap")


def test_first_port_is_tested_when_bindings_are_declared_in_another_order():
    document = orders.calculator_wsdl(ADDRESS)
    binding = document[document.index("<wsdl:binding") : document.index("<wsdl:service")]
    document = document.replace(binding, binding.replace("CalculatorBinding", "SecondBinding") + binding).replace(
        "</wsdl:service>",
        '<wsdl:port name="Second" binding="tns:SecondBinding"><soap:address location="http://127.0.0.1:2/other"/>'
        "</wsdl:port></wsdl:service>",
    )
    schema = schemathesis.soap.from_file(document)
    assert labels(schema) == ["Calculator.Add"]
    assert schema.declared_base_url == ADDRESS


def test_ports_that_do_not_use_http_are_not_tested():
    document = orders.calculator_wsdl(ADDRESS)
    binding = document[document.index("<wsdl:binding") : document.index("<wsdl:service")]
    queue_binding = binding.replace("CalculatorBinding", "QueueBinding").replace(HTTP_TRANSPORT, JMS_TRANSPORT)
    document = document.replace(binding, queue_binding + binding).replace(
        "<wsdl:port ",
        '<wsdl:port name="Queue" binding="tns:QueueBinding"><soap:address location="jms:queue:calculator"/></wsdl:port>'
        "<wsdl:port ",
    )
    schema = schemathesis.soap.from_file(document)
    assert labels(schema) == ["Calculator.Add"]
    assert schema.declared_base_url == ADDRESS


def test_operation_without_an_address():
    document = re.sub("<wsdl:service.*</wsdl:service>", "", orders.calculator_wsdl(ADDRESS), flags=re.DOTALL)
    schema = schemathesis.soap.from_file(document)
    (result,) = schema.get_all_operations()
    assert "Pass the address of the service with `--url`" in result.err().message
    schema.config.update(base_url=ADDRESS)
    assert labels(schema) == ["CalculatorBinding.Add"]


def test_address_that_is_not_a_url():
    schema = schemathesis.soap.from_file(orders.calculator_wsdl("http://[HOST]/soap"))
    (result,) = schema.get_all_operations()
    assert "Pass the address of the service with `--url`" in result.err().message


def test_address_with_a_placeholder_port():
    schema = schemathesis.soap.from_file(orders.calculator_wsdl("http://HOST:PORT/soap"))
    assert schema.declared_base_url is None
    assert labels(schema) == ["Calculator.Add"]


def test_base_url_replaces_every_address_when_the_config_has_an_origin():
    document = orders.two_port_calculator_wsdl("http://127.0.0.1:1/first", "http://127.0.0.1:1/second")
    config = schemathesis.Config.from_dict({"origin": "http://127.0.0.1:2"})
    schema = schemathesis.soap.from_file(document, config=config)
    schema.config.update(base_url="http://127.0.0.1:2/soap")
    assert {operation.path for operation in schema["Calculator"].values()} == {"/soap"}


@pytest.mark.parametrize(
    ("declaration", "replacement", "reason"),
    [
        ('type="tns:CalculatorPort"', 'type="tns:Missing"', "port type `Missing` is not declared"),
        (
            '<wsdl:operation name="Add"><wsdl:input',
            '<wsdl:operation name="Other"><wsdl:input',
            "port type `CalculatorPort` does not declare it",
        ),
    ],
    ids=["port-type", "operation"],
)
def test_bound_operation_without_a_declaration_is_an_operation_error(declaration, replacement, reason):
    document = orders.calculator_wsdl(ADDRESS)
    assert declaration in document
    (result,) = schemathesis.soap.from_file(document.replace(declaration, replacement)).get_all_operations()
    assert result.err().message == f"The WSDL does not describe the request of `Calculator.Add`: {reason}"


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('message="tns:GetOrderIn"', 'message="tns:Missing"', "message `Missing` is not declared"),
        ('element="tns:GetOrder"', 'element="tns:Absent"', "`Absent` is not declared in the loaded schemas"),
    ],
    ids=["message", "element"],
)
def test_undeclared_request_is_an_operation_error(old, new, reason):
    document = orders.orders_wsdl(ADDRESS)
    assert old in document
    schema = schemathesis.soap.from_file(document.replace(old, new)).include(name="Orders.GetOrder")
    (result,) = schema.get_all_operations()
    assert result.err().message == f"The WSDL does not describe the request of `Orders.GetOrder`: {reason}"


SESSION_MESSAGE = '<wsdl:message name="Session"><wsdl:part name="session" element="tns:Session"/></wsdl:message>'
SESSION_HEADER = '<soap:header message="tns:Session" part="session" use="literal"/>'


def calculator_request(document):
    operation = schemathesis.soap.from_file(document)["Calculator"]["Add"]
    body = {"$header": {"Session": 1}, "pair": {"left": 2, "right": 3}, "scale": 4}
    request = operation.Case(body=body).as_transport_kwargs()
    return operation.label, request["url"], request["headers"]["SOAPAction"], request["data"]


@pytest.mark.parametrize(
    "attribute",
    [
        "name",
        "targetNamespace",
        "targetNamespace|xmlns:tns",
        "message",
        "element",
        "type",
        "binding",
        "part",
        "transport",
        "soapAction",
        "namespace",
        "style",
        "use",
    ],
)
def test_whitespace_around_attribute_values_is_ignored(attribute):
    document = (
        orders.calculator_wsdl(ADDRESS)
        .replace("</xs:schema></wsdl:types>", '<xs:element name="Session" type="xs:int"/></xs:schema></wsdl:types>')
        .replace("<wsdl:portType", f"{SESSION_MESSAGE}<wsdl:portType")
        .replace("<wsdl:input><soap:body", f"<wsdl:input>{SESSION_HEADER}<soap:body")
    )
    padded = re.sub(
        "<(wsdl|soap|xs):[^>]+>",
        lambda tag: re.sub(rf'(\s(?:{attribute})=)"([^"]*)"', r'\1" \2&#10;"', tag[0]),
        document,
    )
    assert padded != document
    assert calculator_request(padded) == calculator_request(document)


def test_whitespace_in_values_of_a_schema_is_kept():
    types = """<xs:simpleType name="Level"><xs:restriction base="xs:string"><xs:enumeration value=" low "/>
      </xs:restriction></xs:simpleType><xs:complexType name="Pair"><xs:sequence>
      <xs:element name="left" type="tns:Level" default=" low "/><xs:element name="right" type="xs:string" fixed=" low "/>
      </xs:sequence></xs:complexType></xs:schema>"""
    document = re.sub("<xs:complexType.*</xs:schema>", types, orders.calculator_wsdl(ADDRESS), flags=re.DOTALL)
    case = generate_one(schemathesis.soap.from_file(document)["Calculator"]["Add"].as_strategy())
    assert case.body["pair"] == {"left": " low ", "right": " low "}


def test_no_break_space_in_an_action_is_kept():
    document = orders.calculator_wsdl(ADDRESS).replace("urn:calculator/Add", "urn:calculator/Add\xa0Pair")
    operation = schemathesis.soap.from_file(document)["Calculator"]["Add"]
    request = operation.Case(body={"pair": {"left": 2, "right": 3}, "scale": 4}).as_transport_kwargs()
    assert request["headers"]["SOAPAction"] == '"urn:calculator/Add\xa0Pair"'


INPUT = '<wsdl:input message="tns:AddIn"/>'
REQUEST_BODY = '<soap:body use="literal" namespace="urn:calculator"/></wsdl:input>'
OVERLOADED = f'{INPUT}</wsdl:operation><wsdl:operation name="Add">{INPUT}'


def multipart(*parts):
    content = "".join(f"<mime:part>{part}</mime:part>" for part in parts)
    mime = 'xmlns:mime="http://schemas.xmlsoap.org/wsdl/mime/"'
    return f"<mime:multipartRelated {mime}>{content}</mime:multipartRelated></wsdl:input>"


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (INPUT, "", "operation without an input message"),
        (INPUT, OVERLOADED, "overloaded operation"),
        (
            REQUEST_BODY,
            multipart('<soap:body parts="pair" use="literal"/>', '<mime:content part="scale" type="image/png"/>'),
            "request with attachments",
        ),
    ],
    ids=["output-only", "overloaded", "attachment"],
)
def test_unsupported_request_is_an_operation_error(old, new, reason):
    document = orders.calculator_wsdl(ADDRESS)
    assert old in document
    (result,) = schemathesis.soap.from_file(document.replace(old, new)).get_all_operations()
    assert result.err().message == f"Schemathesis cannot generate requests for `Calculator.Add`: unsupported {reason}"


@pytest.mark.parametrize(
    ("use", "style", "version"),
    [("encoded", "document", "1.1"), ("encoded", "rpc", "1.2"), ("other", "rpc", "1.1")],
    ids=["document-style", "soap-1.2", "unknown-use"],
)
def test_unsupported_use_of_a_request_is_an_operation_error(use, style, version):
    document = orders.calculator_wsdl(ADDRESS, version).replace('style="rpc"', f'style="{style}"')
    (result,) = schemathesis.soap.from_file(document.replace("literal", use)).get_all_operations()
    assert result.err().message == (
        "Schemathesis cannot generate requests for `Calculator.Add`: "
        f'unsupported {style}-style SOAP {version} message with `use="{use}"`'
    )


def test_multipart_request_with_only_a_body_is_supported():
    document = orders.calculator_wsdl(ADDRESS).replace(REQUEST_BODY, multipart('<soap:body parts="scale"/>'))
    assert labels(schemathesis.soap.from_file(document)) == ["Calculator.Add"]


def test_filters():
    schema = schemathesis.soap.from_file(orders.two_port_calculator_wsdl(ADDRESS, ADDRESS))
    selected = schema.include(tag="Calculator", name="Calculator.SecondPort.Add").exclude(deprecated=True)
    assert labels(selected) == ["Calculator.SecondPort.Add"]
    assert (selected.statistic.operations.selected, selected.statistic.operations.total) == (1, 2)


def test_missing_extra():
    code = "import sys; sys.modules['xmlschema'] = None; import schemathesis.soap; schemathesis.soap.from_file('')"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert "pip install 'schemathesis[soap]'" in result.stderr


def test_address_written_differently_for_the_same_host():
    schema = schemathesis.soap.from_file(orders.orders_wsdl("http://LocalHost:80/soap"))
    schema.location = "http://localhost/service?wsdl"
    assert schema.get_base_url() == "http://localhost"


@pytest.mark.parametrize(
    ("address", "location"),
    [
        ("https://localhost/soap", "http://localhost/service?wsdl"),
        ("http://localhost/soap", "https://localhost/service?wsdl"),
        ("https://localhost/soap", "https://localhost/service?wsdl"),
    ],
    ids=["https-address", "https-wsdl", "both"],
)
def test_https_is_kept(address, location):
    schema = schemathesis.soap.from_file(orders.orders_wsdl(address))
    schema.location = location
    assert schema.get_base_url() == "https://localhost"


@pytest.mark.parametrize(
    ("document", "message"),
    [
        (orders.orders_wsdl("http://production.example/soap"), "Pass `--url http://production.example/soap`"),
        (
            orders.two_port_calculator_wsdl("http://production.example/first", "http://production.example/second"),
            "Pass `--origin http://production.example`",
        ),
        (orders.calculator_wsdl("http://HOST:PORT/soap"), "Pass the address of the service with `--url`"),
    ],
    ids=["one-address", "several-addresses", "placeholder-port"],
)
def test_address_that_needs_an_explicit_target(service_documents, document, message):
    base_url, _ = service_documents({"/service?wsdl": document})
    schema = schemathesis.soap.from_url(f"{base_url}/service?wsdl")
    with pytest.raises(IncorrectUsage, match=message):
        schema.get_base_url()
    schema.config.update(base_url=f"{base_url}/soap")
    assert schema.get_base_url() == f"{base_url}/soap"

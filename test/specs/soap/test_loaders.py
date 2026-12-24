import io
import re
import subprocess
import sys

import pytest
from flask import Flask, Response, request

import schemathesis
import schemathesis.soap
from schemathesis.core.errors import OperationNotFound
from schemathesis.core.result import Err, Ok
from schemathesis.errors import LoaderError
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


ORDERS_LABELS = ["Orders.CreateOrder", "Orders.GetOrder", "Orders.GetCustomer", "Orders.CancelOrder"]


def test_from_path(tmp_path):
    path = tmp_path / "orders.wsdl"
    path.write_text(orders.orders_wsdl(ADDRESS))
    schema = schemathesis.soap.from_path(path)
    assert labels(schema) == ORDERS_LABELS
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
    assert labels(schema) == ORDERS_LABELS


CHINESE_WSDL = orders.calculator_wsdl(ADDRESS).replace("Calculator", "\u8ba1\u7b97").encode("gb2312")
CHINESE_WSDL = b'<?xml version="1.0" encoding="GB2312"?>' + CHINESE_WSDL.partition(b"?>")[2]


def test_wsdl_in_a_multi_byte_encoding(tmp_path):
    path = tmp_path / "service.wsdl"
    path.write_bytes(CHINESE_WSDL)
    schemas = [schemathesis.soap.from_file(CHINESE_WSDL), schemathesis.soap.from_path(path)]
    assert [labels(schema) for schema in schemas] == [["\u8ba1\u7b97.Add"]] * 2


@pytest.mark.parametrize("encoding", [b"unknown", b"hex", b"shift_jis"])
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
    ["<html/>", "not xml", '<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"/>'],
    ids=["other-xml", "not-xml", "no-bindings"],
)
def test_invalid_document(document):
    with pytest.raises(LoaderError, match="WSDL"):
        schemathesis.soap.from_file(document)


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
    assert labels(schemathesis.soap.from_file(document)) == ORDERS_LABELS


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
    assert labels(schemathesis.soap.from_path(path)) == ["Remote.Ping"]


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
    operations = [result.ok() for result in schema.get_all_operations() if isinstance(result, Ok)]
    assert [operation.label for operation in operations] == ORDERS_LABELS
    assert {operation.path for operation in operations} == {"/soap"}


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
    schema = schemathesis.soap.from_file(document.replace(old, new))
    (error,) = [result.err() for result in schema.get_all_operations() if isinstance(result, Err)]
    assert error.message == f"The WSDL does not describe the request of `Orders.GetOrder`: {reason}"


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
        (REQUEST_BODY, REQUEST_BODY.replace("literal", "encoded"), '`use="encoded"` messages'),
        (
            REQUEST_BODY,
            '<soap:header message="tns:AddIn" part="scale" use="literal"/>' + REQUEST_BODY,
            "request with SOAP header parts",
        ),
        (
            REQUEST_BODY,
            multipart('<soap:body parts="pair" use="literal"/>', '<mime:content part="scale" type="image/png"/>'),
            "request with attachments",
        ),
        (REQUEST_BODY, multipart('<soap:body use="encoded"/>'), '`use="encoded"` messages'),
    ],
    ids=["output-only", "overloaded", "encoded", "header", "attachment", "encoded-multipart"],
)
def test_unsupported_request_is_an_operation_error(old, new, reason):
    document = orders.calculator_wsdl(ADDRESS)
    assert old in document
    (result,) = schemathesis.soap.from_file(document.replace(old, new)).get_all_operations()
    assert result.err().message == f"Schemathesis cannot generate requests for `Calculator.Add`: unsupported {reason}"


def test_multipart_request_with_only_a_body_is_supported():
    document = orders.calculator_wsdl(ADDRESS).replace(REQUEST_BODY, multipart('<soap:body parts="scale"/>'))
    assert labels(schemathesis.soap.from_file(document)) == ["Calculator.Add"]


def test_filters():
    schema = schemathesis.soap.from_file(orders.orders_wsdl(ADDRESS))
    selected = schema.include(tag="Orders", name="Orders.GetOrder").exclude(deprecated=True)
    assert labels(selected) == ["Orders.GetOrder"]
    assert (selected.statistic.operations.selected, selected.statistic.operations.total) == (1, 4)


def test_missing_extra():
    code = "import sys; sys.modules['xmlschema'] = None; import schemathesis.soap; schemathesis.soap.from_file('')"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert "pip install 'schemathesis[soap]'" in result.stderr

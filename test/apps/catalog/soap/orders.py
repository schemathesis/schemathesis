"""WSDL documents of SOAP services for integration tests."""

from __future__ import annotations

import re

BINDINGS = {
    "1.1": "http://schemas.xmlsoap.org/wsdl/soap/",
    "1.2": "http://schemas.xmlsoap.org/wsdl/soap12/",
}
ORDERS_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:tns="urn:orders"
    targetNamespace="urn:orders" elementFormDefault="qualified">
  <xs:simpleType name="OrderId">
    <xs:restriction base="xs:int"><xs:minInclusive value="1"/><xs:maxInclusive value="1000"/></xs:restriction>
  </xs:simpleType>
  <xs:simpleType name="Status">
    <xs:restriction base="xs:string"><xs:enumeration value="new"/><xs:enumeration value="shipped"/></xs:restriction>
  </xs:simpleType>
  <xs:complexType name="Item">
    <xs:sequence>
      <xs:element name="sku"><xs:simpleType>
        <xs:restriction base="xs:string"><xs:pattern value="[A-Z]{2}[0-9]{3}"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="quantity"><xs:simpleType>
        <xs:restriction base="xs:int"><xs:minInclusive value="1"/><xs:maxInclusive value="99"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="price" type="xs:decimal"/>
    </xs:sequence>
    <xs:attribute name="gift" type="xs:boolean"/>
  </xs:complexType>
  <xs:element name="CreateOrder"><xs:complexType><xs:sequence>
    <xs:element name="customer"><xs:simpleType>
      <xs:restriction base="xs:string"><xs:minLength value="1"/><xs:maxLength value="10"/></xs:restriction>
    </xs:simpleType></xs:element>
    <xs:element name="item" type="tns:Item" maxOccurs="3"/>
    <xs:element name="due" type="xs:date" minOccurs="0"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="CreateOrderResponse"><xs:complexType><xs:sequence>
    <xs:element name="id" type="tns:OrderId"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="GetOrder"><xs:complexType><xs:sequence>
    <xs:element name="id" type="tns:OrderId"/>
    <xs:element name="note" type="xs:string" minOccurs="0" nillable="true"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="GetOrderResponse"><xs:complexType><xs:sequence>
    <xs:element name="id" type="tns:OrderId"/>
    <xs:element name="status" type="tns:Status"/>
    <xs:element name="total" type="xs:decimal"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="GetCustomer"><xs:complexType><xs:sequence>
    <xs:element name="code"><xs:simpleType>
      <xs:restriction base="xs:string"><xs:pattern value="[A-Z]{2}[0-9]{3}"/></xs:restriction>
    </xs:simpleType></xs:element>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="GetCustomerResponse"><xs:complexType><xs:sequence>
    <xs:element name="name" type="xs:string"/>
    <xs:element name="email" type="xs:string"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="CancelOrder"><xs:complexType><xs:sequence>
    <xs:element name="id" type="tns:OrderId"/>
    <xs:element name="reason"><xs:simpleType>
      <xs:restriction base="xs:string"><xs:enumeration value="mistake"/><xs:enumeration value="fraud"/></xs:restriction>
    </xs:simpleType></xs:element>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="CancelOrderResponse"><xs:complexType><xs:sequence>
    <xs:element name="cancelled" type="xs:boolean"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="OrderNotFound"><xs:complexType><xs:sequence>
    <xs:element name="id" type="xs:int"/>
  </xs:sequence></xs:complexType></xs:element>
</xs:schema>"""
ORDERS_OPERATIONS = ("CreateOrder", "GetOrder", "GetCustomer", "CancelOrder")


def orders_wsdl(address: str, version: str = "1.1") -> str:
    """WSDL of the orders service, document/literal, bound to one SOAP version."""
    messages = "".join(
        f'<wsdl:message name="{name}In"><wsdl:part name="parameters" element="tns:{name}"/></wsdl:message>'
        f'<wsdl:message name="{name}Out"><wsdl:part name="parameters" element="tns:{name}Response"/></wsdl:message>'
        for name in ORDERS_OPERATIONS
    )
    port_type = "".join(
        f'<wsdl:operation name="{name}"><wsdl:input message="tns:{name}In"/><wsdl:output message="tns:{name}Out"/>'
        + ('<wsdl:fault name="OrderNotFound" message="tns:OrderNotFoundFault"/>' if name == "CancelOrder" else "")
        + "</wsdl:operation>"
        for name in ORDERS_OPERATIONS
    )
    binding = "".join(
        f'<wsdl:operation name="{name}"><soap:operation soapAction="urn:orders/{name}"/>'
        '<wsdl:input><soap:body use="literal"/></wsdl:input><wsdl:output><soap:body use="literal"/></wsdl:output>'
        + (
            '<wsdl:fault name="OrderNotFound"><soap:fault name="OrderNotFound" use="literal"/></wsdl:fault>'
            if name == "CancelOrder"
            else ""
        )
        + "</wsdl:operation>"
        for name in ORDERS_OPERATIONS
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<wsdl:definitions name="Orders" targetNamespace="urn:orders" xmlns:tns="urn:orders"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="{BINDINGS[version]}">
  <wsdl:types>{ORDERS_XSD}</wsdl:types>
  {messages}
  <wsdl:message name="OrderNotFoundFault"><wsdl:part name="fault" element="tns:OrderNotFound"/></wsdl:message>
  <wsdl:portType name="OrdersPort">{port_type}</wsdl:portType>
  <wsdl:binding name="OrdersBinding" type="tns:OrdersPort">
    <soap:binding style="document" transport="http://schemas.xmlsoap.org/soap/http"/>
    {binding}
  </wsdl:binding>
  <wsdl:service name="Orders">
    <wsdl:port name="OrdersPort" binding="tns:OrdersBinding"><soap:address location="{address}"/></wsdl:port>
  </wsdl:service>
</wsdl:definitions>"""


def calculator_wsdl(address: str) -> str:
    """WSDL of an rpc/literal SOAP 1.1 service."""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<wsdl:definitions name="Calculator" targetNamespace="urn:calculator" xmlns:tns="urn:calculator"
    xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/">
  <wsdl:types><xs:schema targetNamespace="urn:calculator">
    <xs:complexType name="Pair"><xs:sequence>
      <xs:element name="left" type="xs:int"/><xs:element name="right" type="xs:int"/>
    </xs:sequence></xs:complexType>
  </xs:schema></wsdl:types>
  <wsdl:message name="AddIn"><wsdl:part name="pair" type="tns:Pair"/><wsdl:part name="scale" type="xs:short"/></wsdl:message>
  <wsdl:message name="AddOut"><wsdl:part name="result" type="xs:long"/></wsdl:message>
  <wsdl:portType name="CalculatorPort">
    <wsdl:operation name="Add"><wsdl:input message="tns:AddIn"/><wsdl:output message="tns:AddOut"/></wsdl:operation>
  </wsdl:portType>
  <wsdl:binding name="CalculatorBinding" type="tns:CalculatorPort">
    <soap:binding style="rpc" transport="http://schemas.xmlsoap.org/soap/http"/>
    <wsdl:operation name="Add"><soap:operation soapAction="urn:calculator/Add"/>
      <wsdl:input><soap:body use="literal" namespace="urn:calculator"/></wsdl:input>
      <wsdl:output><soap:body use="literal" namespace="urn:calculator"/></wsdl:output>
    </wsdl:operation>
  </wsdl:binding>
  <wsdl:service name="Calculator">
    <wsdl:port name="CalculatorPort" binding="tns:CalculatorBinding"><soap:address location="{address}"/></wsdl:port>
  </wsdl:service>
</wsdl:definitions>"""


def two_port_calculator_wsdl(first: str, second: str) -> str:
    """WSDL of a calculator with a port at each of two addresses."""
    document = calculator_wsdl(first)
    for tag in ("binding", "portType", "port"):
        match = re.search(f"<wsdl:{tag} .*?</wsdl:{tag}>", document, re.DOTALL)
        assert match is not None
        copy = match.group().replace("CalculatorPort", "SecondPort").replace("CalculatorBinding", "SecondBinding")
        document = document.replace(match.group(), match.group() + copy.replace(first, second))
    return document

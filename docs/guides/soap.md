# Testing SOAP Services

Schemathesis tests SOAP 1.1 and 1.2 services described by WSDL 1.1: it generates request messages from the XML Schema types, sends them and checks the responses.

You need the `soap` extra (`schemathesis[soap]`).

## Testing a running service

Pass the URL of the WSDL:

```bash
uvx --from 'schemathesis[soap]' schemathesis run 'http://localhost:8080/orders?wsdl'
```

```
 ✅  Loaded specification from http://localhost:8080/orders?wsdl (in 0.12s)

     Base URL:         http://localhost:8080
     Specification:    SOAP
     Operations:       4 selected / 4 total
```

Operations are named after the service and the operation. To test one, pass `--include-name Orders.GetOrder`.

Requests go to the address the WSDL declares. If that address is on another host than the WSDL, the run stops until you confirm the target with `--url`.

## Testing with a WSDL file

Pass the full address of the service with `--url`:

```bash
uvx --from 'schemathesis[soap]' schemathesis run orders.wsdl --url http://localhost:8080/orders
```

The address replaces the one of every operation in the file. If the services have different paths, pass only the host with `--origin http://localhost:8080`. Schemas the WSDL imports are read from disk or downloaded.

## Authentication

Send credentials as HTTP headers or with `--auth`:

```bash
uvx --from 'schemathesis[soap]' schemathesis run 'http://localhost:8080/orders?wsdl' \
    -H 'Authorization: Bearer token'
```

The same header in `schemathesis.toml`:

```toml
headers = { Authorization = "Bearer ${API_TOKEN}" }
```

## Reading failures

A SOAP fault says who is responsible. `Server` and `Receiver` faults are server errors whatever their HTTP status; `Client` and `Sender` faults mean the service refused the request:

```
- ST101 Server error

    SOAP fault `Server`: TypeError: object of type 'NoneType' has no len()
```

Responses are also checked against the WSDL:

- [`ST120`](../reference/failures.md#st120): the response is not a valid SOAP envelope
- [`ST122`](../reference/failures.md#st122): the message does not match its XML Schema type
- [`ST123`](../reference/failures.md#st123): the fault is not one the operation declares

List the statuses an operation may answer with, including `500` for expected server faults, in `schemathesis.toml`:

```toml
[[operations]]
include-name = "Orders.GetOrder"
checks.not_a_server_error.expected-statuses = ["2XX", "4XX", 500]
```

## Changing generated messages

A [`map_body`](extending.md) hook receives the message as a dictionary. Set values the service knows, such as an existing customer:

```python
import schemathesis


@schemathesis.hook.apply_to(name="Orders.CreateOrder")
def map_body(context, body):
    body["customer"] = "C-1001"
    return body
```

| XML | Key |
|---|---|
| Child element `<customer>` | `customer` |
| Attribute `currency` | `@currency` |
| Text of an element with attributes | `$value` |
| `xs:choice` between `card` and `cash` | <code>card&#124;cash</code>, with one of the two inside |

`None` sends an element with `xsi:nil="true"`, and a list sends a repeated element.

## Python and pytest

`schemathesis.soap.from_url` and `schemathesis.soap.from_path` load a service for use with `@schema.parametrize()`:

```python
import schemathesis

schema = schemathesis.soap.from_url("http://localhost:8080/orders?wsdl")


@schema.parametrize()
def test_api(case):
    case.call_and_validate()
```

## Current limitations

- Only the fuzzing and [stateful](../explanations/stateful.md) [phases](../explanations/data-generation.md#testing-phases) run, with no [negative test cases](../explanations/data-generation.md#generation-modes).
- Operations that declare SOAP headers, attachments or `use="encoded"` messages are reported as errors and not tested.
- Optional elements and attributes of unsupported types are left out of requests and reported as [`unsupported_field`](../reference/warnings.md#unsupported_field) warnings.
- [`before_load_schema`](extending.md) hooks cannot change a WSDL.
- WSDL 2.0 is not supported.
- Official Docker images and the GitHub Action do not include the `soap` extra. Use `uvx --from 'schemathesis[soap]' schemathesis ...` or `pip install 'schemathesis[soap]'`.
